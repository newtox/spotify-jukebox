#!/usr/bin/env python3
"""
Spotify Jukebox: a Spotify Connect speaker (librespot) whose sound is streamed as MP3 over HTTP,
so that anything that plays a stream URL can play it (a TeamSpeak music bot, a WorkAdventure area, a browser).

    librespot (raw PCM) -> pacer (real time, silence while nothing plays) -> ffmpeg (MP3) -> HTTP listeners

The stream never stops: when Spotify is paused or no one is connected, listeners get silence,
so the jukebox keeps working as soon as you press play again.
"""
import fcntl
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA = os.environ.get("DATA_DIR", "/data")
NAME = os.environ.get("DEVICE_NAME", "Jukebox")
STREAM_PATH = "/" + os.environ.get("STREAM_PATH", "stream").strip("/")
PORT = int(os.environ.get("PORT", "8000"))
MP3_BITRATE = os.environ.get("MP3_BITRATE", "192k")
SPOTIFY_BITRATE = os.environ.get("SPOTIFY_BITRATE", "320")
INITIAL_VOLUME = os.environ.get("INITIAL_VOLUME", "80")
# How the Spotify volume slider maps to loudness: log (sounds even), cubic, linear. librespot has no way to ignore
# the slider, so it always sets the volume for everyone (with the same few seconds of delay as everything else).
VOLUME_CTRL = os.environ.get("VOLUME_CTRL", "log")
# For tests: any command that writes 44.1 kHz stereo s16le PCM to stdout.
LIBRESPOT_CMD = os.environ.get("LIBRESPOT_CMD")
CREDENTIALS = os.path.join(DATA, "credentials.json")
NOW_PLAYING = "/tmp/jukebox-now-playing"
ICY_METAINT = 16000
F_SETPIPE_SZ = 1031

RATE, CHANNELS, SAMPLE_BYTES = 44100, 2, 2
BYTES_PER_SEC = RATE * CHANNELS * SAMPLE_BYTES
FRAME = CHANNELS * SAMPLE_BYTES
TICK = 0.02                                        # 20 ms of audio per step
CHUNK = int(BYTES_PER_SEC * TICK) // 4 * 4
BUFFER_MAX = int(BYTES_PER_SEC * 0.3) // 4 * 4     # at most 300 ms ahead, so pause/skip react quickly
PREROLL = int(BYTES_PER_SEC * 0.1) // 4 * 4        # wait for 100 ms before (re)starting, avoids stutter
SILENCE = bytes(CHUNK)


def log(*args):
    """Prints a log line with the time to stderr."""
    print(time.strftime("%H:%M:%S"), *args, file=sys.stderr, flush=True)


# ---------- PCM from librespot ----------

pcm = bytearray()
pcm_lock = threading.Condition()


def librespot_cmd():
    """The librespot command line. LIBRESPOT_CMD replaces it completely, otherwise librespot plays
    into a pipe and calls this script with --event on every player event."""
    if LIBRESPOT_CMD:
        return shlex.split(LIBRESPOT_CMD)
    return [
        "librespot", "--name", NAME, "--backend", "pipe", "--bitrate", SPOTIFY_BITRATE,
        "--cache", DATA, "--system-cache", DATA, "--disable-audio-cache", "--disable-discovery",
        "--initial-volume", INITIAL_VOLUME, "--volume-ctrl", VOLUME_CTRL, "--enable-volume-normalisation",
        "--onevent", f"{sys.executable} {os.path.abspath(__file__)} --event",
    ]


def set_now_playing(title):
    """Saves the current song title. Written to a temporary file first, so readers never see half a title."""
    tmp = NOW_PLAYING + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(title)
    os.replace(tmp, NOW_PLAYING)


def handle_event():
    """Runs when librespot reports a player event (started with --event): saves "Artist - Title"
    on a track change and clears it when playback stops."""
    event = os.environ.get("PLAYER_EVENT")
    if event == "track_changed":
        artists = ", ".join(a for a in os.environ.get("ARTISTS", "").split("\n") if a)
        artists = artists or os.environ.get("SHOW_NAME", "")
        name = os.environ.get("NAME", "")
        set_now_playing(f"{artists} - {name}" if artists and name else name or artists)
    elif event == "stopped":
        set_now_playing("")


now_playing_cache = {"mtime": None, "title": ""}


def now_playing():
    """The current song title. The file is only read again when it changed."""
    try:
        mtime = os.stat(NOW_PLAYING).st_mtime_ns
    except OSError:
        return ""
    if mtime != now_playing_cache["mtime"]:
        try:
            with open(NOW_PLAYING, encoding="utf-8") as f:
                now_playing_cache["title"] = f.read().strip()
        except OSError:
            return now_playing_cache["title"]
        now_playing_cache["mtime"] = mtime
    return now_playing_cache["title"]


def icy_block(title):
    """Builds the ICY metadata block with the stream title, as radio players expect it between the audio:
    a length byte in 16-byte steps followed by the padded text."""
    text = (title or NAME).replace("'", "\u2019")
    payload = f"StreamTitle='{text}';".encode("utf-8")[:255 * 16]
    length = -(-len(payload) // 16)
    return bytes([length]) + payload.ljust(length * 16, b"\0")


def login_running() -> bool:
    """Whether `jukebox-login` is still open. Both would register the same device, and closing the
    login afterwards would sign the jukebox out of Spotify Connect again."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"--enable-oauth" in f.read():
                    return True
        except OSError:
            pass
    return False


def run_librespot():
    """Keeps librespot running (once logged in) and moves its PCM into the buffer."""
    hinted = False
    while True:
        if not LIBRESPOT_CMD and not os.path.exists(CREDENTIALS):
            if not hinted:
                log("Not logged in to Spotify yet. Run:  docker exec -it <container> jukebox-login")
                hinted = True
            time.sleep(3)
            continue
        if not LIBRESPOT_CMD and login_running():
            log("waiting for jukebox-login to be closed (Ctrl+C)")
            while login_running():
                time.sleep(2)
            time.sleep(3)
        if not LIBRESPOT_CMD:
            set_now_playing("")
        log("starting librespot as", repr(NAME))
        proc = subprocess.Popen(librespot_cmd(), stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        try:                                       # small pipe: librespot may only be ~25 ms ahead of us
            fcntl.fcntl(proc.stdout.fileno(), F_SETPIPE_SZ, 4096)
        except OSError:
            pass
        while True:
            data = proc.stdout.read1(16384)
            if not data:
                break
            with pcm_lock:
                while len(pcm) >= BUFFER_MAX:      # back pressure: librespot only runs in real time
                    pcm_lock.wait()
                pcm.extend(data)
        code = proc.wait()
        log(f"librespot stopped (exit {code}), restarting in 5 s")
        time.sleep(5)


# ---------- real-time pacing + MP3 encoding ----------

def encoder():
    """Starts ffmpeg, which turns the raw PCM into an MP3 stream."""
    return subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", str(CHANNELS),
         "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", MP3_BITRATE, "-write_xing", "0", "-flush_packets", "1",
         "-f", "mp3", "pipe:1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )


def pace(ff):
    """Feeds ffmpeg exactly in real time: music from the buffer, or silence when there is none."""
    playing = False
    next_tick = time.monotonic()
    while True:
        with pcm_lock:
            if not playing and len(pcm) >= PREROLL:
                playing = True
            if playing and len(pcm) >= CHUNK:
                out = bytes(pcm[:CHUNK])
                del pcm[:CHUNK]
            elif playing and len(pcm) >= FRAME:
                whole = len(pcm) // FRAME * FRAME
                out = bytes(pcm[:whole]) + bytes(CHUNK - whole)
                del pcm[:whole]
                playing = False
            else:
                out = SILENCE
                playing = False
            pcm_lock.notify_all()
        ff.stdin.write(out)
        ff.stdin.flush()
        next_tick += TICK
        delay = next_tick - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        elif delay < -1:                           # fell far behind (e.g. machine was suspended): resync
            next_tick = time.monotonic()


# ---------- HTTP listeners ----------

listeners: set = set()
listeners_lock = threading.Lock()


def broadcast(ff):
    """Hands every MP3 chunk from ffmpeg to all listeners. Ends the program if the encoder stops,
    so the container restarts it."""
    while True:
        data = ff.stdout.read1(4096)
        if not data:
            log("encoder stopped")
            os._exit(1)
        with listeners_lock:
            for q in list(listeners):
                try:
                    q.put_nowait(data)
                except queue.Full:                 # listener too slow: drop it, the player reconnects
                    listeners.discard(q)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.end_headers()

    def do_HEAD(self):
        """Answers HEAD requests for the stream, so players can check it without starting to listen."""
        if self.path.split("?")[0] != STREAM_PATH:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self._cors()
        self.end_headers()

    def do_GET(self):
        """Serves /health and the MP3 stream. Players that ask for ICY metadata get the song title
        every ICY_METAINT bytes, but only when it changed. A listener that gets no data for
        10 seconds is dropped."""
        path = self.path.split("?")[0]
        if path == "/health":
            body = f"ok, {len(listeners)} listener(s), logged in: {os.path.exists(CREDENTIALS) or bool(LIBRESPOT_CMD)}\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)
            return
        if path != STREAM_PATH:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("icy-name", NAME)
        icy = self.headers.get("Icy-MetaData") == "1"
        if icy:
            self.send_header("icy-metaint", str(ICY_METAINT))
        self._cors()
        self.end_headers()
        until_meta = ICY_METAINT
        sent_title = None
        q: queue.Queue = queue.Queue(maxsize=256)
        with listeners_lock:
            listeners.add(q)
        log(f"listener joined ({len(listeners)} now)")
        try:
            while True:
                try:
                    data = q.get(timeout=10)
                except queue.Empty:
                    break
                if not icy:
                    self.wfile.write(data)
                    continue
                while data:
                    part, data = data[:until_meta], data[until_meta:]
                    self.wfile.write(part)
                    until_meta -= len(part)
                    if until_meta == 0:
                        title = now_playing()
                        self.wfile.write(icy_block(title) if title != sent_title else b"\0")
                        sent_title = title
                        until_meta = ICY_METAINT
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with listeners_lock:
                listeners.discard(q)
            log(f"listener left ({len(listeners)} now)")


def main():
    """Starts librespot, the pacer, the encoder and the HTTP server.
    Called with --event, it only handles a librespot player event and exits."""
    if sys.argv[1:] == ["--event"]:
        handle_event()
        return
    os.makedirs(DATA, exist_ok=True)
    ff = encoder()
    threading.Thread(target=run_librespot, daemon=True).start()
    threading.Thread(target=pace, args=(ff,), daemon=True).start()
    threading.Thread(target=broadcast, args=(ff,), daemon=True).start()
    log(f"streaming on :{PORT}{STREAM_PATH}")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
