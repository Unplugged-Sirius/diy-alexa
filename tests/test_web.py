"""Dashboard HTTP server tests (stdlib only, no audio, no network beyond localhost):
    python -m unittest tests.test_web
"""
import http.client
import json
import logging
import queue
import socket
import threading
import time
import unittest

from assistant.web import Dashboard

logging.getLogger("web").setLevel(logging.CRITICAL)  # the error-path tests log tracebacks on purpose


class FakeBus:
    def __init__(self):
        self.subs, self.lock = [], threading.Lock()

    def subscribe(self):
        q = queue.Queue()
        with self.lock:
            self.subs.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.remove(q)

    def publish(self, name, data):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            q.put((name, data))

    @property
    def count(self):
        with self.lock:
            return len(self.subs)


class FakeApp:
    def __init__(self):
        self.bus, self.calls = FakeBus(), []
        self.snap = {"name": "TestBot", "state": "idle", "turns": []}

    def snapshot(self):
        return dict(self.snap)

    def dispatch(self, action, body):
        self.calls.append((action, body))
        if action == "boom":
            raise RuntimeError("kaboom")
        return {"ok": True, "echo": body}

    def voice_upload(self, data, content_type):
        self.calls.append(("voice", len(data), content_type))
        return {"ok": True, "heard": "hello"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


class WebBase(unittest.TestCase):
    pin = ""

    def setUp(self):
        self.app = FakeApp()
        self.dash = Dashboard(self.app, "127.0.0.1", free_port(), self.pin)
        self.dash.KEEPALIVE_S = 0.2
        self.dash.start()

    def tearDown(self):
        self.dash.stop()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.dash.port, timeout=5)
        h = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def jreq(self, method, path, body=None, headers=None):
        r, data = self.req(method, path, body, headers)
        return r.status, json.loads(data or b"null")


