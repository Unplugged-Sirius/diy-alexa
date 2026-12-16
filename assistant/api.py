"""Everything the dashboard can see and do. Mixed into Assistant (app.py).

Contract used by web.py:
  app.snapshot() -> dict            full state
  app.dispatch(action, body) -> dict  POST /api/<action>
  app.voice_upload(bytes, mime)     POST /api/voice (browser mic recording)
  app.bus                           EventBus: snapshot / level / heard / sentence / turn_end / toast
"""
from __future__ import annotations

import json
import logging
import platform
import threading
import time
from datetime import datetime

log = logging.getLogger("api")
VERSION = "2.0"


class DashboardAPI:
    # ---------------- state ----------------
    def snapshot(self) -> dict:
        from .llm import auth_mode
        cur = self.music.current() if self.music else None
        mic = getattr(self, "mic", None)
        live = mic is not None and bool(getattr(self, "mic_live", True))
        routines = getattr(self.cfg, "routines", None)
        return {
            "name": self.cfg.assistant.name,
            "state": self.state,
            "ringing": self.ringing.is_set(),
            "ringing_label": self.ringing_label if self.ringing.is_set() else "",
            "volume": self.volume,
            "quiet_now": self._quiet_now(),
            "now_playing": cur,
            "queue": self.music.upcoming(10) if (self.music and cur) else [],
            "timers": [{"id": i.id, "kind": i.kind, "label": i.label, "due": i.due, "repeat": i.repeat,
                        "music": i.music, "text": i.describe()} for i in self.scheduler.list()],
            "lists": {n: self.lists.get(n) for n in self.lists.names()},
            "memory": [f["text"] for f in self.memory.facts],
            "turns": list(self.turns),
            "routines": [{"name": k, "instructions": v} for k, v in (vars(routines).items() if routines else [])],
            "weather": self._weather_chip(),
            "settings": self.settings.as_dict(),
            "system": {
                "model": self.brain.model, "fallback": self.brain.fallback_model, "auth": auth_mode(),
                "mic": (getattr(mic, "name", "") if live else "Not connected") if mic else "",
                "aec": bool(getattr(mic, "aec", None)) or bool(getattr(mic, "system_aec", False)),
                "listen_available": live,
                "mic_missing": mic is not None and not live,  # voice mode, but nothing plugged in (yet)
                "wake_words": list(getattr(getattr(self, "wake", None), "names", []) or []),
                "uptime_s": int(time.time() - self.started),
                "platform": f"{platform.system()} {platform.machine()}",
                "version": VERSION,
            },
        }

    def _weather_chip(self):
        try:
            from . import weather
            a = self.cfg.assistant
            hit = weather._CACHE.get((round(a.latitude, 2), round(a.longitude, 2)))
            if not hit:
                return None
            w = hit[1]
            today = (w.get("forecast") or [{}])[0]
            return {"place": a.city, "temp_c": w["now"].get("temp_c"), "condition": w["now"].get("condition"),
                    "max_c": today.get("max_c"), "min_c": today.get("min_c")}
        except Exception:
            return None

    def _snapshot_pusher(self):
        """While a dashboard is open: push the snapshot when anything changes (and every 5 s anyway)."""
        last, last_t = "", 0.0
        while not self._stop.is_set():
            self._stop.wait(0.5)
            if not self.bus.subscribers:
                last = ""
                continue
            try:
                snap = self.snapshot()
                key = dict(snap)
                key["system"] = {k: v for k, v in snap["system"].items() if k != "uptime_s"}
                if key.get("now_playing"):
                    key["now_playing"] = {k: v for k, v in key["now_playing"].items() if k != "position"}
                sig = json.dumps(key, sort_keys=True, default=str)
                if sig != last or time.time() - last_t > 5:
                    last, last_t = sig, time.time()
                    self.bus.publish("snapshot", snap)
            except Exception:
                log.exception("snapshot failed")

    def toast(self, text: str, kind: str = "info"):
        self.bus.publish("toast", {"text": text, "kind": kind})

    # ---------------- actions ----------------
    def dispatch(self, action: str, body: dict) -> dict:
        body = body or {}
        fn = getattr(self, f"_act_{action}", None)
        if fn is None:
            return {"ok": False, "error": f"unknown action {action!r}"}
        try:
            res = fn(body)
        except (ValueError, TypeError, KeyError) as e:
            return {"ok": False, "error": str(e)}
        return res if isinstance(res, dict) else {"ok": True}

    def _act_listen(self, body):
        if getattr(self, "mic", None) is None:
            return {"ok": False, "error": "No microphone in text mode - use the browser mic or type instead"}
        if not getattr(self, "mic_live", True):
            return {"ok": False, "error": "No microphone is plugged into the speaker - hold the button to talk "
                                          "from this phone, or type"}
        self.start_listening(source="dashboard")
        return {"ok": True}

    def _act_ask(self, body):
        text = str(body.get("text", "")).strip()[:1000]
        if not text:
            return {"ok": False, "error": "empty"}
        self.run_turn(text, source=str(body.get("source") or "dashboard"))
        return {"ok": True}

    def _act_announce(self, body):
        text = str(body.get("text", "")).strip()[:500]
        if not text:
            return {"ok": False, "error": "empty"}

        def go():
            from . import sounds
            self.chime(sounds.reminder_chime(), block=True)
            self.say(text)
        threading.Thread(target=go, daemon=True).start()
        return {"ok": True}

    def _act_snooze(self, body):
        msg = self.snooze()
        ok = not msg.startswith("There's nothing")
        if ok:
            self.say_async(msg)
        return {"ok": ok, "message": msg} if ok else {"ok": False, "error": msg}

    def _act_hush(self, body):
        """A phone/tablet is about to listen: cut the speech (and any alarm) off and turn the music down - but
        keep it playing (that's what "stop" is for). The turn that follows turns the music back up."""
        if hasattr(self, "hush"):
            self.hush()
        else:
            self.cancel.set()
        self.stop_ringing()
        m = getattr(self, "music", None)
        if m:
            m.duck(float(getattr(getattr(self.cfg, "music", None), "duck_ratio", 0.25) or 0.25))
            threading.Timer(25, lambda: m.unduck() if self.state == "idle" else None).start()  # gave up talking
        return {"ok": True}

    def _act_stop(self, body):
        self.stop_everything()
        return {"ok": True}

    def _act_control(self, body):
        a, v, m = body.get("action"), body.get("value"), self.music
        if a == "volume":
            self.set_volume(int(v), by_user=True)
            return {"ok": True, "volume": self.volume}
        if a == "stop":
            self.stop_everything()
            return {"ok": True}
        if not m:
            return {"ok": False, "error": "Music isn't available (is mpv installed?)"}
        if a == "toggle":
            res = m.pause() if m.is_playing() else m.resume()
        elif a in ("pause", "resume", "next", "previous", "shuffle"):
            res = getattr(m, a)()
        elif a == "seek":
            res = m.seek(float(v))
        elif a == "jump":
            res = m.jump(int(v))
        else:
            return {"ok": False, "error": f"unknown control {a!r}"}
        return {"ok": bool(res.get("ok")), **({"error": res["error"]} if not res.get("ok") else {})}

    def _act_timers(self, body):
        tb, a = self.toolbox, body.get("action")
        if a == "cancel":
            n = self.scheduler.cancel(item_id=int(body["id"]))
            return {"ok": True} if n else {"ok": False, "error": "That one has already gone off or been cancelled"}
        if a != "add":
            return {"ok": False, "error": f"unknown timers action {a!r}"}
        kind, label = body.get("kind", "timer"), str(body.get("label") or "")
        if kind == "timer":
            res = tb.t_set_timer(int(body["seconds"]), label)
        elif kind == "alarm":
            res = tb.t_set_alarm(str(body["time"]), label, str(body.get("repeat") or ""), str(body.get("music") or ""))
        elif kind == "reminder":
            if not label:
                return {"ok": False, "error": "a reminder needs a message"}
            res = tb.t_set_reminder(label, seconds_from_now=body.get("seconds"), at=body.get("time"))
        else:
            return {"ok": False, "error": f"unknown kind {kind!r}"}
        return {"ok": bool(res.get("ok")), "message": res.get("speak") or res.get("error", "")}

    def _act_lists(self, body):
        a, name, item = body.get("action"), str(body.get("list") or "shopping"), str(body.get("item") or "").strip()
        if a == "add" and item:
            added, dupes = self.lists.add(name, [item])
            return {"ok": True, "added": added, "duplicates": dupes}
        if a == "remove" and item:
            removed, missing = self.lists.remove(name, [item])
            if not removed:
                return {"ok": False, "error": f"{item} isn't on the {self.lists.norm_name(name)} list"}
            return {"ok": True, "removed": removed}
        if a == "clear":
            return {"ok": True, "cleared": self.lists.clear(name)}
        return {"ok": False, "error": "need action add/remove (with item) or clear"}

    def _act_memory(self, body):
        a, text = body.get("action"), str(body.get("text") or "").strip()
        if not text:
            return {"ok": False, "error": "empty"}
        if a == "add":
            self.memory.add(text)
            return {"ok": True}
        if a == "forget":
            return {"ok": True, "forgotten": self.memory.forget(text)}
        return {"ok": False, "error": f"unknown memory action {a!r}"}

    def _act_routine(self, body):
        name = str(body.get("name") or "")
        routines = getattr(self.cfg, "routines", None)
        if not routines or name not in vars(routines):
            return {"ok": False, "error": f"no routine called {name!r}"}
        self.run_turn(name, source="dashboard")
        return {"ok": True}

    def _act_settings(self, body):
        changed = self.settings.update({k: v for k, v in body.items()})
        self.apply_settings(changed)
        return {"ok": True, "changed": changed, "settings": self.settings.as_dict()}

    # ---------------- browser mic ----------------
    def voice_upload(self, data: bytes, content_type: str) -> dict:
        if not data:
            return {"ok": False, "error": "empty recording"}
        stt = self.get_stt()
        if stt is None:
            return {"ok": False, "error": "Speech-to-text isn't configured (GROQ_API_KEY)"}
        t0 = time.time()
        try:
            text = stt.transcribe_bytes(data, content_type)
        except Exception as e:
            log.error("Browser voice STT failed: %s", e)
            return {"ok": False, "error": "Couldn't transcribe that"}
        log.info("HEARD from browser (%.2fs): %r", time.time() - t0, text)
        if not text:
            return {"ok": False, "error": "I didn't catch that", "heard": ""}
        self.run_turn(text, source="browser")
        return {"ok": True, "heard": text}

    def record_turn(self, rec: dict):
        rec.setdefault("ts", time.time())
        self.turns.append(rec)
        self.bus.publish("turn_end", {"turn": rec.get("turn"), "reply": rec.get("reply", "")})
        try:
            with open(self.cfg.root / "logs" / "turns.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({**rec, "date": datetime.now().isoformat(timespec="seconds")},
                                   ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass
