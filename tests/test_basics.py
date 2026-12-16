"""Offline tests: python -m unittest discover -s tests   (no network, no audio devices needed)."""
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np

from assistant import fastpath
from assistant.audio import StreamResampler
from assistant.store import Lists, Memory
from assistant.timers import (Item, Scheduler, next_occurrence, normalize_repeat, parse_local, parse_repeat,
                              speak_duration)
from assistant.tts import SentenceSplitter, clean_for_speech


class Imports(unittest.TestCase):
    def test_every_module_imports(self):
        import importlib
        import pkgutil

        import assistant
        for m in pkgutil.iter_modules(assistant.__path__):
            importlib.import_module(f"assistant.{m.name}")  # catches syntax errors in files no test touches

    def test_wake_word_needs_no_scipy(self):
        """The Pi has no scipy / scikit-learn (training-only deps of openwakeword): the STG model must still load."""
        import subprocess
        import sys
        code = ("import sys; sys.modules['scipy'] = sys.modules['sklearn'] = None\n"  # = not installed
                "from assistant.wakeword import WakeWord\n"
                "w = WakeWord('models/stg.onnx'); print(w.names, w.score(__import__('numpy').zeros(1280, 'int16')))")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           cwd=Path(__file__).resolve().parent.parent, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("['stg']", r.stdout)


class FastPath(unittest.TestCase):
    def test_commands(self):
        cases = {
            "Alexa, stop.": ("stop", None), "stop the music": ("stop", None), "Pause": ("pause", None),
            "next song please": ("next", None), "Volume 5": ("vol_set", 5), "set the volume to eight": ("vol_set", 8),
            "louder": ("vol_up", None), "what's playing": ("what_playing", None),
            "What time is it?": ("time", None), "what's the date today": ("date", None), "what's today's date": ("date", None),
            "snooze": ("snooze", None), "Alexa snooze the alarm": ("snooze", None), "kitne baje hain": ("time", None),
            "play kesariya": None, "what time is it in London": None,
        }
        for text, want in cases.items():
            self.assertEqual(fastpath.match(text), want, text)

    def test_kannada(self):
        from assistant.stt import is_junk
        from assistant.tts import AzureVoice, has_kannada
        self.assertEqual(fastpath.match("volume ಸ್ವಲ್ಪ ಕಡಿಮೆ ಮಾಡು."), ("vol_down", None))
        self.assertEqual(fastpath.match("STG, ನಿಲ್ಲಿಸು"), ("stop", None))
        self.assertEqual(fastpath.normalize("Kesariya ಹಾಡು ಹಾಕು!"), "kesariya ಹಾಡು ಹಾಕು")  # vowel signs kept
        self.assertFalse(is_junk("ನಾಳೆ ಬೆಳಿಗ್ಗೆ alarm ಇಡು"))  # Kannada isn't "empty"
        self.assertTrue(is_junk("Thank you."))
        self.assertTrue(has_kannada("ಇವತ್ತು weather") and not has_kannada("weather"))
        ssml = AzureVoice.__new__(AzureVoice)
        ssml.voice, ssml.rate = "en-IN-PrabhatIndicNeural", "+0%"
        out = ssml.ssml("Kesariya play ಮಾಡ್ತೀನಿ & enjoy")
        self.assertIn('<lang xml:lang="kn-IN">ಮಾಡ್ತೀನಿ </lang>', out)
        self.assertIn("&amp; enjoy", out)

    def test_expressions(self):
        from assistant.tts import TTS, AzureVoice, SarvamVoice, parse_expression, strip_tags
        self.assertEqual(parse_expression("[laugh] Haha, Maggi at 3 AM?"), ("laugh", "Haha, Maggi at 3 AM?"))
        self.assertEqual(parse_expression("[Laughs] okay"), ("laugh", "okay"))        # aliases + case
        self.assertEqual(parse_expression("[weird] hi [excited] there")[1], "hi there")  # never spoken
        self.assertEqual(parse_expression("plain"), (None, "plain"))
        self.assertEqual(strip_tags("[sad] ಛೇ, sorry."), "ಛೇ, sorry.")
        az = AzureVoice.__new__(AzureVoice)
        az.voice, az.rate = "en-IN-ArjunIndicNeural", "+5%"
        self.assertIn("rate='+12%'", az.ssml("Wow!", "excited"))   # base +5% plus excited +7%
        self.assertIn("volume='-40%'", az.ssml("psst", "whisper"))
        # picking a voice by name moves the engine that owns it to the front
        sv = SarvamVoice.__new__(SarvamVoice)
        sv.voice = "chetan_kn_conversation"
        tts = TTS([sv, az])
        tts.voice = "en-IN-PrabhatIndicNeural"
        self.assertEqual((tts.provider, tts.voice), ("azure", "en-IN-PrabhatIndicNeural"))
        tts.voice = "gokul"
        self.assertEqual((tts.provider, tts.voice), ("sarvam", "gokul"))

    def test_custom_name_and_routines(self):
        fastpath.set_wake_name("Jarvis")
        self.assertEqual(fastpath.match("Jarvis, stop"), ("stop", None))
        self.assertEqual(fastpath.match_routine("Good morning!", {"good morning": "X"}), "X")
        self.assertIsNone(fastpath.match_routine("good morning to you", {"good morning": "X"}))


