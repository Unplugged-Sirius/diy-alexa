"""Backend pieces behind the dashboard: settings, event bus, dispatch (offline, no audio)."""
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from assistant.api import DashboardAPI
from assistant.events import EventBus
from assistant.settings import Settings
from assistant.store import Lists, Memory
from assistant.timers import Scheduler


def cfg():
    return NS(assistant=NS(name="STG", follow_up=True, city="Bengaluru", latitude=12.97, longitude=77.59),
              audio=NS(start_volume=6, quiet_hours="22:30-07:00", quiet_volume=3),
              wakeword=NS(threshold=0.5, music_threshold=0.35), barge_in=NS(enabled=True),
              tts=NS(voice="en-IN-NeerjaNeural"), llm=NS(effort="low"),
              routines=NS(**{"good morning": "do the morning thing"}))


class SettingsTests(unittest.TestCase):
    def test_validate_persist_reload(self):
        with tempfile.TemporaryDirectory() as td:
            s = Settings(cfg(), Path(td) / "s.json")
            self.assertEqual(s["volume"], 6)
            changed = s.update({"volume": 42, "follow_up": "false", "wake_threshold": 0.4})
            self.assertEqual(changed, {"volume": 10, "follow_up": False, "wake_threshold": 0.4})  # clamped
            self.assertEqual(s.update({"volume": 10}), {})  # no-op change isn't reported
            with self.assertRaises(ValueError):
                s.update({"quiet_hours": "late"})
            with self.assertRaises(ValueError):
                s.update({"rm -rf": 1})
            with self.assertRaises(ValueError):
                s.update({"voice": "../../etc"})
            again = Settings(cfg(), Path(td) / "s.json")
            self.assertEqual((again["volume"], again["follow_up"]), (10, False))
            self.assertTrue(any(v["name"] == "en-IN-PrabhatIndicNeural" for v in again.as_dict()["voices"]))
            # only real changes are saved - a later config.toml default (e.g. a new voice) still applies
            import json
            saved = json.loads((Path(td) / "s.json").read_text())
            self.assertNotIn("voice", saved)
            c2 = cfg()
            c2.tts.voice = "en-IN-ArjunIndicNeural"
            self.assertEqual(Settings(c2, Path(td) / "s.json")["voice"], "en-IN-ArjunIndicNeural")


class ConversationModeTests(unittest.TestCase):
    def test_when_the_conversation_ends(self):
        from assistant.app import Assistant
        fake = NS(last_tools=[], _END=Assistant._END)
        over = lambda text, reply, tools=(): Assistant._conversation_over(  # noqa: E731
            NS(last_tools=list(tools), _END=Assistant._END), text, reply)
        self.assertEqual(over("tell me a joke", "[laugh] Why did the dosa blush? It saw the chutney."), "")
        self.assertEqual(over("what time is it", "It's 4:15."), "")       # no question mark needed any more
        self.assertTrue(over("thanks", "Anytime!"))                         # you wrapped up
        self.assertTrue(over("ಸಾಕು", "ಸರಿ!"))
        self.assertTrue(over("STG stop", ""))                               # pure action, nothing said
        self.assertTrue(over("play kesariya", "Kesariya, coming up!", ["play_music"]))   # don't listen over music
        self.assertEqual(over("play something", "Mood for what, chill or party?", ["play_music"]), "")
        self.assertIsNotNone(fake)


class MicWatchdogTests(unittest.TestCase):
    def test_runs_without_a_mic_and_picks_one_up_later(self):
        from assistant.app import IDLE, Assistant

        class FakeMic:
            plugged, starts, rescans = False, 0, 0
            name, last_frame_t, q = "USB mic", 0.0, queue.Queue()

            def start(self):
                self.starts += 1
                if not self.plugged:
                    raise RuntimeError("no microphone connected")
                import time
                self.last_frame_t = time.time()

            def restart(self, rescan=False):
                self.rescans += rescan
                self.start()

        mic = FakeMic()
        stop = threading.Event()
        fake = NS(mic=mic, mic_live=False, state=IDLE, ringing=threading.Event(), speak_lock=threading.RLock(),
                  _stop=stop)  # the real lock is an RLock (no .locked() before 3.14 - that crashed the Pi)
        fake._speaking_now = lambda: Assistant._speaking_now(fake)
        Assistant._start_mic(fake)  # no mic: logs, doesn't raise
        self.assertFalse(fake.mic_live)
        self.assertEqual(Assistant._mic_recover(fake, 0), 1)  # tries again straight away, no wait
        mic.plugged = True
        mic.q.put(b"frame")  # audio arriving ends the back-off wait early
        self.assertEqual(Assistant._mic_recover(fake, 1), 2)
        self.assertEqual((mic.starts, mic.rescans), (3, 1))   # re-read the device list for a hot-plugged mic
        self.assertEqual(Assistant._mic_recover(fake, 2), 2)  # fresh audio: nothing to do


