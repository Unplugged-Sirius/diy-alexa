"""A fake assistant for working on the dashboard without the real backend (no mic, no Claude, no mpv).

    .venv/Scripts/python assistant/webui/dev_fake_app.py [--port 8790] [--host 127.0.0.1] [--pin 1234] [--empty]

It implements the dashboard contract (snapshot / dispatch / voice_upload / bus) and simulates turns,
music progress, timers and the live mic/wake meter. Not used by the real assistant.
"""
from __future__ import annotations

import argparse
import logging
import os
import queue
import random
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from assistant.web import Dashboard  # noqa: E402

ART_PORT = 8889  # a tiny side server hands out generated album covers (SVG), so the blurred-art backdrop can be seen
ART_COLORS = [("#ff5e62", "#ff9966", "#5b247a"), ("#f857a6", "#ff5858", "#2b1055"), ("#fc4a1a", "#f7b733", "#4a0d36"),
              ("#c471f5", "#fa71cd", "#1f1147"), ("#11998e", "#38ef7d", "#0b3d2e"), ("#ee0979", "#ff6a00", "#300a24"),
              ("#8e2de2", "#4a00e0", "#ff7eb3")]


def cover_svg(i: int) -> bytes:
    a, b, c = ART_COLORS[i % len(ART_COLORS)]
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 300"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
            f'<stop offset="0" stop-color="{a}"/><stop offset="1" stop-color="{b}"/></linearGradient></defs>'
            f'<rect width="300" height="300" fill="url(#g)"/><circle cx="{90 + 25 * i % 140}" cy="200" r="95" fill="{c}" opacity=".85"/>'
            f'<circle cx="215" cy="{80 + 30 * i % 90}" r="48" fill="#fff" opacity=".22"/></svg>').encode()