class Endpointing(unittest.TestCase):
    def test_sounds_unfinished(self):
        yes = ["So basically, what I wanna know is,", "What is the weather and", "Tell me about um", "remind me to..."]
        no = ["What's the weather like?", "Play Kesariya.", "Set a timer for 5 minutes", "Stop", "How do I cook dal?"]
        for t in yes:
            self.assertTrue(fastpath.sounds_unfinished(t), t)
        for t in no:
            self.assertFalse(fastpath.sounds_unfinished(t), t)

    def test_long_talk_allows_longer_pauses(self):
        from assistant.vad import Endpointer
        ep = Endpointer(end_silence_s=0.8, end_silence_long_s=1.4, long_after_s=2.5)
        ep.is_speech = lambda f, amb: bool(f[0])  # fake VAD: frame value 1 = speech
        speech, quiet = np.ones(1280, np.int16), np.zeros(1280, np.int16)

        def run(pattern, **kw):
            it = iter(pattern + [quiet] * 100)
            out = ep.capture(lambda: next(it), ignore_first_s=0.0, **kw)
            return 0 if out is None else len(out) // 1280

        short_cmd = [speech] * 15 + [quiet] * 13 + [speech] * 10  # 1.2 s speech, then a 1.04 s pause
        self.assertLess(run(short_cmd), 30)                        # short command ends at the pause
        long_talk = [speech] * 40 + [quiet] * 13 + [speech] * 10   # 3.2 s speech, then the same pause
        self.assertGreater(run(long_talk), 60)                     # keeps listening through it
        self.assertGreater(run(short_cmd, prior_speech_s=5.0), 30)  # a continuation remembers earlier talk