class OutputRoutingTests(unittest.TestCase):
    def test_no_mic_plays_straight_to_the_speaker(self):
        """Pi: PipeWire's echo-cancel filter is silent without a mic - mic state changes must move the output."""
        from unittest import mock

        from assistant.app import Assistant
        calls = []
        fake = Assistant.__new__(Assistant)       # just the mic_live property, no real start-up
        fake._mic_live, fake.mic = None, NS(system_aec=True)
        with mock.patch("assistant.audio.route_output", side_effect=lambda through_echo_cancel: calls.append(through_echo_cancel)):
            fake.mic_live = False   # start-up: no mic -> direct
            fake.mic_live = False   # no change -> nothing to do
            fake.mic_live = True    # USB mic plugged in -> through echo cancellation
            fake.mic = NS(system_aec=False)
            fake.mic_live = False   # laptop (its own echo canceller): never touches the OS output
        self.assertEqual(calls, [False, True])


class BusTests(unittest.TestCase):
    def test_publish_subscribe_and_slow_client(self):
        bus = EventBus()
        bus.publish("nobody", {})  # no subscribers: fine
        q = bus.subscribe(maxsize=2)
        for i in range(5):
            bus.publish("n", {"i": i})
        self.assertEqual([q.get_nowait()[1]["i"] for _ in range(2)], [3, 4])  # oldest dropped, never blocks
        bus.unsubscribe(q)
        self.assertEqual(bus.subscribers, 0)


