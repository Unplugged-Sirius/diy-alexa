"""Built-in web dashboard / companion app (stdlib only - fine on a Raspberry Pi 3B).

Open http://<device>:8765 on a phone or laptop on the same Wi-Fi. The UI lives in assistant/webui/
(plain HTML/CSS/JS, no build step, no CDNs). This module is the HTTP server:

  GET  /                  the app (index.html, app.css, app.js, icon.svg, ...) from assistant/webui/
  GET  /show              Show mode: an always-on screen for a tablet (show.html)
  GET  /api/state         full snapshot (app.snapshot()) plus "server_now" for clock-skew correction
  GET  /api/events        Server-Sent Events: snapshot / level / heard / sentence / turn_end / toast
  POST /api/voice         raw audio body (audio/webm, audio/ogg, audio/mp4) -> app.voice_upload()
  POST /api/<action>      JSON body -> app.dispatch(action, body)

Set [web] pin in config.toml if other people share your Wi-Fi: the browser asks for it once and sends
it as an X-Pin header (or ?pin= for EventSource, which can't set headers).
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import html
import json
import logging
import os
import queue
import re
import socket
import ssl
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("web")

WEBUI = Path(__file__).resolve().with_name("webui")
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json", ".png": "image/png", ".ico": "image/x-icon",
}
COMPRESSIBLE = {".html", ".css", ".js", ".svg", ".webmanifest"}
PAGES = {"/": "index.html", "/show": "show.html", "/show/": "show.html"}
MAX_JSON = 64 * 1024
MAX_VOICE = 5 * 1024 * 1024
DRAIN_MAX = 1024 * 1024  # an over-limit body up to this size is read and discarded, so the client gets our 413
ACTION_RE = re.compile(r"^[a-z][a-z_]{0,31}$")
FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
VOICE_TYPES = ("audio/", "video/webm", "video/mp4", "application/ogg")
COALESCE = {"snapshot", "level"}   # only the newest of these matters if a client falls behind
PIN_FAILS, PIN_WINDOW_S = 8, 60.0  # after 8 wrong PINs in a minute, an address gets 429 for a while
CSP = ("default-src 'self'; img-src 'self' https: http: data:; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; media-src 'self' blob:; manifest-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets two processes bind the same port, which defeats the port fallback.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 32

    def handle_error(self, request, client_address):  # don't spray tracebacks for dropped phones
        log.debug("connection error from %s", client_address, exc_info=True)


class _Static:
    """Serves assistant/webui/* from memory (re-read when the file changes), gzipped when allowed."""

    def __init__(self, root: Path, name_fn):
        self.root, self.name_fn = root, name_fn
        self.cache: dict[str, tuple] = {}
        self.lock = threading.Lock()

    def get(self, rel: str):
        if not FILE_RE.match(rel) or Path(rel).suffix not in STATIC_TYPES:
            return None
        path = self.root / rel
        try:
            st = path.stat()
        except OSError:
            return None
        page = rel.endswith(".html")
        name = self.name_fn() if page else ""
        key = (st.st_mtime_ns, st.st_size, name)
        with self.lock:
            hit = self.cache.get(rel)
            if hit and hit[0] == key:
                return hit[1:]
        data = path.read_bytes()
        if page:
            data = data.replace(b"__NAME__", html.escape(name).encode())
        gz = gzip.compress(data, 6) if path.suffix in COMPRESSIBLE and len(data) > 512 else None
        etag = '"%s"' % hashlib.sha1(data).hexdigest()[:16]
        entry = (key, data, gz, etag, STATIC_TYPES[path.suffix])
        with self.lock:
            self.cache[rel] = entry
        return entry[1:]


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return None


class Dashboard:
    KEEPALIVE_S = 15.0  # SSE "ping" this often when idle, so phones keep the stream and dead clients are noticed
    TIMEOUT_S = 30.0    # socket timeout: a vanished phone can't pin a thread on a blocked write for long

    def __init__(self, app, host: str = "127.0.0.1", port: int = 8765, pin: str = "",
                 certfile: str = "", keyfile: str = ""):
        """certfile/keyfile (optional): serve HTTPS. Browsers only allow the microphone on https:// or localhost,
        so this is what makes "talk from this phone" work across the LAN (a self-signed cert is fine)."""
        self.app, self.host, self.port, self.pin = app, host, int(port), str(pin or "")
        self.certfile, self.keyfile = str(certfile or ""), str(keyfile or "")
        self.httpd: _Server | None = None
        self.url = ""
        self._stopping = threading.Event()
        self._fails: dict[str, deque] = {}
        self._fails_lock = threading.Lock()
        self._clients = 0
        self._clients_lock = threading.Lock()
        self._name = None
        self.static = _Static(WEBUI, self._app_name)

    # ---------------- helpers ----------------
    def _app_name(self) -> str:
        if self._name is None:
            name = None
            try:
                name = self.app.cfg.assistant.name
            except Exception:
                try:
                    name = (self.app.snapshot() or {}).get("name")
                except Exception:
                    pass
            self._name = str(name or "Assistant")
        return self._name

    def _pin_ok(self, got: str, ip: str) -> bool | None:
        """True/False, or None if this address is locked out for too many wrong PINs."""
        if not self.pin:
            return True
        now = time.monotonic()
        with self._fails_lock:
            q = self._fails.get(ip)
            while q and now - q[0] > PIN_WINDOW_S:
                q.popleft()
            if q is not None and len(q) >= PIN_FAILS:
                return None
            if hmac.compare_digest(got.encode("utf-8"), self.pin.encode("utf-8")):
                return True
            self._fails.setdefault(ip, deque()).append(now)
            if len(self._fails) > 256:  # don't grow forever on a noisy network
                self._fails = {k: v for k, v in self._fails.items() if v and now - v[-1] < PIN_WINDOW_S}
            return False

    @property
    def clients(self) -> int:
        return self._clients

    # ---------------- lifecycle ----------------
    def start(self):
        handler = _make_handler(self)
        last_err = None
        for port in range(self.port, self.port + 10):  # if the port is taken, try the next few
            try:
                self.httpd = _Server((self.host, port), handler)
                self.port = port
                break
            except OSError as e:
                last_err = e
        else:
            raise last_err
        scheme = "http"
        if self.certfile:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(self.certfile, self.keyfile or None)
            # Handshake lazily in the request thread, so one slow client can't stall the accept loop.
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)
            scheme = "https"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.5},
                         name="web", daemon=True).start()
        if self.host in ("0.0.0.0", "", "::"):
            ip = _lan_ip()
            self.url = f"{scheme}://{ip or 'localhost'}:{self.port}"
            extra = f"  (on this machine: {scheme}://localhost:{self.port})" if ip else ""
        else:
            shown = "localhost" if self.host in ("127.0.0.1", "localhost", "::1") else self.host
            self.url, extra = f"{scheme}://{shown}:{self.port}", ""
        log.info("Dashboard: %s%s%s", self.url, extra, "  (PIN protected)" if self.pin else "")
        return self

    def stop(self):
        self._stopping.set()  # SSE loops notice within a second and unsubscribe
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None


def _make_handler(dash: Dashboard):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Dashboard/2"
        sys_version = ""
        timeout = dash.TIMEOUT_S

        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.address_string(), *args)

        # ---------- responses ----------
        def _headers(self, code: int, ctype: str, length: int | None, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if length is not None:
                self.send_header("Content-Length", str(length))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()

        def _json(self, obj, code: int = 200):
            body = json.dumps(obj, default=str, separators=(",", ":")).encode()
            self._headers(code, "application/json", len(body), {"Cache-Control": "no-store"})
            self.wfile.write(body)

        def _err(self, code: int, msg: str):
            self._drain()
            self.close_connection = True
            self._json({"ok": False, "error": msg}, code)

        def _drain(self):
            """Read an unread request body before answering: closing a socket with unread data makes Windows (and
            some phones) reset the connection, so the browser would see a network error instead of our reply."""
            if self.command != "POST" or getattr(self, "_body_done", False):
                return
            self._body_done = True
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            limit = MAX_VOICE if urlparse(self.path).path == "/api/voice" else max(MAX_JSON, DRAIN_MAX)
            if 0 < n <= limit and not self.headers.get("Transfer-Encoding"):
                try:
                    while n > 0:  # read and throw away, in chunks
                        got = self.rfile.read(min(n, 65536))
                        if not got:
                            break
                        n -= len(got)
                except OSError:
                    pass

        # ---------- auth ----------
        def _query(self) -> dict:
            return parse_qs(urlparse(self.path).query)

        def _authed(self) -> bool:
            got = self.headers.get("X-Pin") or self._query().get("pin", [""])[0]
            ok = dash._pin_ok(got, self.client_address[0])
            if ok is None:
                self._err(429, "too many wrong PINs - wait a minute")
                return False
            if not ok:
                self._err(401, "pin required")
                return False
            return True

        def _same_origin(self) -> bool:
            """Blocks other websites from POSTing to the device (CSRF). Browsers always send Origin on POST."""
            origin = self.headers.get("Origin")
            if origin is None:
                return True  # curl, scripts, tests
            return urlparse(origin).netloc.lower() == (self.headers.get("Host") or "").lower()

        # ---------- GET ----------
        def do_GET(self):
            path = urlparse(self.path).path
            try:
                if path == "/api/state":
                    if self._authed():
                        self._state()
                    return
                if path == "/api/events":
                    if self._authed():
                        self._events()
                    return
                if path.startswith("/api/"):
                    return self._err(404, "not found")
                self._static(path)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
                self.close_connection = True

        def _static(self, path: str):
            rel = PAGES.get(path) or path.lstrip("/")
            hit = dash.static.get(rel)
            if not hit:
                return self._err(404, "not found")
            data, gz, etag, ctype = hit
            extra = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
            if rel.endswith(".html"):
                extra["Content-Security-Policy"] = CSP
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                return
            if gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                data = gz
                extra["Content-Encoding"] = "gzip"
            self._headers(200, ctype, len(data), extra)
            self.wfile.write(data)

        def _snapshot_json(self) -> str:
            snap = dash.app.snapshot() or {}
            body = json.dumps(snap, default=str, separators=(",", ":"))
            return body

        @staticmethod
        def _with_now(body: str) -> str:
            # Lets the browser correct for clock skew (timer countdowns use the device's epoch times).
            now = '{"server_now":%.3f' % time.time()
            return now + ("}" if body in ("{}", "") else "," + body[1:])

        def _state(self):
            try:
                body = self._with_now(self._snapshot_json()).encode()
            except Exception as e:
                log.exception("snapshot failed")
                return self._err(500, str(e))
            self._headers(200, "application/json", len(body), {"Cache-Control": "no-store"})
            self.wfile.write(body)

        def _events(self):
            bus = getattr(dash.app, "bus", None)
            if bus is None:
                return self._err(503, "events unavailable")
            q = bus.subscribe()
            with dash._clients_lock:
                dash._clients += 1
            self.close_connection = True
            try:
                self._headers(200, "text/event-stream; charset=utf-8", None,
                              {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "close"})
                last_snap = self._snapshot_json()
                self.wfile.write(b"retry: 3000\n\n" + self._frame("snapshot", self._with_now(last_snap)))
                last_write = time.monotonic()
                while not dash._stopping.is_set():
                    try:
                        first = q.get(timeout=min(1.0, dash.KEEPALIVE_S))
                    except queue.Empty:
                        if time.monotonic() - last_write >= dash.KEEPALIVE_S:
                            self.wfile.write(b"event: ping\ndata: {}\n\n")  # a real event: lets the page spot a dead stream
                            last_write = time.monotonic()
                        continue
                    batch = [first]
                    while len(batch) < 1000:
                        try:
                            batch.append(q.get_nowait())
                        except queue.Empty:
                            break
                    out, seen = [], set()
                    for item in reversed(batch):  # keep the newest snapshot/level, in its place
                        try:
                            name, data = item
                        except (TypeError, ValueError):
                            continue
                        if name in COALESCE:
                            if name in seen:
                                continue
                            seen.add(name)
                        out.append((str(name), data))
                    chunks = []
                    for name, data in reversed(out):
                        body = data if isinstance(data, str) else json.dumps(data, default=str, separators=(",", ":"))
                        if name == "snapshot":
                            if body == last_snap:
                                continue  # nothing changed for this client
                            last_snap = body
                            body = self._with_now(body)
                        chunks.append(self._frame(name, body))
                    if chunks:
                        self.wfile.write(b"".join(chunks))
                        last_write = time.monotonic()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout, OSError):
                pass  # client went away
            except Exception:
                log.exception("event stream failed")
            finally:
                bus.unsubscribe(q)
                with dash._clients_lock:
                    dash._clients -= 1

        @staticmethod
        def _frame(name: str, body: str) -> bytes:
            body = body.replace("\r", "").replace("\n", "\ndata: ")  # JSON has no raw newlines; be safe anyway
            return f"event: {name}\ndata: {body}\n\n".encode("utf-8")

        # ---------- POST ----------
        def _read_body(self, limit: int) -> bytes | None:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._err(400, "bad Content-Length")
                return None
            if self.headers.get("Transfer-Encoding"):
                self._err(411, "Content-Length required")
                return None
            if n < 0 or n > limit:
                if n > DRAIN_MAX:
                    self._body_done = True  # far too big: refuse without reading it
                self._err(413, f"body too large (max {limit // 1024} KB)")
                return None
            self._body_done = True
            return self.rfile.read(n) if n else b""

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                if not path.startswith("/api/"):
                    return self._err(404, "not found")
                if not self._same_origin():
                    return self._err(403, "cross-origin request refused")
                if not self._authed():
                    return
                action = path[5:]
                if action == "voice":
                    return self._voice()
                if action in ("state", "events") or not ACTION_RE.match(action):
                    return self._err(404, "unknown action")
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                raw = self._read_body(MAX_JSON)
                if raw is None:
                    return
                if raw and ctype != "application/json":
                    return self._err(415, "send application/json")
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except ValueError:
                    return self._err(400, "bad json")
                if not isinstance(body, dict):
                    return self._err(400, "body must be a JSON object")
                try:
                    res = dash.app.dispatch(action, body)
                except Exception as e:
                    log.exception("dashboard action %s failed", action)
                    return self._err(500, str(e) or e.__class__.__name__)
                self._json(res if isinstance(res, dict) else {"ok": True})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
                self.close_connection = True

        def _voice(self):
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not ctype.startswith(VOICE_TYPES):
                return self._err(415, "send audio/webm, audio/ogg or audio/mp4")
            data = self._read_body(MAX_VOICE)
            if data is None:
                return
            if len(data) < 200:
                return self._err(400, "recording too short")
            try:
                res = dash.app.voice_upload(data, ctype)
            except Exception as e:
                log.exception("voice upload failed")
                return self._err(500, str(e) or e.__class__.__name__)
            self._json(res if isinstance(res, dict) else {"ok": True})

    return Handler
