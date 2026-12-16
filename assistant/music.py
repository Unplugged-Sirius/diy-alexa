"""YouTube Music jugaad: ytmusicapi finds songs, mpv (+ yt-dlp) plays them.

mpv runs as a background process; we drive it over its JSON IPC socket/pipe.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("music")

IS_WIN = os.name == "nt"
# one control channel per process, so two copies (e.g. a test run) never drive each other's player
IPC_PATH = rf"\\.\pipe\diy-alexa-mpv-{os.getpid()}" if IS_WIN else f"/tmp/diy-alexa-mpv-{os.getpid()}.sock"


BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"


class MpvError(Exception):
    pass


class MpvIPC:
    """Minimal mpv JSON-IPC client (unix socket on Linux, named pipe on Windows)."""

    def __init__(self, path: str = IPC_PATH):
        self.path = path
        self.lock = threading.Lock()
        self._f = None
        self._sock = None
        self._rid = 0

    def connect(self, timeout: float = 10.0):
        deadline = time.time() + timeout
        while True:
            try:
                if IS_WIN:
                    self._f = open(self.path, "r+b", buffering=0)
                else:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(self.path)
                    s.settimeout(10)
                    self._sock = s
                    self._f = s.makefile("rwb", buffering=0)
                break
            except OSError:
                if time.time() > deadline:
                    raise ConnectionError(f"Couldn't connect to mpv IPC at {self.path}")
                time.sleep(0.1)
        self.command("disable_event", "all")  # we only want replies on this channel

    def command(self, *args):
        with self.lock:
            self._rid += 1
            rid = self._rid
            self._f.write((json.dumps({"command": list(args), "request_id": rid}) + "\n").encode())
            while True:
                line = self._f.readline()
                if not line:
                    raise ConnectionError("mpv IPC closed")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("request_id") != rid:
                    continue
                if msg.get("error", "success") != "success":
                    raise MpvError(msg["error"])
                return msg.get("data")

    def close(self):
        for obj in (self._f, self._sock):
            try:
                obj and obj.close()
            except Exception:
                pass


def _thumb(t: dict) -> str:
    """Best album-art URL, bumped to ~400 px (Google image URLs carry their size as '=w60-h60...')."""
    thumbs = t.get("thumbnails") or t.get("thumbnail") or []
    if isinstance(thumbs, dict):
        thumbs = thumbs.get("thumbnails") or []
    if not thumbs:
        return f"https://i.ytimg.com/vi/{t['videoId']}/hqdefault.jpg" if t.get("videoId") else ""
    url = max(thumbs, key=lambda x: x.get("width", 0) or 0).get("url", "")
    return re.sub(r"=w\d+-h\d+", "=w400-h400", url)


def _norm(t: dict) -> dict:
    artists = ", ".join(a["name"] for a in (t.get("artists") or []) if a.get("name"))
    return {"videoId": t.get("videoId"), "title": t.get("title") or "Unknown", "artist": artists,
            "thumbnail": _thumb(t)}


def _dedupe(tracks: list[dict]) -> list[dict]:
    seen, out = set(), []
    for t in tracks:
        vid = t.get("videoId")
        if vid and vid not in seen:
            seen.add(vid)
            out.append(t)
    return out


def _url(t: dict) -> str:
    return t.get("url") or f"https://music.youtube.com/watch?v={t['videoId']}"


class StreamResolver:
    """YouTube video id -> direct audio URL, looked up inside this process.

    mpv's own route (its ytdl hook) starts a fresh yt-dlp for every song. Here yt-dlp is imported once and the
    next songs are looked up while one plays, so only the first song waits. Two ways to ask YouTube:
      fast - as a client that needs no JavaScript: ~3 s per song on a Pi 3B. But YouTube sometimes serves
             such links only for the first ~1 MB unless they carry a "PO token", then refuses (403).
      full - yt-dlp's standard clients, solving YouTube's JavaScript challenge with deno: works when "fast"
             doesn't, but ~35 s per song on a Pi 3B at 600 MHz (~1-5 s on a laptop).
    Every link is checked past the 1 MB mark before mpv gets it; after a refusal "fast" is skipped for a while."""

    FAST_CLIENTS = ["visionos"]
    FAST_PAUSE_S = 30 * 60

    def __init__(self):
        self._lock = threading.Lock()        # one YoutubeDL at a time (it isn't thread-safe)
        self._ydl: dict[bool, object] = {}
        self._cache: dict[str, tuple[str, float]] = {}  # video id -> (url, expiry)
        self._fast_off_until = 0.0
        bindir = str(Path(sys.executable).parent)       # the full extraction needs deno, which lives here
        if bindir not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")

    def _get_ydl(self, fast: bool):
        if fast not in self._ydl:
            import yt_dlp
            opts = {"quiet": True, "no_warnings": True, "format": "bestaudio/best", "noplaylist": True,
                    "skip_download": True, "socket_timeout": 15}
            if fast:
                opts["extractor_args"] = {"youtube": {"player_client": self.FAST_CLIENTS}}
            self._ydl[fast] = yt_dlp.YoutubeDL(opts)
        return self._ydl[fast]

    def cached(self, vid: str) -> str | None:
        hit = self._cache.get(vid)
        return hit[0] if hit and hit[1] - time.time() > 600 else None  # links expire after ~6 h

    def busy(self) -> bool:
        return self._lock.locked()

    def resolve(self, vid: str) -> str | None:
        if self.cached(vid):
            return self.cached(vid)
        with self._lock:
            if self.cached(vid):  # a prefetch got it while we waited
                return self.cached(vid)
            ways = ([True] if time.time() >= self._fast_off_until else []) + [False]
            for fast in ways:
                t0 = time.time()
                way = "fast" if fast else "full"
                try:
                    info = self._get_ydl(fast).extract_info(f"https://music.youtube.com/watch?v={vid}",
                                                            download=False)
                    url = info.get("url") if isinstance(info, dict) else None
                    if not url:
                        continue
                    if not self._usable(url, info.get("http_headers") or {}, info.get("filesize")):
                        log.warning("YouTube refused the %s link for %s", way, vid)
                        if fast:
                            self._fast_off_until = time.time() + self.FAST_PAUSE_S
                            log.info("Skipping fast song links for %d min", self.FAST_PAUSE_S // 60)
                        continue
                    m = re.search(r"[?&]expire=(\d+)", url)
                    self._cache[vid] = (url, float(m.group(1)) if m else time.time() + 3600)
                    while len(self._cache) > 400:
                        self._cache.pop(next(iter(self._cache)))
                    log.info("Song link for %s in %.1fs (%s)", vid, time.time() - t0, way)
                    return url
                except Exception as e:
                    log.warning("yt-dlp (%s) failed for %s: %s", way, vid, str(e)[:200])
        return None

    @staticmethod
    def _usable(url: str, headers: dict, size: int | None = None) -> bool:
        """Ask for 2 bytes past the 1 MB mark (~0.2 s): links YouTube only serves "a preview" of pass a check
        at the start but are refused (403) from there on."""
        import urllib.request
        m = re.search(r"[?&]clen=(\d+)", url)
        size = int(m.group(1)) if m else int(size or 0)
        at = min(1_500_000, size - 2) if size > 4 else 0
        req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={at}-{at + 1}"})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.status in (200, 206)
        except Exception as e:
            log.debug("Link check failed: %s", e)
            return False

    def prefetch(self, vids):
        vids = [v for v in vids if v and not self.cached(v)]
        if vids:
            threading.Thread(target=lambda: [self.resolve(v) for v in vids], name="yt-prefetch",
                             daemon=True).start()


def start_redirector(resolve: Callable[[str], str | None], on_request: Callable[[str], None] | None = None):
    """Tiny local web server: mpv opens http://127.0.0.1:<port>/yt/<video id> and gets redirected to the
    song's direct audio link. mpv's playlist keeps one entry per song (so "next", "jump to 5" and the
    dashboard queue stay in step), and mpv's --prefetch-playlist makes track changes near-gapless."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            m = re.fullmatch(r"/yt/([\w-]{6,20})", self.path.split("?")[0])
            if not m:
                self.send_error(404)
                return
            vid = m.group(1)
            url = resolve(vid)
            if on_request:  # after our own lookup, so prefetching never makes the current song wait
                on_request(vid)
            if not url:
                self.send_error(502, "couldn't get this song from YouTube")
                return
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="yt-redirect", daemon=True).start()
    return srv