class FakeApp(DashboardAPI):
    def __init__(self, td):
        self.cfg = cfg()
        self.settings = Settings(self.cfg, Path(td) / "s.json")
        self.bus = EventBus()
        self.lists = Lists(Path(td) / "l.json")
        self.memory = Memory(Path(td) / "m.json")
        self.scheduler = Scheduler(Path(td) / "t.json", lambda it: None)
        self.music = None
        self.volume = 6
        self.ran, self.stopped, self.applied = [], 0, []
        from assistant.tools import ToolBox
        self.toolbox = ToolBox(self)

    def run_turn(self, text, source="dashboard"):
        self.ran.append((text, source))

    def stop_everything(self):
        self.stopped += 1

    def set_volume(self, v, by_user=True, save=True):
        self.volume = v

    def apply_settings(self, changed):
        self.applied.append(changed)

    def get_stt(self):
        return NS(transcribe_bytes=lambda data, ct: "play some lofi" if data == b"ok" else "")


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.app = FakeApp(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_actions(self):
        a = self.app
        self.assertEqual(a.dispatch("nope", {})["ok"], False)
        self.assertTrue(a.dispatch("ask", {"text": "what's up"})["ok"])
        self.assertEqual(a.ran[-1], ("what's up", "dashboard"))
        self.assertFalse(a.dispatch("ask", {"text": "  "})["ok"])
        self.assertTrue(a.dispatch("routine", {"name": "good morning"})["ok"])
        self.assertFalse(a.dispatch("routine", {"name": "evil"})["ok"])
        self.assertFalse(a.dispatch("listen", {})["ok"])  # no mic attribute -> graceful error
        a.dispatch("stop", {})
        self.assertEqual(a.stopped, 1)
        self.assertTrue(a.dispatch("control", {"action": "volume", "value": 3})["ok"])
        self.assertEqual(a.volume, 3)
        self.assertFalse(a.dispatch("control", {"action": "next"})["ok"])  # no music player

    def test_lists_memory_timers_settings(self):
        a = self.app
        self.assertTrue(a.dispatch("lists", {"action": "add", "list": "shopping", "item": "milk"})["ok"])
        self.assertEqual(a.lists.get("shopping"), ["milk"])
        self.assertTrue(a.dispatch("lists", {"action": "remove", "list": "shopping", "item": "milk"})["ok"])
        self.assertTrue(a.dispatch("memory", {"action": "add", "text": "Priya likes jazz"})["ok"])
        self.assertEqual(a.memory.facts[0]["text"], "Priya likes jazz")
        r = a.dispatch("timers", {"action": "add", "kind": "timer", "seconds": 300, "label": "tea"})
        self.assertTrue(r["ok"])
        tid = a.scheduler.list()[0].id
        self.assertTrue(a.dispatch("timers", {"action": "cancel", "id": tid})["ok"])
        self.assertFalse(a.dispatch("timers", {"action": "add", "kind": "timer"})["ok"])  # missing seconds
        r = a.dispatch("settings", {"wake_threshold": 0.45})
        self.assertTrue(r["ok"])
        self.assertEqual(a.applied[-1], {"wake_threshold": 0.45})
        self.assertFalse(a.dispatch("settings", {"bogus": 1})["ok"])

    def test_toolbox_strips_say_and_advertises_it(self):
        a = self.app
        res = a.toolbox.run("set_timer", {"seconds": 60, "label": "tea", "say": "One minute. Chai time."})
        self.assertTrue(res["ok"])
        specs = {s["name"]: s for s in a.toolbox.specs()}
        self.assertIn("say", specs["set_timer"]["input_schema"]["properties"])
        self.assertNotIn("say", specs["get_weather"]["input_schema"]["properties"])  # Claude phrases weather itself

    def test_no_mic_plugged_in(self):
        """Voice mode on a Pi with no mic yet: the dashboard says so instead of 'listening' to nothing."""
        a = self.app
        a.mic, a.mic_live = NS(name="Echo-cancelled microphone", aec=None), False
        a.state, a.ringing, a.ringing_label, a.started, a.turns = "idle", threading.Event(), "", 0, []
        a._quiet_now, a._weather_chip = (lambda: False), (lambda: None)
        a.brain = NS(model="m", fallback_model="f")
        sysinfo = a.snapshot()["system"]
        self.assertEqual((sysinfo["listen_available"], sysinfo["mic_missing"], sysinfo["mic"]),
                         (False, True, "Not connected"))
        r = a.dispatch("listen", {})
        self.assertFalse(r["ok"])
        self.assertIn("phone", r["error"])
        a.mic_live = True
        sysinfo = a.snapshot()["system"]
        self.assertEqual((sysinfo["listen_available"], sysinfo["mic_missing"], sysinfo["mic"]),
                         (True, False, "Echo-cancelled microphone"))

    def test_voice_upload(self):
        a = self.app
        self.assertEqual(a.voice_upload(b"ok", "audio/webm"), {"ok": True, "heard": "play some lofi"})
        self.assertEqual(a.ran[-1], ("play some lofi", "browser"))
        self.assertFalse(a.voice_upload(b"noise", "audio/webm")["ok"])
        self.assertFalse(a.voice_upload(b"", "audio/webm")["ok"])

    def test_record_turn_publishes(self):
        a = self.app
        a.turns = __import__("collections").deque(maxlen=50)
        a.cfg.root = Path(self.td.name)
        (Path(self.td.name) / "logs").mkdir()
        q = a.bus.subscribe()
        a.record_turn({"turn": 3, "heard": "hi", "reply": "hello"})
        self.assertEqual(q.get_nowait(), ("turn_end", {"turn": 3, "reply": "hello"}))
        self.assertIn("ts", a.turns[0])


if __name__ == "__main__":
    unittest.main()


class StartupNoticeTests(unittest.TestCase):
    def test_new_network_address_is_announced_once(self):
        from assistant.app import Assistant, spoken_address
        self.assertEqual(spoken_address("https://192.168.0.106:8765"), "1 9 2 dot 1 6 8 dot 0 dot 1 0 6, port 8765")
        self.assertEqual(spoken_address("http://localhost:8765"), "")
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "data").mkdir()
            fake = NS(cfg=NS(root=Path(td)))
            changed = [Assistant._address_changed(fake, u) for u in (
                "https://192.168.0.106:8765", "https://192.168.0.106:8765", "https://192.168.1.40:8765",
                "https://localhost:8765")]
            self.assertEqual(changed, [False, False, True, False])  # first boot / same / moved house / ignored


class MusicRetryTests(unittest.TestCase):
    def test_music_player_is_retried_after_a_slow_boot(self):
        """mpv too slow at boot used to switch music off until the next restart."""
        from assistant.tools import ToolBox
        tries = []
        player = NS(play=lambda q, k: {"ok": True, "speak": f"Playing {q}."})

        class App:
            music = None

            def start_music(self):
                tries.append(1)
                if len(tries) >= 2:  # fails once (boot), works when asked again
                    self.music = player
                return self.music
        app = App()
        tb = ToolBox.__new__(ToolBox)
        tb.app = app
        with self.assertRaises(RuntimeError):
            tb._music()
        self.assertIs(tb._music(), player)
        self.assertEqual(len(tries), 2)


class HushTests(unittest.TestCase):
    def test_hush_cuts_speech_but_keeps_the_music(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        a = FakeApp(td.name)
        a.cancel, a.state = threading.Event(), "speaking"
        a.stop_ringing = lambda: False
        ducked = []
        a.music = NS(duck=ducked.append, unduck=lambda: None)
        a.cfg.music = NS(duck_ratio=0.25)
        self.assertTrue(a.dispatch("hush", {})["ok"])
        self.assertTrue(a.cancel.is_set())       # STG stops talking
        self.assertEqual(ducked, [0.25])         # music only turned down
        self.assertEqual(a.stopped, 0)           # not the big STOP