class Static(WebBase):
    def test_index_and_assets(self):
        r, data = self.req("GET", "/")
        self.assertEqual(r.status, 200)
        self.assertIn("text/html", r.getheader("Content-Type"))
        self.assertIn(b"<title>TestBot</title>", data)
        self.assertIn("frame-ancestors 'none'", r.getheader("Content-Security-Policy"))
        r, data = self.req("GET", "/app.js")
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.getheader("Content-Type"))
        r, _ = self.req("GET", "/app.css", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        r2, _ = self.req("GET", "/app.css", headers={"If-None-Match": r.getheader("ETag")})
        self.assertEqual(r2.status, 304)

    def test_show_mode_page(self):
        for path in ("/show", "/show/"):
            r, data = self.req("GET", path)
            self.assertEqual(r.status, 200, path)
            self.assertIn(b"<title>TestBot</title>", data)
            self.assertIn(b'src="/show.js"', data)  # absolute paths, so /show/ works too
            self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        for asset in ("/core.js", "/show.js", "/base.css", "/show.css", "/show.webmanifest"):
            self.assertEqual(self.req("GET", asset)[0].status, 200, asset)

    def test_scripts_parse_on_old_tablets(self):
        """Show mode targets old tablets (Chrome ~70, iPad Safari 12): keep the JS at ES2018 syntax."""
        import re
        from pathlib import Path
        banned = {r"\?\.(?![0-9])": "optional chaining", r"\?\?": "nullish coalescing", r"catch\s*\{": "optional catch binding",
                  r"\.flat\(": "Array.flat", r"\.at\(": "Array.at", r"replaceAll\(": "replaceAll", r"Object\.fromEntries": "fromEntries",
                  r"\bstatic\s+#|\s#[a-z]\w*\s*[=;(]": "private fields", r"^\s*(import|export)\b": "modules"}
        webui = Path(__file__).resolve().parents[1] / "assistant" / "webui"
        for js in webui.glob("*.js"):
            src = "\n".join(line.split("//")[0] if not line.lstrip().startswith("//") else "" for line in
                            js.read_text(encoding="utf-8").splitlines())
            for pattern, what in banned.items():
                m = re.search(pattern, src, re.M)
                self.assertIsNone(m, f"{js.name}: {what} ({m.group(0)!r}) won't parse on old tablets" if m else "")

    def test_no_escape_from_webui(self):
        for path in ("/../web.py", "/..%2fweb.py", "/dev_fake_app.py", "/webui/app.js", "/%2e%2e/app.py", "/nope.html"):
            r, _ = self.req("GET", path)
            self.assertEqual(r.status, 404, path)


class Api(WebBase):
    def test_state_has_server_time(self):
        code, j = self.jreq("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(j["name"], "TestBot")
        self.assertAlmostEqual(j["server_now"], time.time(), delta=5)

    def test_dispatch(self):
        code, j = self.jreq("POST", "/api/ask", {"text": "hi"})
        self.assertEqual((code, j["echo"]), (200, {"text": "hi"}))
        self.assertEqual(self.app.calls[-1], ("ask", {"text": "hi"}))
        code, j = self.jreq("POST", "/api/listen")  # empty body is fine
        self.assertEqual((code, self.app.calls[-1]), (200, ("listen", {})))

    def test_bad_requests(self):
        self.assertEqual(self.jreq("POST", "/api/ask", b"{nope", {"Content-Type": "application/json"})[0], 400)
        self.assertEqual(self.jreq("POST", "/api/ask", [1, 2])[0], 400)
        self.assertEqual(self.jreq("POST", "/api/ask", b'{"text":"x"}', {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.jreq("POST", "/api/ask", {"text": "x" * 70_000})[0], 413)
        self.assertEqual(self.jreq("POST", "/api/Bad-Name", {})[0], 404)
        self.assertEqual(self.jreq("POST", "/api/state", {})[0], 404)
        self.assertEqual(self.jreq("POST", "/elsewhere", {})[0], 404)
        self.assertEqual(self.jreq("GET", "/api/nothing")[0], 404)
        self.assertEqual(self.app.calls, [])

    def test_refused_posts_still_get_a_reply(self):
        # The server must read the body before refusing it, or Windows resets the connection and the
        # browser sees a network error instead of the 404/413 (this used to fail about 1 run in 14).
        for _ in range(20):
            self.assertEqual(self.jreq("POST", "/api/Bad-Name", {"pad": "x" * 30_000})[0], 404)
            self.assertEqual(self.jreq("POST", "/api/ask", {"text": "x" * 200_000})[0], 413)

    def test_cross_origin_post_refused(self):
        host = f"127.0.0.1:{self.dash.port}"
        code, _ = self.jreq("POST", "/api/stop", {}, {"Origin": "http://evil.example", "Host": host})
        self.assertEqual(code, 403)
        code, _ = self.jreq("POST", "/api/stop", {}, {"Origin": f"http://{host}", "Host": host})
        self.assertEqual(code, 200)

    def test_dispatch_error_is_500_json(self):
        code, j = self.jreq("POST", "/api/boom", {})
        self.assertEqual(code, 500)
        self.assertEqual(j, {"ok": False, "error": "kaboom"})

    def test_voice_upload(self):
        code, j = self.jreq("POST", "/api/voice", b"\x1aE\xdf\xa3" + b"\0" * 1000, {"Content-Type": "audio/webm;codecs=opus"})
        self.assertEqual((code, j["heard"]), (200, "hello"))
        self.assertEqual(self.app.calls[-1], ("voice", 1004, "audio/webm"))
        self.assertEqual(self.jreq("POST", "/api/voice", b"x" * 1000, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.jreq("POST", "/api/voice", b"x" * 10, {"Content-Type": "audio/ogg"})[0], 400)

    def test_voice_too_big_rejected_before_reading(self):
        c = http.client.HTTPConnection("127.0.0.1", self.dash.port, timeout=5)
        c.putrequest("POST", "/api/voice")
        c.putheader("Content-Type", "audio/webm")
        c.putheader("Content-Length", str(6 * 1024 * 1024))
        c.endheaders()  # no body sent: the server must answer from the header alone
        r = c.getresponse()
        self.assertEqual(r.status, 413)
        c.close()
        self.assertEqual(self.app.calls, [])


class Pin(WebBase):
    pin = "1234"

    def test_pin(self):
        self.assertEqual(self.req("GET", "/")[0].status, 200)  # the page itself is public; it asks for the PIN
        self.assertEqual(self.jreq("GET", "/api/state")[0], 401)
        self.assertEqual(self.jreq("GET", "/api/state", headers={"X-Pin": "12345"})[0], 401)
        self.assertEqual(self.jreq("GET", "/api/state", headers={"X-Pin": "1234"})[0], 200)
        self.assertEqual(self.jreq("GET", "/api/state?pin=1234")[0], 200)
        self.assertEqual(self.jreq("POST", "/api/ask", {"text": "x"})[0], 401)
        self.assertEqual(self.jreq("GET", "/api/state", headers={"X-Pin": "éé"})[0], 401)  # non-ascii is fine
        self.assertEqual(self.app.calls, [])

    def test_lockout_after_many_wrong_pins(self):
        for _ in range(8):
            self.assertEqual(self.jreq("GET", "/api/state", headers={"X-Pin": "0000"})[0], 401)
        self.assertEqual(self.jreq("GET", "/api/state", headers={"X-Pin": "1234"})[0], 429)


class Events(WebBase):
    def open_stream(self, path="/api/events"):
        c = http.client.HTTPConnection("127.0.0.1", self.dash.port, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertIn("text/event-stream", r.getheader("Content-Type"))
        return c, r

    @staticmethod
    def next_event(r, skip=("ping",)):
        while True:
            name, data = None, []
            while True:
                line = r.readline().decode().rstrip("\r\n")
                if not line:
                    break
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].strip())
            if name and name not in skip:
                return name, json.loads("\n".join(data))

    def test_stream_and_unsubscribe_on_disconnect(self):
        c, r = self.open_stream()
        name, snap = self.next_event(r)
        self.assertEqual((name, snap["name"]), ("snapshot", "TestBot"))
        self.assertIn("server_now", snap)
        self.assertEqual(self.app.bus.count, 1)
        self.app.bus.publish("snapshot", self.app.snapshot())  # unchanged: not re-sent
        self.app.bus.publish("heard", {"turn": 1, "text": "what's the time", "source": "voice"})
        self.assertEqual(self.next_event(r), ("heard", {"turn": 1, "text": "what's the time", "source": "voice"}))
        self.app.snap["state"] = "speaking"
        self.app.bus.publish("snapshot", self.app.snapshot())
        name, snap = self.next_event(r)
        self.assertEqual((name, snap["state"]), ("snapshot", "speaking"))
        self.assertEqual(self.next_event(r, skip=()), ("ping", {}))  # keepalive is a real event
        r.close()
        c.close()
        self.assertTrue(wait_for(lambda: self.app.bus.count == 0), "server kept the subscription after disconnect")
        self.assertTrue(wait_for(lambda: self.dash.clients == 0))

    def test_stream_needs_pin_in_query(self):
        self.dash.pin = "9876"
        c = http.client.HTTPConnection("127.0.0.1", self.dash.port, timeout=5)
        c.request("GET", "/api/events")
        self.assertEqual(c.getresponse().status, 401)
        c.close()
        c, r = self.open_stream("/api/events?pin=9876")
        self.assertEqual(self.next_event(r)[0], "snapshot")
        c.close()

    def test_stop_ends_streams(self):
        c, r = self.open_stream()
        self.next_event(r)
        self.dash.stop()
        self.assertTrue(wait_for(lambda: self.app.bus.count == 0), "stop() left a stream subscribed")
        c.close()


class Ports(unittest.TestCase):
    def test_falls_back_to_next_port(self):
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        dash = Dashboard(FakeApp(), "127.0.0.1", port, "")
        try:
            dash.start()
            self.assertGreater(dash.port, port)
            self.assertIn(str(dash.port), dash.url)
        finally:
            dash.stop()
            blocker.close()


class Https(unittest.TestCase):
    def test_https_and_plain_http_client_cannot_break_it(self):
        import ssl
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            from assistant.certs import ensure_self_signed
            cert, key = ensure_self_signed(Path(d))  # made fresh - no key material kept in the repo
            dash = Dashboard(FakeApp(), "127.0.0.1", free_port(), "", certfile=str(cert), keyfile=str(key)).start()
            try:
                self.assertTrue(dash.url.startswith("https://"))
                ctx = ssl.create_default_context()
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE

                def get():
                    c = http.client.HTTPSConnection("127.0.0.1", dash.port, timeout=5, context=ctx)
                    c.request("GET", "/api/state")
                    r = c.getresponse()
                    body = json.loads(r.read())
                    c.close()
                    return r.status, body["name"]

                self.assertEqual(get(), (200, "TestBot"))
                plain = http.client.HTTPConnection("127.0.0.1", dash.port, timeout=5)
                with self.assertRaises((http.client.HTTPException, OSError)):
                    plain.request("GET", "/api/state")
                    plain.getresponse().read()
                plain.close()
                self.assertEqual(get(), (200, "TestBot"))
            finally:
                dash.stop()


if __name__ == "__main__":
    unittest.main()