class Timers(unittest.TestCase):
    def test_repeat_parsing(self):
        self.assertEqual(parse_repeat("weekdays"), {0, 1, 2, 3, 4})
        self.assertEqual(parse_repeat("Mon, Wed"), {0, 2})
        self.assertEqual(normalize_repeat("monday,tuesday,wednesday,thursday,friday"), "weekdays")
        self.assertEqual(normalize_repeat(""), "")
        with self.assertRaises(ValueError):
            parse_repeat("fortnightly")

    def test_next_occurrence(self):
        fri_8pm = datetime(2026, 12, 18, 20, 0)  # a Friday
        self.assertEqual(next_occurrence(fri_8pm, 7, 0, {0, 1, 2, 3, 4}), datetime(2026, 12, 21, 7, 0))  # Monday
        self.assertEqual(next_occurrence(fri_8pm, 21, 0, set()), datetime(2026, 12, 18, 21, 0))
        self.assertEqual(next_occurrence(fri_8pm, 20, 0, set()), datetime(2026, 12, 19, 20, 0))

    def test_parse_local(self):
        self.assertEqual(parse_local("2026-12-25T07:30"), datetime(2026, 12, 25, 7, 30))
        t = parse_local("7:30 pm")
        self.assertEqual((t.hour, t.minute), (19, 30))
        self.assertGreater(t, datetime.now())
        t = parse_local("06:05")
        self.assertEqual((t.hour, t.minute), (6, 5))

    def test_speak_duration(self):
        self.assertEqual(speak_duration(90), "1 minute and 30 seconds")
        self.assertEqual(speak_duration(3600 * 2 + 60), "2 hours and 1 minute")

    def test_scheduler_fires_and_repeats(self):
        with tempfile.TemporaryDirectory() as td:
            fired = []
            s = Scheduler(Path(td) / "t.json", fired.append)
            s.add("timer", time.time() + 0.3, "pasta")
            rep = s.add("alarm", time.time() + 0.3, "gym", repeat="daily")
            s.add("sleep", time.time() + 100)
            s.add("sleep", time.time() + 200)  # replaces the first sleep timer
            self.assertEqual(len(s.list("sleep")), 1)
            s.start()
            time.sleep(1.0)
            s.stop()
            self.assertEqual(sorted(i.label for i in fired), ["gym", "pasta"])
            again = [i for i in s.list("alarm") if i.id == rep.id]
            self.assertEqual(len(again), 1)  # the daily alarm rolled forward instead of disappearing
            self.assertGreater(again[0].due, time.time() + 23 * 3600)
            # persisted + reloads (with the repeat)
            s2 = Scheduler(Path(td) / "t.json", lambda i: None)
            self.assertEqual({i.kind for i in s2.list()}, {"alarm", "sleep"})
            self.assertIn("every day", s2.list("alarm")[0].describe())

    def test_old_json_without_new_fields_loads(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "t.json"
            p.write_text(json.dumps([{"id": 3, "kind": "timer", "due": time.time() + 60, "label": ""}]))
            s = Scheduler(p, lambda i: None)
            self.assertEqual(len(s.list()), 1)
            self.assertEqual(s.add("timer", time.time() + 5).id, 4)


class Splitter(unittest.TestCase):
    def feed_all(self, chunks):
        sp = SentenceSplitter()
        out = []
        for c in chunks:
            out += sp.feed(c)
        return out + sp.flush()

    def test_streamed_sentences(self):
        self.assertEqual(self.feed_all(["It's 28 deg", "rees. Light ", "rain later! Take an umbrella."]),
                         ["It's 28 degrees.", "Light rain later!", "Take an umbrella."])

    def test_abbreviations_numbers_initials(self):
        out = self.feed_all(["Dr. Sharma said A. R. Rahman earns 2.5 lakh. Wow."])
        self.assertEqual(out, ["Dr. Sharma said A. R. Rahman earns 2.5 lakh.", "Wow."])

    def test_eager_first_clause(self):
        sp = SentenceSplitter()
        self.assertEqual(sp.feed("Okay so it is about twenty eight degrees, and later"), [])  # not eager
        sp = SentenceSplitter()
        out = sp.feed("It's about twenty eight degrees right now, and later it rains", eager=True)
        self.assertEqual(out, ["It's about twenty eight degrees right now,"])
        self.assertEqual(sp.feed(" today. ", eager=False), ["and later it rains today."])
        self.assertEqual(SentenceSplitter().feed("Hi, there", eager=True), [])  # too short to split

    def test_silent_token_stays_whole(self):
        self.assertEqual(self.feed_all(["<sil", "ent>"]), ["<silent>"])

    def test_clean_for_speech(self):
        self.assertEqual(clean_for_speech("**Hot** today [1] see https://x.y/z"), "Hot today see")


class Stores(unittest.TestCase):
    def test_lists(self):
        with tempfile.TemporaryDirectory() as td:
            l = Lists(Path(td) / "l.json")
            self.assertEqual(l.norm_name("my Grocery list"), "shopping")
            added, dupes = l.add("shopping", ["milk", "eggs", "Milk"])
            self.assertEqual((added, dupes), (["milk", "eggs"], ["Milk"]))
            removed, missing = l.remove("shopping list", ["egg", "bread"])
            self.assertEqual((removed, missing), (["eggs"], ["bread"]))
            self.assertEqual(Lists(Path(td) / "l.json").get("shopping"), ["milk"])  # persisted

    def test_memory(self):
        with tempfile.TemporaryDirectory() as td:
            m = Memory(Path(td) / "m.json")
            m.add("Priya's birthday is on 4 March")
            m.add("The wifi password is on the fridge")
            m.add("Priya's birthday is on 4 March.")  # duplicate -> updated, not added
            self.assertEqual(len(m.facts), 2)
            self.assertIn("Priya", m.as_prompt())
            self.assertEqual(m.forget("Priya's birthday"), ["Priya's birthday is on 4 March"])
            self.assertEqual(len(Memory(Path(td) / "m.json").facts), 1)


class Resampler(unittest.TestCase):
    def test_rates(self):
        for sr in (48000, 44100, 32000):
            r = StreamResampler(sr, 16000)
            t = np.arange(sr) / sr
            x = (8000 * np.sin(2 * np.pi * 440 * t)).astype(np.int16)
            blk = int(1280 * sr / 16000)
            out = np.concatenate([r.process(x[i:i + blk]) for i in range(0, len(x), blk)])
            self.assertLessEqual(abs(len(out) - 16000), 1)
            spec = np.abs(np.fft.rfft(out.astype(float)))
            self.assertAlmostEqual(np.argmax(spec) * 16000 / len(out), 440, delta=2)


class ItemText(unittest.TestCase):
    def test_describe(self):
        it = Item(1, "alarm", time.time() + 3600, "", "weekdays")
        self.assertIn("every weekday", it.describe())
        self.assertIn("timer with", Item(2, "timer", time.time() + 65, "tea").describe())


if __name__ == "__main__":
    unittest.main()


class SongLinks(unittest.TestCase):
    def test_redirector_sends_mpv_to_the_direct_link(self):
        import urllib.error
        import urllib.request

        from assistant.music import start_redirector
        asked = []
        links = {"7wtfhZwyrcc": "https://rr1.googlevideo.com/videoplayback?expire=1&id=x"}
        srv = start_redirector(links.get, asked.append)
        port = srv.server_address[1]

        class NoFollow(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoFollow)
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                opener.open(f"http://127.0.0.1:{port}/yt/7wtfhZwyrcc")
            self.assertEqual(cm.exception.code, 302)
            self.assertEqual(cm.exception.headers["Location"], links["7wtfhZwyrcc"])
            self.assertEqual(asked, ["7wtfhZwyrcc"])  # -> the player prefetches the next songs
            for bad, code in (("/yt/notfound123", 502), ("/etc/passwd", 404), ("/yt/../x", 404)):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    opener.open(f"http://127.0.0.1:{port}{bad}")
                self.assertEqual(cm.exception.code, code, bad)
        finally:
            srv.shutdown()

    def test_resolver_cache_respects_expiry(self):
        from assistant.music import StreamResolver
        r = StreamResolver()
        r._cache["a"] = ("https://x/fresh", time.time() + 3600)
        r._cache["b"] = ("https://x/stale", time.time() + 60)   # expires within 10 min: look it up again
        self.assertEqual(r.cached("a"), "https://x/fresh")
        self.assertIsNone(r.cached("b"))


class SongLinkFallback(unittest.TestCase):
    def test_preview_only_links_are_caught_and_fast_is_paused(self):
        """YouTube can serve a link's first ~1 MB and refuse the rest: check past that point, fall back to full."""
        from unittest import mock

        from assistant.music import StreamResolver
        r = StreamResolver()
        asked = []

        class FakeYDL:
            def __init__(self, fast):
                self.fast = fast

            def extract_info(self, url, download=False):
                return {"url": f"https://rr1.googlevideo.com/videoplayback?expire=9999999999&clen=3300000&w={int(self.fast)}"}
        r._get_ydl = lambda fast: FakeYDL(fast)

        def urlopen(req, timeout=8):
            asked.append(req.get_header("Range"))
            if "w=1" in req.full_url:  # the fast link: refused past 1 MB
                raise OSError("HTTP Error 403: Forbidden")
            return mock.MagicMock(__enter__=lambda s: mock.MagicMock(status=206), __exit__=lambda *a: False)
        with mock.patch("urllib.request.urlopen", urlopen):
            url = r.resolve("abcdefghijk")
            self.assertIn("w=0", url)                        # fell back to the full extraction
            self.assertEqual(asked[0], "bytes=1500000-1500001")  # checked past the 1 MB mark
            self.assertGreater(r._fast_off_until, time.time())   # fast skipped for a while
            asked.clear()
            r.resolve("bcdefghijkl")
            self.assertEqual(len(asked), 1)                  # straight to full, no wasted fast attempt