def start_art_server(port: int):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Art(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            try:
                i = int(self.path.strip("/").split(".")[0])
            except ValueError:
                self.send_error(404)
                return
            body = cover_svg(i)
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(body)
    class Server(ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"  # on Windows it would let a second fake bind the same port
        daemon_threads = True

    try:
        srv = Server(("127.0.0.1", port), Art)
    except OSError:
        return  # another fake already serves the covers
    threading.Thread(target=srv.serve_forever, daemon=True).start()


class FakeBus:
    def __init__(self):
        self.subs: list[queue.Queue] = []
        self.lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=500)
        with self.lock:
            self.subs.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def publish(self, name, data):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait((name, data))
            except queue.Full:
                pass


class FakeApp:
    def __init__(self, empty: bool = False):
        self.bus = FakeBus()
        self.lock = threading.RLock()
        self.started = time.time()
        self.state, self.ringing, self.volume, self.turn = "idle", False, 6, 0
        now = time.time()
        self.settings = {"volume": 6, "wake_threshold": 0.5, "music_wake_threshold": 0.65, "quiet_hours": "22:30-07:00",
                         "quiet_volume": 3, "follow_up": True, "barge_in": True, "voice": "en-IN-NeerjaNeural",
                         "effort": "low",
                         "voices": [{"name": "en-IN-NeerjaNeural", "label": "Neerja (India, female)"},
                                    {"name": "en-IN-PrabhatNeural", "label": "Prabhat (India, male)"},
                                    {"name": "en-GB-SoniaNeural", "label": "Sonia (UK, female)"},
                                    {"name": "en-US-AriaNeural", "label": "Aria (US, female)"}]}
        self.tracks = [
            {"title": "Kesariya", "artist": "Arijit Singh, Pritam", "duration": 268},
            {"title": "Tum Hi Ho", "artist": "Arijit Singh", "duration": 262},
            {"title": "Agar Tum Saath Ho", "artist": "Alka Yagnik, Arijit Singh", "duration": 341},
            {"title": "Channa Mereya", "artist": "Arijit Singh", "duration": 289},
            {"title": "Raabta", "artist": "Arijit Singh", "duration": 243},
            {"title": "Phir Le Aya Dil", "artist": "Arijit Singh", "duration": 296},
            {"title": "<b>Ilahi</b> & \"quotes\"", "artist": "Arijit Singh <script>alert(1)</script>", "duration": 211},
        ]
        for i, t in enumerate(self.tracks):
            t["thumbnail"] = "" if i == 2 else f"http://127.0.0.1:{ART_PORT}/{i}.svg"
        self.pos_i, self.position, self.paused, self.playing = 0, 37.0, False, not empty
        self.quiet = False
        self.radio = False
        self.timers = [] if empty else [
            {"id": 1, "kind": "timer", "label": "pasta", "due": now + 7 * 60 + 12, "repeat": "", "music": "",
             "text": "pasta timer, 7 minutes left"},
            {"id": 2, "kind": "alarm", "label": "", "due": now + 8.5 * 3600, "repeat": "weekdays", "music": "",
             "text": "alarm at 7 AM tomorrow, weekdays"},
            {"id": 3, "kind": "reminder", "label": "call mum", "due": now + 2 * 3600 + 300, "repeat": "", "music": "",
             "text": "reminder to call mum at 6:30 PM today"},
        ]
        self.next_id = 10
        self.lists = {} if empty else {"shopping": ["milk", "eggs", "basmati rice", "coriander"],
                                       "to-do": ["renew passport", "book dentist"]}
        self.memory = [] if empty else ["My sister's birthday is on 4 March", "I like my coffee without sugar",
                                        "The wifi password is on the fridge"]
        self.turns = []
        if not empty:
            for i, (src, h, r, m) in enumerate([
                ("voice", "what's the weather today", "It's 24 degrees and partly cloudy in Bengaluru, with a high "
                 "of 29. No rain expected.", "claude-opus-5-5"),
                ("dashboard", "play some Arijit Singh", "Playing Kesariya by Arijit Singh, then similar songs.",
                 "claude-opus-5-5"),
                ("browser", "set a pasta timer for 8 minutes", "Pasta timer set for 8 minutes.", ""),
            ]):
                self.turn += 1
                ts = now - (3 - i) * 600
                self.turns.append({"turn": self.turn, "time": time.strftime("%H:%M:%S", time.localtime(ts)), "ts": ts,
                                   "source": src, "heard": h, "reply": r, "model": m,
                                   "tools": ["play_music"] if "play" in h else [], "first_audio": 1.2 + i * 0.3})
        self.routines = [{"name": "good morning", "instructions": "Greet me warmly, tell me the time, today's weather "
                                                                  "in one sentence and any alarms I have today."},
                         {"name": "good night", "instructions": "Wish me good night and tell me tomorrow's weather."},
                         {"name": "i'm leaving", "instructions": "Tell me if I need an umbrella today, and the time."}]
        threading.Thread(target=self._loop, daemon=True).start()

    # ---------------- contract ----------------
    def snapshot(self) -> dict:
        with self.lock:
            np = None
            if self.playing:
                t = self.tracks[self.pos_i]
                if self.radio:
                    np = {"title": "Radio Mirchi 98.3", "artist": "", "thumbnail": "", "radio": True,
                          "song": "Tum Se Hi - Mohit Chauhan", "paused": self.paused, "position": None, "duration": None}
                else:
                    np = {"title": t["title"], "artist": t["artist"], "thumbnail": t["thumbnail"], "radio": False,
                          "song": "", "paused": self.paused, "position": round(self.position, 1),
                          "duration": t["duration"]}
            q = [] if not self.playing or self.radio else [
                {"index": i, "title": t["title"], "artist": t["artist"], "thumbnail": t["thumbnail"]}
                for i, t in enumerate(self.tracks) if i > self.pos_i]
            return {
                "name": "STG", "state": self.state, "ringing": self.ringing, "volume": self.volume,
                "quiet_now": self.quiet, "ringing_label": "Wake up" if self.ringing else "", "now_playing": np, "queue": q,
                "timers": sorted([dict(t) for t in self.timers], key=lambda t: t["due"]),
                "lists": {k: list(v) for k, v in self.lists.items()}, "memory": list(self.memory),
                "turns": list(self.turns[-50:]), "routines": list(self.routines),
                "weather": {"place": "Bengaluru", "temp_c": 24, "condition": "Partly cloudy", "max_c": 29, "min_c": 18},
                "settings": dict(self.settings, volume=self.volume),
                "system": {"model": "claude-opus-5-5", "fallback": "claude-sonnet-5-5", "auth": "Foundry (Entra ID)",
                           "mic": "USB PnP Sound Device", "listen_available": True, "wake_words": ["alexa"],
                           "uptime_s": int(time.time() - self.started), "platform": "Windows-11 (fake)",
                           "version": "dev"},
            }

    def push(self):
        self.bus.publish("snapshot", self.snapshot())

    def dispatch(self, action: str, body: dict) -> dict:
        with self.lock:
            if action == "listen":
                threading.Thread(target=self._fake_turn, args=("what time is it", "voice"), daemon=True).start()
            elif action == "ask":
                text = str(body.get("text", "")).strip()
                if not text:
                    return {"ok": False, "error": "say something"}
                if text.lower() == "snooze":
                    self.ringing = False
                threading.Thread(target=self._fake_turn, args=(text, "dashboard", False), daemon=True).start()
            elif action == "announce":
                self.bus.publish("toast", {"text": "Announced: " + str(body.get("text", "")), "kind": "info"})
            elif action == "stop":
                self.ringing = False
                self.state = "idle"
                self.paused = True
            elif action == "control":
                a, v = body.get("action"), body.get("value")
                if a == "toggle":
                    self.paused = not self.paused
                elif a in ("pause", "resume"):
                    self.paused = a == "pause"
                elif a == "next":
                    self.pos_i, self.position = min(self.pos_i + 1, len(self.tracks) - 1), 0
                elif a == "previous":
                    self.pos_i, self.position = max(self.pos_i - 1, 0), 0
                elif a == "volume":
                    self.volume = max(0, min(10, int(v)))
                elif a == "seek":
                    self.position = float(v)
                elif a == "jump":
                    self.pos_i, self.position = int(v), 0
                else:
                    return {"ok": False, "error": "unknown control"}
            elif action == "timers":
                if body.get("action") == "cancel":
                    before = len(self.timers)
                    self.timers = [t for t in self.timers if t["id"] != int(body.get("id"))]
                    if len(self.timers) == before:
                        return {"ok": False, "error": "No timer with that id"}
                else:
                    kind = body.get("kind", "timer")
                    if kind == "timer":
                        due = time.time() + float(body.get("seconds") or 60)
                    else:
                        hh, mm = map(int, str(body.get("time", "07:00")).split(":"))
                        lt = time.localtime()
                        due = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
                        if due < time.time():
                            due += 86400
                    self.next_id += 1
                    self.timers.append({"id": self.next_id, "kind": kind, "label": body.get("label", ""),
                                        "due": due, "repeat": body.get("repeat", ""), "music": "", "text": kind})
            elif action == "lists":
                name, item = str(body.get("list", "")), str(body.get("item", ""))
                a = body.get("action")
                if a == "add":
                    self.lists.setdefault(name, []).append(item)
                elif a == "remove":
                    if item in self.lists.get(name, []):
                        self.lists[name].remove(item)
                elif a == "clear":
                    self.lists.pop(name, None)
            elif action == "memory":
                t = str(body.get("text", ""))
                if body.get("action") == "add":
                    self.memory.append(t)
                elif t in self.memory:
                    self.memory.remove(t)
            elif action == "routine":
                threading.Thread(target=self._fake_turn, args=(str(body.get("name")), "dashboard", False),
                                 daemon=True).start()
            elif action == "settings":
                for k, v in body.items():
                    if k == "volume":
                        self.volume = int(v)
                    elif k in self.settings:
                        self.settings[k] = v
            elif action == "snooze":
                if not self.ringing:
                    return {"ok": False, "error": "Nothing is ringing"}
                self.ringing = False
                return_msg = "Snoozed for 9 minutes."
                self.push()
                return {"ok": True, "message": return_msg}
            elif action == "quiet":  # dev only: toggle quiet hours (night mode on the Show page)
                self.quiet = not self.quiet
            elif action == "music":  # dev only: toggle playback (aurora vs album art)
                self.playing = not self.playing
            elif action == "ring":  # dev only: make the alarm ring
                self.ringing = True
            else:
                return {"ok": False, "error": f"unknown action {action}"}
        self.push()
        return {"ok": True}

    def voice_upload(self, data: bytes, content_type: str) -> dict:
        time.sleep(0.6)
        heard = f"(a {len(data) // 1024} KB {content_type} clip) what's on my shopping list"
        threading.Thread(target=self._fake_turn, args=(heard, "browser", False), daemon=True).start()
        return {"ok": True, "heard": heard}

    # ---------------- simulation ----------------
    def _set(self, state):
        with self.lock:
            self.state = state
        self.push()

    def _fake_turn(self, heard: str, source: str, listen: bool = True):
        if listen:
            self._set("listening")
            time.sleep(2.2)
        with self.lock:
            self.turn += 1
            turn = self.turn
        self.bus.publish("heard", {"turn": turn, "text": heard, "source": source})
        self._set("thinking")
        time.sleep(1.4)
        self._set("speaking")
        reply = ["Sure, here's what I found.", "It's a quarter past nine in the evening.",
                 "Anything else I can help with?"]
        for s in reply:
            self.bus.publish("sentence", {"turn": turn, "text": s})
            time.sleep(1.3)
        full = " ".join(reply)
        with self.lock:
            ts = time.time()
            self.turns.append({"turn": turn, "time": time.strftime("%H:%M:%S"), "ts": ts, "source": source,
                               "heard": heard, "reply": full, "model": "claude-opus-5-5", "tools": [],
                               "first_audio": round(random.uniform(0.9, 2.2), 2)})
        self.bus.publish("turn_end", {"turn": turn, "reply": full})
        self._set("idle")

    def _loop(self):
        rms, last_push = 40.0, time.time()
        while True:
            time.sleep(0.1)
            with self.lock:
                if self.playing and not self.paused and not self.radio:
                    self.position += 0.1
                    if self.position >= self.tracks[self.pos_i]["duration"]:
                        self.pos_i, self.position = (self.pos_i + 1) % len(self.tracks), 0
                self.timers = [t for t in self.timers if t["due"] > time.time() - 2]
                music = self.playing and not self.paused
                talking = self.state == "listening"
            target = 1400 if talking else (420 if music else 45)
            rms += (target - rms) * 0.3 + random.uniform(-0.25, 0.25) * target
            wake = random.random() * (0.12 if music else 0.04)
            if random.random() < 0.01:
                wake = random.uniform(0.3, 0.95)
            if self.bus.subs:
                thr = self.settings["music_wake_threshold"] if music else self.settings["wake_threshold"]
                self.bus.publish("level", {"rms": max(0.0, rms), "wake": wake, "threshold": thr})
            if time.time() - last_push > 5:  # like the real one: snapshot every few seconds while playing
                last_push = time.time()
                self.push()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--pin", default="")
    ap.add_argument("--empty", action="store_true", help="start with nothing playing and no data")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)-8s %(message)s")
    start_art_server(ART_PORT)
    dash = Dashboard(FakeApp(a.empty), a.host, a.port, a.pin).start()
    print(f"Fake dashboard on {dash.url} - Ctrl+C to stop", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        dash.stop()


if __name__ == "__main__":
    main()
