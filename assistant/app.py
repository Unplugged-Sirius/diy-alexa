"""The main loop.

    mic --> echo cancellation --> wake word (always running) --> listen --> Whisper --> fast path | Claude
                                                                                              |
    speaker <-- sentence-by-sentence TTS (starts while Claude is still writing) <-------------+

* Echo cancellation removes the speaker's own output (music, our voice) from the mic, so the wake word
  works while music plays and you can interrupt it mid-sentence (barge-in), like a real Echo.
* Every way of starting a turn - wake word, dashboard "tap to talk", browser mic, typing, GPIO button -
  goes through the same few methods, so cancelling/barge-in behave the same everywhere.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta

import numpy as np

from . import fastpath, sounds
from .api import DashboardAPI
from .events import EventBus
from .settings import Settings
from .store import Lists, Memory
from .timers import Item, Scheduler, speak_clock
from .tools import ToolBox
from .tts import SentenceSplitter, has_kannada, strip_tags

log = logging.getLogger("app")
FILLER = "One sec."
DIDNT_HEAR = "Sorry, I didn't catch that."
NO_NET = "Sorry, I'm having trouble connecting right now."
AUTH = "My cloud sign-in has expired. Please check the Azure key or sign-in on the computer running me."
OOPS = "Sorry, something went wrong."
STOCK = (FILLER, DIDNT_HEAR, NO_NET, AUTH, OOPS, "Okay.", "There's nothing to snooze.")

IDLE, LISTENING, THINKING, SPEAKING = "idle", "listening", "thinking", "speaking"


class Cancelled(Exception):
    pass


def _cfg(section, key, default):
    return getattr(section, key, default) if section is not None else default



def spoken_address(url: str) -> str:
    """'https://192.168.0.106:8765' -> '1 9 2 dot 1 6 8 dot 0 dot 1 0 6, port 8765' (digit by digit, so the
    voice doesn't say "one hundred and ninety-two"). '' if the URL isn't an IP address."""
    m = re.match(r"https?://(\d+)\.(\d+)\.(\d+)\.(\d+):(\d+)", url or "")
    if not m:
        return ""
    return " dot ".join(" ".join(part) for part in m.groups()[:4]) + f", port {m.group(5)}"

class Assistant(DashboardAPI):
    def __init__(self, cfg, text_mode: bool = False, muted: bool = False, warm_up: bool = True):
        from .audio import Speaker
        self.cfg = cfg
        self.text_mode = text_mode
        self.started = time.time()
        data = cfg.root / "data"
        self.settings = Settings(cfg, data / "settings.json")
        self.bus = EventBus()
        self.volume = int(self.settings["volume"])
        self.quiet_override_until = 0.0
        self.speaker = Speaker(cfg.audio.output_device, muted=muted)
        self.speak_lock = threading.RLock()
        self._saying: set[threading.Event] = set()
        self.turn_lock = threading.Lock()
        self.state = IDLE
        self.ringing = threading.Event()
        self._ring_stop = threading.Event()
        self.last_alarm: tuple[Item, float] | None = None
        self.ringing_label = ""
        self.ambient_rms = 200.0
        self.turns: deque = deque(maxlen=50)
        self.turn_id = 0
        self.turn_thread: threading.Thread | None = None
        self.cancel = threading.Event()
        self.listen_q: queue.Queue | None = None
        self.current_sentence = ""
        self.interrupted = False
        self._stop = threading.Event()
        self._stt = None
        self.last_tools: list = []  # tools used by the last request (conversation-mode decisions)
        self.web = None
        self.button = None
        fastpath.set_wake_name(cfg.assistant.name)

        self.memory = Memory(data / "memory.json")
        self.lists = Lists(data / "lists.json")
        self.home = self._make_home()
        self.scheduler = Scheduler(data / "timers.json", self.on_timer)
        self.toolbox = ToolBox(self)

        from .tts import make_tts
        self.tts = make_tts(cfg, self.settings["voice"], cache_dir=data / "tts_cache")

        self.music, self._music_tried = None, 0.0
        self.start_music()

        from .brain import Brain
        self.brain = Brain(cfg, self.toolbox, memory=self.memory)
        self.brain.effort = self.settings["effort"]

        self.mic = None
        self._mic_live = None  # see mic_live: False = voice mode but no mic delivering audio (a Pi with none yet)
        if not text_mode:
            from .audio import make_mic
            from .vad import Endpointer
            from .wakeword import WakeWord
            self.get_stt()
            self.wake = WakeWord(cfg.wakeword.model)
            ls = cfg.listen
            self.endpointer = Endpointer(ls.vad_aggressiveness, ls.no_speech_timeout_s, ls.end_silence_s,
                                         float(_cfg(ls, "max_utterance_s", 45)),
                                         min_rms=float(_cfg(ls, "min_speech_rms", 80)),
                                         end_silence_long_s=float(_cfg(ls, "end_silence_long_s", 1.4)))
            aec = getattr(cfg, "aec", None)
            self.mic = make_mic(cfg.audio.input_device, _cfg(aec, "mode", "auto"), cfg.audio.output_device)

        threading.Thread(target=self._snapshot_pusher, name="snapshots", daemon=True).start()
        if warm_up:  # slow-ish start-up work in the background: stock phrases, Claude, weather, yt-dlp
            threading.Thread(target=self._warm_up, name="warm-up", daemon=True).start()

    def start_music(self):
        """Start the music player (mpv). If that fails - e.g. a slow Pi still booting - it's tried again the next
        time music is wanted (tools.ToolBox._music), at most once every 20 s, instead of staying off."""
        if self.music is not None or time.time() - self._music_tried < 20:
            return self.music
        self._music_tried = time.time()
        try:
            from .music import MusicPlayer
            cfg = self.cfg
            self.music = MusicPlayer(cfg.music.mpv_path, cfg.music.ytdl_path, int(cfg.music.radio_tracks),
                                     cfg.root / "logs", on_error=self.say_async,
                                     start_volume_pct=self.volume * 10)
        except Exception as e:
            log.error("Music player didn't start (%s) - will retry when music is asked for", e)
        return self.music

    def _make_home(self):
        ha = getattr(self.cfg, "home_assistant", None)
        url, token = _cfg(ha, "url", ""), os.environ.get("HOME_ASSISTANT_TOKEN", "")
        if not (url and token):
            return None
        from .homeassistant import HomeAssistant
        return HomeAssistant(url, token)

    def get_stt(self):
        if self._stt is None:
            try:
                from .stt import make_stt
                self._stt = make_stt(self.cfg)
            except Exception as e:
                log.error("Speech-to-text unavailable: %s", e)
        return self._stt

    def _warm_up(self):
        for phrase in STOCK:
            self.tts.prepare(phrase)
        self.brain.warm_up()
        try:  # the most common question - have the home forecast ready
            from . import weather
            a = self.cfg.assistant
            weather.get_weather(a.latitude, a.longitude, a.city)
        except Exception:
            pass
        if self.music:
            self.music.warm_up()

    # ---------------- state / settings ----------------
    def set_state(self, state: str, turn: int | None = None):
        if turn is not None and turn != self.turn_id:
            return  # an older, cancelled turn winding down - don't touch the current one
        if state != self.state:
            log.debug("state %s -> %s", self.state, state)
            self.state = state

    def apply_settings(self, changed: dict):
        if "volume" in changed:
            self.set_volume(changed["volume"], by_user=True, save=False)
        if "voice" in changed:
            self.tts.voice = changed["voice"]
            self.tts._mem.clear()
            threading.Thread(target=lambda: [self.tts.prepare(p) for p in STOCK], daemon=True).start()
        if "effort" in changed:
            self.brain.effort = changed["effort"]
        if changed:
            log.info("Settings changed: %s", changed)

    # ---------------- output ----------------
    def _quiet_window(self):
        span = self.settings["quiet_hours"]
        if not span or "-" not in span:
            return None
        try:
            a, b = [datetime.strptime(x.strip(), "%H:%M").time() for x in span.split("-")]
        except ValueError:
            return None
        return a, b

    def _quiet_now(self) -> bool:
        w = self._quiet_window()
        if not w or time.time() < self.quiet_override_until:
            return False
        a, b = w
        now = datetime.now().time()
        return (a <= now < b) if a < b else (now >= a or now < b)

    @property
    def gain(self) -> float:
        vol = self.volume
        if self._quiet_now():
            vol = min(vol, int(self.settings["quiet_volume"]))
        return max(0.12, vol / 10)

    def chime(self, audio: np.ndarray, block: bool = False):
        return self.speaker.play(audio, sounds.SR, gain=self.gain, block=block)

    def utterance(self, cancel: threading.Event, turn: int | None = None):
        from .tts import Utterance

        def started(text):
            self.current_sentence = text
            self.set_state(SPEAKING, turn)
            self.bus.publish("sentence", {"turn": turn, "text": text})

        return Utterance(self.tts, self.speaker, lambda: self.gain, cancel, on_sentence_start=started)

    def say(self, text: str, cancel: threading.Event | None = None):
        """Speak a complete text now (alarms, reminders, errors, fast-path answers)."""
        if not text:
            return
        ev = cancel or threading.Event()
        self._saying.add(ev)  # so hush / stop can cut announcements off too
        try:
            with self.speak_lock:
                if ev.is_set():
                    return
                u = self.utterance(ev)
                sp = SentenceSplitter()
                for s in sp.feed(text) + sp.flush():
                    u.add(s)
                u.close()
                u.wait()
        finally:
            self._saying.discard(ev)

    def hush(self):
        """Stop talking right now - the current answer and any announcement - but leave music and alarms alone."""
        self.cancel.set()
        for ev in list(self._saying):
            ev.set()

    def say_async(self, text: str):
        threading.Thread(target=self.say, args=(text,), daemon=True).start()

    def set_volume(self, level: int, by_user: bool = True, save: bool = True):
        self.volume = max(0, min(10, int(level)))
        if self.music:
            self.music.set_volume_pct(self.volume * 10)
        if by_user and self._quiet_now():
            # asked for a volume at night: honour it until quiet hours end (Alexa does the same)
            w = self._quiet_window()
            end = datetime.combine(datetime.now().date(), w[1])
            if end <= datetime.now():
                end += timedelta(days=1)
            self.quiet_override_until = end.timestamp()
        if save:
            self.settings.update({"volume": self.volume})
        log.info("Volume -> %d", self.volume)

    # ---------------- timers ----------------
    def on_timer(self, it: Item):
        log.info("FIRED %s", it)
        if it.kind == "sleep":
            if self.music:
                threading.Thread(target=self.music.fade_and_pause, daemon=True).start()
            return
        if it.kind == "reminder":
            def remind():
                self.chime(sounds.reminder_chime(), block=True)
                self.say(f"Here's your reminder: {it.label}.")
            threading.Thread(target=remind, daemon=True).start()
            self.toast(f"Reminder: {it.label}")
            return
        if it.kind == "alarm":
            self.last_alarm = (it, time.time())
        threading.Thread(target=self._ring, args=(it,), daemon=True).start()

    def _ring(self, it: Item):
        if it.kind == "alarm" and it.music and self.music:
            # wake up to music instead of beeping (falls back to beeping if it can't be found)
            greet = f"Good morning! It's {speak_clock(datetime.now())}." if datetime.now().hour < 12 else \
                f"It's {speak_clock(datetime.now())}."
            self.say(greet + (f" {it.label}." if it.label else ""))
            res = self.music.play(it.music, "song")
            if res.get("ok"):
                return
            log.warning("Alarm music failed (%s) - beeping instead", res.get("error"))
        self._ring_stop.clear()
        if it.kind == "timer":
            self.ringing_label = f"{it.label} timer" if it.label else "Timer"
        else:
            self.ringing_label = it.label or "Alarm"
        self.ringing.set()
        if self.music:
            self.music.duck(0.15)
        what = f"Your {it.label} timer is done." if (it.kind == "timer" and it.label) else (
            "Your timer is done." if it.kind == "timer" else (f"Alarm. {it.label}." if it.label else ""))
        limit = 120 if it.kind == "timer" else 600
        t0, n = time.time(), 0
        while not self._ring_stop.is_set() and time.time() - t0 < limit:
            self.speaker.play(sounds.alarm_pattern(), sounds.SR, gain=max(0.5, self.gain), stop=self._ring_stop)
            self._ring_stop.wait(0.1)  # never busy-spin, even if audio output is broken
            n += 1
            if what and n % 4 == 1 and not self._ring_stop.is_set():
                self.say(what, cancel=self._ring_stop)
        self.ringing.clear()
        if self.music:
            self.music.unduck()

    def stop_ringing(self) -> bool:
        if self.ringing.is_set():
            self._ring_stop.set()
            return True
        return False

    def snooze(self) -> str:
        was = self.stop_ringing()
        if self.last_alarm and (was or time.time() - self.last_alarm[1] < 600):
            minutes = float(_cfg(self.cfg.assistant, "snooze_minutes", 9))
            self.scheduler.snooze(self.last_alarm[0], minutes)
            self.last_alarm = None
            return f"Okay, snoozing for {int(minutes)} minutes."
        return "There's nothing to snooze."

    def stop_everything(self):
        """The big STOP: silence speech, alarms and music."""
        self.hush()
        self.stop_ringing()
        if self.music and self.music.is_active():
            self.music.pause()

    # ---------------- handling a request ----------------
    def context_line(self) -> str:
        parts = [datetime.now().strftime("Local time %A %d %B %Y, %I:%M %p"), f"volume {self.volume}/10"]
        cur = self.music.current() if self.music else None
        if cur:
            what = cur.get("title", "")
            if cur.get("radio"):
                what = f"radio station {what}" + (f" (song: {cur['song']})" if cur.get("song") else "")
            elif cur.get("artist"):
                what += f" by {cur['artist']}"
            parts.append(f"{'paused' if cur.get('paused') else 'playing'}: {what}")
        if self.ringing.is_set():
            parts.append("an alarm is ringing")
        return "; ".join(parts)

    def handle_text(self, text: str, cancel: threading.Event | None = None, turn: int | None = None,
                    source: str = "voice") -> str:
        """Handle one request; returns what was said. Used by voice, --text mode and the dashboard."""
        cancel = cancel or threading.Event()
        t0 = time.time()
        record = {"turn": turn, "time": datetime.now().strftime("%H:%M:%S"), "ts": t0, "source": source,
                  "heard": text, "reply": "", "first_audio": None, "model": "", "tools": []}
        self.bus.publish("heard", {"turn": turn, "text": text, "source": source})
        routines = getattr(self.cfg, "routines", None)
        routine = fastpath.match_routine(text, vars(routines) if routines else {})
        fp = None if routine else fastpath.match(text)
        if fp:
            reply = self.handle_fast(*fp)
            self.last_tools = []
            record.update(reply=reply, model="instant", first_audio=time.time() - t0)
            self.record_turn(record)
            return reply

        prompt = f'(Routine "{text}") {routine}' if routine else text
        self.set_state(THINKING, turn)
        with self.speak_lock:
            u = self.utterance(cancel, turn)
            got_sentence = threading.Event()

            def on_sentence(s):
                got_sentence.set()
                u.add(s)

            def filler():
                if not got_sentence.is_set() and not cancel.is_set():
                    u.add(FILLER)

            timer = threading.Timer(float(self.cfg.assistant.filler_after_s), filler)
            timer.daemon = True
            timer.start()
            reply = ""
            try:
                reply = self.brain.ask(prompt, on_sentence=on_sentence, cancel=cancel, context=self.context_line(),
                                       shortcut=not routine)
            except Exception as e:
                reply = self._error_reply(e)
                self.toast(reply, "error")
                u.add(reply)
            finally:
                timer.cancel()
                u.close()
            u.wait()
        st = self.brain.last_stats
        self.last_tools = list(st.tools)
        record.update(reply=strip_tags(reply), model=st.model, tools=st.tools,
                      first_audio=(u.first_audio_t - t0) if u.first_audio_t else None)
        self.record_turn(record)
        return reply

    def _error_reply(self, e: Exception) -> str:
        import anthropic

        from .llm import AuthExpired
        if isinstance(e, (AuthExpired, anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            log.error("Claude auth problem: %s", e)
            return AUTH
        if isinstance(e, (anthropic.APIConnectionError, anthropic.APITimeoutError)):
            log.error("Claude unreachable: %s", e)
            return NO_NET
        log.exception("Brain failed")
        return OOPS

    def handle_fast(self, action: str, arg=None) -> str:
        log.info("FAST %s %s", action, arg)
        m = self.music

        def speak(s: str) -> str:
            self.say(s)
            return s

        if action == "stop":
            if self.stop_ringing():
                return ""
            if self.interrupted:  # "stop" while it was talking: just the talking stops
                return ""
            if m and m.is_active():
                m.pause()
            return ""
        if action == "snooze":
            return speak(self.snooze())
        if action == "time":
            return speak(f"It's {speak_clock(datetime.now())}.")
        if action == "date":
            return speak(datetime.now().strftime("Today is %A, %B ") + str(datetime.now().day) + ".")
        if action in ("pause", "resume", "next", "previous"):
            if not m:
                return speak("Music isn't set up yet.")
            res = {"pause": m.pause, "resume": m.resume, "next": m.next, "previous": m.previous}[action]()
            if not res.get("ok"):
                return speak(res["error"] + ".")
            return ""
        if action == "what_playing":
            if not m:
                return ""
            return speak(m.now_playing()["speak"])
        if action == "vol_up":
            self.set_volume(self.volume + 1)
        elif action == "vol_down":
            self.set_volume(self.volume - 1)
        elif action == "vol_set":
            self.set_volume(arg)
        if not (m and m.is_playing()):  # Alexa beeps at the new volume when nothing is playing
            self.chime(sounds.done_chime(), block=True)
        return ""

    # ---------------- starting turns ----------------
    def _new_turn(self) -> tuple[int, threading.Event, bool]:
        """Cancel whatever is going on (barge-in) and hand out a fresh turn id + cancel flag."""
        with self.turn_lock:
            self.interrupted = self.state in (THINKING, SPEAKING)
            self.cancel.set()
            was_ringing = self.stop_ringing()
            self.turn_id += 1
            self.cancel = threading.Event()
            return self.turn_id, self.cancel, was_ringing

    def start_listening(self, score: float | None = None, source: str = "voice", preroll=None, chime: bool = True):
        """Wake word heard, tap-to-talk / button, or you started talking over it: listen (no wake word needed).
        preroll = the last few mic frames, so words spoken before we noticed aren't lost."""
        if self.mic is None:
            return
        log.info("Listening (%s%s, state %s)", source, f", wake score {score:.2f}" if score else "", self.state)
        turn, cancel, was_ringing = self._new_turn()
        q: queue.Queue = queue.Queue()
        for f in preroll or []:
            q.put(f)
        self.listen_q = q  # from this instant every mic frame goes to this turn - nothing is dropped
        if self.music:
            self.music.duck(float(self.cfg.music.duck_ratio))
        if chime:
            self.chime(sounds.wake_chime(), block=False)
        self.state = LISTENING
        self.turn_thread = threading.Thread(target=self._voice_turn, name=f"turn-{turn}",
                                            args=(turn, cancel, was_ringing, q, 0.0 if preroll else 0.4),
                                            daemon=True)
        self.turn_thread.start()

    def on_wake(self, score: float):
        self.start_listening(score, "voice")

    def run_turn(self, text: str, source: str = "dashboard"):
        """A typed request (dashboard / browser mic / routine button) - runs like a spoken one."""
        def go():
            turn, cancel, _ = self._new_turn()
            listen_again = False
            try:
                reply = self.handle_text(text, cancel, turn, source=source)
                if source == "browser" and turn == self.turn_id and not cancel.is_set():
                    # conversation mode for the phone/tablet mic too: same "are we done?" rules as the Pi's mic
                    why = self._conversation_over(text, reply) if self.settings["follow_up"] else "follow-up off"
                    listen_again = not why
                    if listen_again:
                        self.chime(sounds.followup_chime(), block=True)
                    else:
                        log.info("Conversation over (%s)", why)
            except Exception:
                log.exception("Turn failed")
            finally:
                self.set_state(IDLE, turn)
                if self.music:
                    self.music.unduck()
                if source == "browser":  # the device that asked starts listening again (or knows it's done)
                    self.bus.publish("follow_up", {"turn": turn, "listen": listen_again})
        threading.Thread(target=go, name="turn-typed", daemon=True).start()

    # ---------------- voice ----------------
    def _capture(self, cancel: threading.Event, q: queue.Queue, no_speech_timeout: float | None = None,
                 ignore_first_s: float = 0.4, prior_speech_s: float = 0.0):
        def read():
            if cancel.is_set():
                raise Cancelled
            return q.get(timeout=3)

        try:
            return self.endpointer.capture(read, self.ambient_rms, ignore_first_s=ignore_first_s,
                                           no_speech_timeout=no_speech_timeout, prior_speech_s=prior_speech_s)
        except (Cancelled, queue.Empty):
            return None

    def _resumed_talking(self, q: queue.Queue) -> bool:
        """Did speech start again while Whisper was busy? (peek at the frames queued meanwhile)"""
        frames = list(q.queue)
        return sum(self.endpointer.is_speech(f, self.ambient_rms) for f in frames) >= 2

    def _listen_and_transcribe(self, cancel: threading.Event, no_speech_timeout: float | None = None,
                               q: queue.Queue | None = None, ignore_first_s: float = 0.4):
        """Record one request and transcribe it, with semantic end-of-speech detection: when you pause, what
        you said so far is transcribed; if it sounds unfinished ("so what I want to know is,") it keeps
        listening and stitches the rest on - so thinking pauses don't cut you off, but short commands
        still end after 0.8 s. Returns (text, audio) or (None, None)."""
        if q is None:
            q = queue.Queue()
            self.listen_q = q  # the mic loop feeds us until we're done (also while Whisper runs)
        try:
            audio = self._capture(cancel, q, no_speech_timeout, ignore_first_s=ignore_first_s)
            if audio is None or cancel.is_set():
                return None, None
            text = self.get_stt().transcribe(audio)
            for _ in range(4):
                only_name = bool(text) and not fastpath.normalize(text)  # "Alexa." - the request is still coming
                unfinished = fastpath.sounds_unfinished(text) or only_name
                if not (unfinished or self._resumed_talking(q)) or len(audio) / 16000 > 40:
                    break
                wait = 4.0 if only_name else float(_cfg(self.cfg.listen, "continue_wait_s", 1.8))
                more = self._capture(cancel, q, no_speech_timeout=wait, ignore_first_s=0.0,
                                     prior_speech_s=0.0 if only_name else len(audio) / 16000)
                if more is None or cancel.is_set():
                    break
                log.info("%s (%r) - kept listening", "Sounded unfinished" if unfinished else "Still talking", text)
                audio = np.concatenate([audio, more])
                text = self.get_stt().transcribe(audio)
            return text, audio
        finally:
            if self.listen_q is q:
                self.listen_q = None

    _END = re.compile(r"^(ok(ay)? |alright )?(thanks?( you)?( so much| a lot)?|thank you|bye( bye)?|good ?night|"
                      r"that'?s (all|it)|nothing|no thanks?|never mind|nevermind|cool thanks|ಸಾಕು|ಥ್ಯಾಂಕ್ಸ್|"
                      r"ಧನ್ಯವಾದ(ಗಳು)?|ಬೈ|ಗುಡ್ ?ನೈಟ್|ಏನೂ ಇಲ್ಲ|ಬೇಡ|ಸರಿ ಬಿಡು)$")

    def _conversation_over(self, text: str, reply: str) -> str:
        """Should we stop listening after this reply? Returns the reason, or '' to keep the conversation going."""
        if not strip_tags(reply).strip():
            return "action done / nothing to say"  # stop, pause, volume..., or chatter not meant for us
        if self._END.match(fastpath.normalize(text)):
            return "you wrapped up"
        if set(self.last_tools) & {"play_music", "play_radio"} and not reply.rstrip().endswith("?"):
            return "music started"
        return ""

    def _voice_turn(self, turn: int, cancel: threading.Event, was_ringing: bool, q: queue.Queue | None = None,
                    ignore_first_s: float = 0.4):
        a = self.cfg.assistant
        window = float(_cfg(a, "follow_up_window_s", 7.0))
        try:
            for depth in range(int(_cfg(a, "max_follow_ups", 25)) + 1):
                self.set_state(LISTENING, turn)
                t0 = time.time()
                no_speech = 3.0 if was_ringing else (window if depth else None)
                try:
                    text, audio = self._listen_and_transcribe(cancel, no_speech_timeout=no_speech,
                                                              q=q if depth == 0 else None,
                                                              ignore_first_s=ignore_first_s if depth == 0 else 0.25)
                except Exception as e:
                    log.error("STT failed: %s", e)
                    self.say(NO_NET, cancel)
                    return
                if cancel.is_set():
                    return
                if audio is None:  # nobody spoke
                    if not was_ringing and depth == 0:
                        self.chime(sounds.done_chime(), block=True)
                    elif depth:
                        log.info("Conversation over (quiet for %.0f s)", window)
                    return
                self.set_state(THINKING, turn)
                log.info("HEARD (%.1fs of audio): %r", len(audio) / 16000, text)
                if not text:
                    if depth == 0:
                        self.say(DIDNT_HEAR, cancel)
                    return
                if was_ringing:  # the alarm already stopped; only "snooze" needs doing
                    if fastpath.match(text) == ("snooze", None):
                        self.handle_fast("snooze")
                    return
                reply = self.handle_text(text, cancel, turn)
                log.info("Turn done in %.2fs", time.time() - t0)
                if cancel.is_set() or not self.settings["follow_up"]:
                    return
                why = self._conversation_over(text, reply)
                if why:
                    log.info("Conversation over (%s)", why)
                    return
                # Conversation mode: keep listening for the next thing you say - no wake word needed.
                self.chime(sounds.followup_chime(), block=False)
        except Exception:
            log.exception("Turn failed")
            self.chime(sounds.error_chime(), block=True)
        finally:
            if turn == self.turn_id:
                self.set_state(IDLE)
                if self.music:
                    self.music.unduck()

    def _mic_recover(self, failures: int) -> int:
        """No audio for a few seconds: the mic was unplugged, or there never was one (a fresh Pi). Keep
        trying - backing off to every 30 s, quietly after the first couple - so plugging a USB mic in just works.
        Everything else (dashboard, phone mic, music, timers) keeps running meanwhile."""
        if time.time() - self.mic.last_frame_t < 3:
            return failures
        self.mic_live = False
        loud = failures < 2
        if loud:
            log.warning("No audio from the mic - reopening it")
        # re-reading the device list restarts the audio library, which would cut off anything playing
        idle = self.state == IDLE and not self.ringing.is_set() and not self._speaking_now()
        try:
            self.mic.restart(rescan=failures >= 1 and idle)
        except Exception as e:
            (log.warning if loud else log.debug)("Mic not available: %s", e)
        if failures:
            end, q = time.time() + min(30.0, 2.0 ** failures), getattr(self.mic, "q", None)
            while time.time() < end and not self._stop.is_set() and (q is None or q.empty()):
                self._stop.wait(0.5)
        return failures + 1

    @property
    def mic_live(self) -> bool:
        return bool(self._mic_live)

    @mic_live.setter
    def mic_live(self, live: bool):
        """Mic appeared / went away. On the Pi this also moves the speaker output: PipeWire's echo-cancel
        filter drops all sound while no mic feeds it, so without a mic we play straight to the speaker."""
        changed = bool(live) != self._mic_live
        self._mic_live = bool(live)
        if changed and getattr(self.mic, "system_aec", False):
            from .audio import route_output
            route_output(through_echo_cancel=bool(live))

    def _speaking_now(self) -> bool:
        """Is something being said right now? (speak_lock is an RLock: no .locked() before Python 3.14)"""
        if self.speak_lock.acquire(blocking=False):
            self.speak_lock.release()
            return False
        return True

    def _start_mic(self):
        try:
            self.mic.start()
            self.mic_live = True
        except Exception as e:
            log.warning("No microphone (%s) - running without voice for now: the dashboard, 'talk from this "
                        "phone', music and timers all work. Plug in a USB mic and it's picked up automatically.", e)
            self.mic_live = False         # (on the Pi: play straight to the speaker meanwhile)
            self.mic.last_frame_t = 0.0  # the watchdog in run() keeps looking for one

    def _startup_notice(self):
        """A Pi has no screen, so say the important things out loud at start-up: no mic (and where the
        dashboard is), a greeting after the first-boot install (scripts/pi/install.sh leaves data/first_boot),
        and the new dashboard address after moving to another Wi-Fi."""
        from .audio import FileMic
        flag = self.cfg.root / "data" / "first_boot"
        first = flag.exists()
        flag.unlink(missing_ok=True)
        url = getattr(self.web, "url", "") if self.web else ""
        where, moved = spoken_address(url), self._address_changed(url)
        if isinstance(self.mic, FileMic):
            return
        if not self.mic_live:
            self.say_async("I'm up, but I can't hear you, there's no microphone plugged in."
                           + (f" Open my dashboard on your phone: {where}." if where else ""))
        elif first:
            self.say_async(f"I'm all set up! Say {self.cfg.assistant.name} to wake me up."
                           + (f" My dashboard is at {where}." if where else ""))
        elif moved and where:
            self.say_async(f"New network! My dashboard is now at {where}.")

    def _address_changed(self, url: str) -> bool:
        """Remembers the dashboard address between runs (data/last_url); True if it's different now."""
        if not url or "://localhost" in url or "://127." in url:
            return False
        f = self.cfg.root / "data" / "last_url"
        try:
            before = f.read_text(encoding="utf-8").strip() if f.exists() else ""
            f.write_text(url, encoding="utf-8")
            return bool(before) and before != url
        except OSError:
            return False

    def start_services(self):
        self.scheduler.start()
        web = getattr(self.cfg, "web", None)
        if _cfg(web, "enabled", False):
            from .web import Dashboard
            try:
                cert, key = self._https_files(web)
                self.web = Dashboard(self, _cfg(web, "host", "127.0.0.1"), _cfg(web, "port", 8765), _cfg(web, "pin", ""),
                                     certfile=cert, keyfile=key)
                self.web.start()
            except Exception as e:  # the dashboard is optional - never let it take the speaker down
                log.error("Dashboard couldn't start: %s", e)
                self.web = None
        pin = int(_cfg(getattr(self.cfg, "button", None), "gpio", 0) or 0)
        if pin and self.mic is not None:
            from .button import start_button
            self.button = start_button(pin, self._button_pressed)
        threading.Thread(target=self._keep_claude_warm, name="claude-warm", daemon=True).start()

    def _keep_claude_warm(self):
        """While idle, a free token-count call every ~50 s keeps the connection to Claude open: the next
        question then skips a ~1 s handshake. (The voice and speech-to-text keep their own connections warm.)"""
        while not self._stop.wait(50):
            if self.state == IDLE:
                self.brain.keep_warm()

    def _https_files(self, web) -> tuple[str, str]:
        """[web] https = true: serve the dashboard over HTTPS so "talk from this phone" works on the LAN
        (browsers only allow the mic on https or localhost). Uses certfile/keyfile if given, otherwise makes a
        self-signed certificate once (your browser will ask you to accept it the first time)."""
        cert, key = str(_cfg(web, "certfile", "") or ""), str(_cfg(web, "keyfile", "") or "")
        if cert or not _cfg(web, "https", False):
            return cert, key
        from .certs import ensure_self_signed
        return ensure_self_signed(self.cfg.root / "data" / "tls")

    def _button_pressed(self):
        if self.ringing.is_set() or self.state == SPEAKING:
            self.stop_everything()
        else:
            self.start_listening(source="button")

    def _wake_threshold(self) -> float:
        """Lower bar while music plays (the song masks part of your voice), including the few seconds after
        we ducked it because you started talking."""
        thr = float(self.settings["wake_threshold"])
        if self.state == IDLE and self._music_playing_cached():
            thr = min(thr, float(self.settings["music_wake_threshold"]))
        return thr

    def _music_playing_cached(self) -> bool:
        now = time.time()
        if now - getattr(self, "_mp_t", 0) > 1.0:  # mpv IPC once a second, not 12x
            self._mp_t, self._mp = now, bool(self.music and self.music.is_playing())
        return self._mp

    def run(self):
        self.start_services()
        self._start_mic()
        extra =float(_cfg(getattr(self.cfg, "barge_in", None), "extra_threshold", 0.05))
        cooldown = float(self.cfg.wakeword.cooldown_s)
        names = {self.cfg.assistant.name.lower(), *getattr(self.wake, "names", [])}
        bi = getattr(self.cfg, "barge_in", None)
        from .audio import FileMic
        aec_on = (bool(getattr(self.mic, "aec", None)) or getattr(self.mic, "system_aec", False)
                  or isinstance(self.mic, FileMic))  # a WAV has no echo
        voice_interrupt = bool(_cfg(bi, "voice_interrupt", True)) and aec_on  # needs AEC or it hears itself
        duck_on_voice = bool(_cfg(bi, "duck_on_voice", True))
        last_wake, failures = 0.0, 0
        preroll: deque = deque(maxlen=16)           # last ~1.3 s of audio
        resid, voice_run, near_peak = 40.0, 0, 0.0  # echo-residual floor, consecutive loud-voice frames, near miss
        speaking_since, voice_duck_until = 0.0, 0.0
        self.chime(sounds.reminder_chime(), block=True)
        log.info("Ready. Say %s!  (echo cancellation %s%s)", " / ".join(sorted(names)), "on" if aec_on else "off",
                 ", talk over it to interrupt" if voice_interrupt else "")
        self._startup_notice()
        while not self._stop.is_set():
            try:
                frame = self.mic.read(timeout=2)
            except queue.Empty:
                try:
                    failures = self._mic_recover(failures)
                except Exception:  # never let mic trouble take the music, timers and dashboard down with it
                    log.exception("Mic watchdog failed")
                    self._stop.wait(5)
                continue
            if not self.mic_live:
                log.info("Mic is live: %s", self.mic.name)
                self.mic_live, failures = True, 0
            level = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
            lq = self.listen_q
            if lq is not None:
                lq.put(frame)
                voice_run = 0
                if self.bus.subscribers:
                    self.bus.publish("level", {"rms": round(level, 1), "wake": 0.0, "threshold": 0.0})
                continue
            preroll.append(frame)
            now = time.time()
            if self.state == IDLE and not self.ringing.is_set():
                self.ambient_rms = 0.995 * self.ambient_rms + 0.005 * level  # slow-moving noise floor

            # --- someone talking over the music or over us? (the echo is already subtracted) ---
            speaking = self.state == SPEAKING
            speaking_since = (speaking_since or now) if speaking else 0.0
            music_on = self.state == IDLE and self._music_playing_cached()
            if speaking or music_on:
                voiced = self.endpointer.voiced(frame)
                if not voiced:
                    resid = 0.9 * resid + 0.1 * level  # what's left of the echo when nobody talks
                loud = voiced and level > max(3.0 * resid, self.endpointer.min_rms)
                voice_run = voice_run + 1 if loud else 0
            else:
                voice_run = 0
            if speaking and voice_interrupt and self.settings["barge_in"] and voice_run >= 4 \
                    and now - speaking_since > 0.6:
                log.info("You talked over it - stopping and listening (level %.0f vs echo %.0f)", level, resid)
                voice_run = 0
                self.start_listening(source="talk-over", preroll=list(preroll)[-6:], chime=False)
                self.wake.reset()
                continue
            if music_on and duck_on_voice and voice_run >= 3 and self.music and not self.music.ducked:
                self.music.duck(0.35)  # let the rest of the wake word through
                voice_duck_until = now + 3.0
            if voice_duck_until and now > voice_duck_until:
                voice_duck_until = 0.0
                if self.state == IDLE and self.listen_q is None and self.music:
                    self.music.unduck()

            try:
                score = self.wake.score(frame)
            except Exception as e:  # e.g. MemoryError when the machine is starved - never take the speaker down
                log.error("Wake word model hiccup (%s: %s) - resetting it", type(e).__name__, e)
                self.wake.reset()
                self._stop.wait(0.5)
                continue
            busy = self.state in (THINKING, SPEAKING)
            thr = self._wake_threshold() + (extra if busy else 0)
            if self.bus.subscribers:
                self.bus.publish("level", {"rms": round(level, 1), "wake": round(score, 3), "threshold": thr})
            if score < thr:
                near_peak = max(near_peak, score)
                if near_peak >= 0.15 and score < 0.08:  # a peak that didn't make it - log it for tuning
                    log.info("Wake near-miss: peak %.2f < threshold %.2f%s", near_peak, thr,
                             " (music playing)" if music_on else "")
                    near_peak = 0.0
                continue
            near_peak = 0.0
            if now - last_wake < cooldown:
                continue
            if busy and not self.settings["barge_in"]:
                continue
            if self.state == SPEAKING and any(n and n in self.current_sentence.lower() for n in names):
                continue  # our own voice saying the wake word - not you
            last_wake = time.time()
            self.on_wake(score)
            self.wake.reset()

    def run_text(self):
        """Type instead of talk - for testing the brain/music/timers without a mic."""
        self.start_services()
        print(f"Text mode. Type what you'd say to {self.cfg.assistant.name} (Ctrl+C to quit).")
        while True:
            try:
                text = input("you> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text:
                turn, cancel, _ = self._new_turn()
                reply = self.handle_text(text, cancel, turn=turn, source="text")
                self.set_state(IDLE, turn)
                print(f"{self.cfg.assistant.name.lower()}> {reply or '(done)'}")

    def close(self):
        self._stop.set()
        self.cancel.set()
        self.scheduler.stop()
        if self.web:
            self.web.stop()
        if self.music:
            self.music.close()
        if self.mic is not None:
            self.mic.stop()
            if getattr(self.mic, "aec", None):
                self.mic.aec.stop()