def find_mpv(configured: str = "mpv") -> str | None:
    """mpv from config, PATH, or the usual install folders (winget/scoop/choco on Windows)."""
    if configured and Path(configured).is_file():
        return configured
    hit = shutil.which(configured or "mpv") or shutil.which("mpv")
    if hit:
        return hit
    if IS_WIN:
        env = os.environ
        for cand in (
            Path(env.get("ProgramFiles", r"C:\Program Files")) / "MPV Player" / "mpv.exe",
            Path(env.get("ProgramFiles", r"C:\Program Files")) / "mpv" / "mpv.exe",
            Path(env.get("LOCALAPPDATA", "")) / "Programs" / "mpv" / "mpv.exe",
            Path(env.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "mpv.exe",
            Path.home() / "scoop" / "shims" / "mpv.exe",
            Path(r"C:\ProgramData\chocolatey\bin\mpv.exe"),
        ):
            if cand.is_file():
                return str(cand)
    return None


class MusicPlayer:
    def __init__(self, mpv_path="mpv", ytdl_path="", radio_tracks=25, log_dir: Path | None = None,
                 on_error: Callable[[str], None] | None = None, start_volume_pct: int = 60):
        self.mpv_path, self.ytdl_path = mpv_path, ytdl_path
        self.radio_tracks = radio_tracks
        self.log_dir = Path(log_dir) if log_dir else Path(".")
        self.on_error = on_error
        self.queue: list[dict] = []
        self.base_volume = start_volume_pct
        self.duck_ratio = 0.25
        self.ducked = False
        self._yt = None
        self._token = 0
        self.is_radio = False
        self.proc = None
        self.ipc = None
        self.resolver, self._redirect = StreamResolver(), None
        try:
            self._redirect = start_redirector(self.resolver.resolve, self._prefetch_after)
        except OSError as e:  # no local port: fall back to mpv's own (slow) yt-dlp route
            log.warning("Fast song links unavailable (%s) - using mpv's yt-dlp", e)
        self._start_mpv()

    # ---------- process management ----------
    def _ytdl(self) -> str:
        if self.ytdl_path:
            return self.ytdl_path
        bindir = Path(sys.executable).parent
        cand = bindir / ("yt-dlp.exe" if IS_WIN else "yt-dlp")
        return str(cand) if cand.exists() else (shutil.which("yt-dlp") or "yt-dlp")

    def _start_mpv(self):
        mpv = find_mpv(self.mpv_path)
        if not mpv:
            raise RuntimeError(f"mpv not found ({self.mpv_path}). Install it and/or set music.mpv_path in config.toml")
        env = os.environ.copy()
        # put this venv's bin/Scripts first so mpv finds our yt-dlp and yt-dlp finds deno
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
        if not IS_WIN and os.path.exists(IPC_PATH):
            os.unlink(IPC_PATH)
        args = [
            mpv, "--idle=yes", "--no-video", "--no-terminal", "--force-window=no",
            f"--input-ipc-server={IPC_PATH}",
            "--ytdl=yes", "--ytdl-format=bestaudio/best",
            f"--script-opts=ytdl_hook-ytdl_path={self._ytdl()}",
            f"--volume={self.base_volume}", "--volume-max=100",
            f"--user-agent={BROWSER_UA}",  # YouTube expects a browser, not "libmpv"
            "--cache=yes", "--demuxer-max-bytes=32MiB", "--prefetch-playlist=yes",
            f"--log-file={self.log_dir / 'mpv.log'}",
        ]
        flags = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
        self.proc = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=flags)
        self.ipc = MpvIPC()
        t0 = time.time()
        try:
            self.ipc.connect(timeout=45)  # a Pi 3B that's still booting can take a while
        except Exception:
            self.proc.kill()  # don't leave an orphan mpv playing to nobody
            raise
        log.info("mpv started in %.1fs (ytdl=%s)", time.time() - t0, self._ytdl())

    def warm_up(self):
        """Load yt-dlp and look one song up at start-up (connections + YouTube's settings cached), so the
        first real 'play ...' only pays for its own song."""
        t0 = time.time()
        if self.resolver.resolve("NJAv_7lHUIU"):
            log.info("yt-dlp warmed up in %.1fs", time.time() - t0)
        else:
            log.warning("yt-dlp warm-up failed - songs may be slow to start")

    def _track_url(self, t: dict) -> str:
        if self._redirect and t.get("videoId") and not t.get("url"):
            return f"http://127.0.0.1:{self._redirect.server_address[1]}/yt/{t['videoId']}"
        return _url(t)

    def _prefetch_after(self, vid: str, n: int = 2):
        """mpv just asked for this song: look up the next couple while it plays."""
        ids = [t.get("videoId") for t in self.queue]
        if vid in ids:
            i = ids.index(vid)
            self.resolver.prefetch(ids[i + 1:i + 1 + n])

    def _cmd(self, *args):
        try:
            return self.ipc.command(*args)
        except (ConnectionError, OSError):
            log.warning("mpv went away - restarting it")
            self.close()
            self._start_mpv()
            return self.ipc.command(*args)

    def _get(self, prop, default=None):
        try:
            return self._cmd("get_property", prop)
        except MpvError:
            return default

    def close(self, keep_redirect: bool = True):
        if not keep_redirect and self._redirect:
            self._redirect.shutdown()
        try:
            self.ipc and self.ipc.command("quit")
        except Exception:
            pass
        if self.ipc:
            self.ipc.close()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    # ---------- search ----------
    @property
    def yt(self):
        if self._yt is None:
            from ytmusicapi import YTMusic
            try:
                self._yt = YTMusic(language="en", location="IN")
            except TypeError:
                self._yt = YTMusic()
        return self._yt

    def _radio(self, video_id: str) -> list[dict]:
        try:
            wp = self.yt.get_watch_playlist(videoId=video_id, radio=True, limit=self.radio_tracks)
            return [_norm(t) for t in wp.get("tracks", [])]
        except Exception as e:
            log.warning("Radio lookup failed: %s", e)
            return []

    def _songs(self, query: str) -> list[dict]:
        res = [r for r in self.yt.search(query, filter="songs", limit=10) if r.get("videoId")]
        if not res:  # some Indian/indie tracks only exist as videos
            res = [r for r in self.yt.search(query, filter="videos", limit=10) if r.get("videoId")]
        return res

    def find(self, query: str, kind: str = "song") -> tuple[list[dict], str]:
        kind = (kind or "song").lower()
        if kind == "album":
            albums = self.yt.search(query, filter="albums", limit=5)
            if albums and albums[0].get("browseId"):
                alb = self.yt.get_album(albums[0]["browseId"])
                tracks = _dedupe([_norm(t) for t in alb.get("tracks", [])])
                if tracks:
                    artist = ", ".join(a["name"] for a in (alb.get("artists") or []) if a.get("name"))
                    return tracks, f"the album {alb.get('title', query)}" + (f" by {artist}" if artist else "")
        if kind in ("playlist", "mood", "genre"):
            pls = self.yt.search(query, filter="playlists", limit=5)
            for pl in pls:
                if not pl.get("browseId"):
                    continue
                full = self.yt.get_playlist(pl["browseId"], limit=100)
                tracks = _dedupe([_norm(t) for t in full.get("tracks", [])])
                if tracks:
                    if kind != "playlist":
                        random.shuffle(tracks)
                    return tracks, f"{pl.get('title', query)}"
        songs = self._songs(query)
        if not songs:
            return [], query
        seed = songs[0]
        if kind == "artist":
            q = query.lower()
            for s in songs:
                if any(q in (a.get("name") or "").lower() or (a.get("name") or "").lower() in q
                       for a in (s.get("artists") or [])):
                    seed = s
                    break
        seed_n = _norm(seed)
        tracks = _dedupe([seed_n] + self._radio(seed_n["videoId"]))
        if kind == "artist":
            name = (seed_n["artist"].split(",")[0] or query).strip()
            desc = f"songs by {name}"
        else:
            desc = seed_n["title"] + (f" by {seed_n['artist']}" if seed_n["artist"] else "")
        return tracks, desc

    # ---------- playback ----------
    def play(self, query: str, kind: str = "song") -> dict:
        try:
            tracks, desc = self.find(query, kind)
        except Exception as e:
            log.exception("YouTube Music search failed")
            return {"ok": False, "error": f"YouTube Music search failed: {e}"}
        if not tracks:
            return {"ok": False, "error": f"Couldn't find '{query}' on YouTube Music"}
        self.queue = tracks
        self.is_radio = False
        self._cmd("loadfile", self._track_url(tracks[0]), "replace")
        for t in tracks[1:]:
            self._cmd("loadfile", self._track_url(t), "append")
        self._cmd("set_property", "pause", False)
        self._apply_volume()
        self._token += 1
        self._watch(self._token)
        log.info("Queued %d tracks for %r (%s)", len(tracks), query, kind)
        return {"ok": True, "speak": f"Playing {desc}.", "queued": len(tracks)}

    def play_stream(self, url: str, title: str, thumbnail: str = "") -> dict:
        """Internet radio (or any stream URL)."""
        self.queue = [{"videoId": None, "url": url, "title": title, "artist": "", "thumbnail": thumbnail}]
        self.is_radio = True
        self._cmd("loadfile", url, "replace")
        self._cmd("set_property", "pause", False)
        self._apply_volume()
        self._token += 1
        self._watch(self._token)
        log.info("Radio: %s (%s)", title, url)
        return {"ok": True, "speak": f"Playing {title}."}

    def fade_and_pause(self, seconds: float = 6.0):
        """Gentle fade-out (sleep timer), then pause and restore the volume for next time."""
        if not self.is_playing():
            return
        start = self.base_volume * (self.duck_ratio if self.ducked else 1.0)
        steps = max(1, int(seconds / 0.25))
        for i in range(steps):
            try:
                self._cmd("set_property", "volume", round(start * (1 - (i + 1) / steps), 1))
            except MpvError:
                pass
            time.sleep(0.25)
        self._cmd("set_property", "pause", True)
        self._apply_volume()

    def _watch(self, token: int):
        """If nothing actually starts playing, tell the user instead of failing silently."""
        def run():
            t0, told = time.time(), False
            # a slow song lookup (a Pi on YouTube's JavaScript route: ~35 s) is still "trying", not failing
            while time.time() - t0 < 40 or (self.resolver.busy() and time.time() - t0 < 150):
                time.sleep(0.5)
                if token != self._token:
                    return
                if self._get("time-pos") is not None:
                    return
                if time.time() - t0 > 3 and self._get("idle-active", False):
                    break  # mpv gave up on every track
                if not told and time.time() - t0 > 15 and self.on_error:
                    told = True
                    self.on_error("YouTube's being slow with me, give me a few more seconds.")
            if token == self._token and self.on_error:
                self.on_error("Sorry, I couldn't play that. YouTube might be blocking me right now.")
        threading.Thread(target=run, daemon=True).start()

    def current(self) -> dict | None:
        """What's loaded right now (for the brain's context line and the dashboard)."""
        if not self.queue:
            return None
        try:
            if self._get("idle-active", True):
                return None
            paused = bool(self._get("pause", False))
            pos = self._get("playlist-pos", -1)
            if self.is_radio:
                t = dict(self.queue[0])
                t["song"] = (self._get("metadata/by-key/icy-title", "") or "").strip(" -")
            else:
                t = dict(self.queue[pos]) if isinstance(pos, int) and 0 <= pos < len(self.queue) else \
                    {"title": self._get("media-title", "") or "", "artist": ""}
            t.update(paused=paused, radio=self.is_radio, index=pos,
                     position=self._get("time-pos"), duration=None if self.is_radio else self._get("duration"))
            t.setdefault("thumbnail", "")
            t.setdefault("song", "")
            t.pop("url", None)
            return t
        except Exception:
            return None

    def upcoming(self, n: int = 10) -> list[dict]:
        if self.is_radio or not self.queue:
            return []
        pos = self._get("playlist-pos", -1)
        if not isinstance(pos, int) or pos < 0:
            return []
        return [{"index": i, "title": t["title"], "artist": t["artist"], "thumbnail": t.get("thumbnail", "")}
                for i, t in enumerate(self.queue[pos + 1:pos + 1 + n], start=pos + 1)]

    def jump(self, index: int) -> dict:
        if self.is_radio or not (0 <= int(index) < len(self.queue)):
            return {"ok": False, "error": "No such track in the queue"}
        self._cmd("playlist-play-index", int(index))
        self._cmd("set_property", "pause", False)
        return {"ok": True, "speak": ""}

    def seek(self, seconds: float) -> dict:
        if self.is_radio:
            return {"ok": False, "error": "You can't seek on the radio"}
        try:
            self._cmd("seek", float(seconds), "absolute")
        except MpvError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "speak": ""}

    def is_active(self) -> bool:
        return bool(self.queue) and not self._get("idle-active", True)

    def is_playing(self) -> bool:
        return self.is_active() and not self._get("pause", True)

    def pause(self) -> dict:
        if not self.is_active():
            return {"ok": False, "error": "Nothing is playing"}
        self._cmd("set_property", "pause", True)
        return {"ok": True, "speak": ""}

    def resume(self) -> dict:
        if not self.is_active():
            return {"ok": False, "error": "There's nothing to resume"}
        self._cmd("set_property", "pause", False)
        return {"ok": True, "speak": ""}

    def next(self) -> dict:
        if self.is_radio:
            return {"ok": False, "error": "You can't skip on the radio"}
        try:
            self._cmd("playlist-next", "force")
            self._cmd("set_property", "pause", False)
            return {"ok": True, "speak": ""}
        except MpvError:
            return {"ok": False, "error": "That was the last song in the queue"}

    def previous(self) -> dict:
        if self.is_radio:
            return {"ok": False, "error": "You can't go back on the radio"}
        try:
            self._cmd("playlist-prev", "force")
            self._cmd("set_property", "pause", False)
            return {"ok": True, "speak": ""}
        except MpvError:
            return {"ok": False, "error": "This is the first song in the queue"}

    def shuffle(self) -> dict:
        if self.is_radio:
            return {"ok": False, "error": "You can't shuffle the radio"}
        self._cmd("playlist-shuffle")
        return {"ok": True, "speak": "Shuffling."}

    def now_playing(self) -> dict:
        if not self.is_active():
            return {"ok": True, "speak": "Nothing is playing right now."}
        if self.is_radio:
            station = self.queue[0]["title"] if self.queue else "the radio"
            song = (self._get("metadata/by-key/icy-title", "") or "").strip(" -")
            return {"ok": True, "speak": f"You're listening to {station}." + (f" Now playing: {song}." if song else "")}
        pos = self._get("playlist-pos", -1)
        if isinstance(pos, int) and 0 <= pos < len(self.queue):
            t = self.queue[pos]
            return {"ok": True, "speak": f"This is {t['title']}" + (f" by {t['artist']}." if t["artist"] else ".")}
        title = self._get("media-title", "")
        return {"ok": True, "speak": f"This is {title}." if title else "I'm not sure what this is."}

    # ---------- volume ----------
    def _apply_volume(self):
        vol = self.base_volume * (self.duck_ratio if self.ducked else 1.0)
        try:
            self._cmd("set_property", "volume", round(vol, 1))
        except MpvError:
            pass

    def set_volume_pct(self, pct: int):
        self.base_volume = max(0, min(100, int(pct)))
        self._apply_volume()

    def duck(self, ratio: float):
        self.duck_ratio = ratio
        self.ducked = True
        self._apply_volume()

    def unduck(self):
        if self.ducked:
            self.ducked = False
            self._apply_volume()
