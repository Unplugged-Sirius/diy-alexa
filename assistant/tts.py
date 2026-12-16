"""Text-to-speech.

* edge-tts (free Microsoft neural voices) is the main voice.
* Replies are spoken sentence by sentence while Claude is still writing (SpeechPipeline), so the
  first words come out ~1 s sooner than waiting for the whole answer.
* Short phrases are cached on disk, so "Sorry, I'm having trouble connecting" still works offline.
* If edge-tts breaks (it's unofficial; Microsoft changes things), a local fallback voice speaks
  instead: Windows SAPI on the laptop, espeak-ng on the Pi.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np

log = logging.getLogger("tts")
TTS_RATE = 24000

_ABBREV = {"mr", "mrs", "ms", "dr", "st", "vs", "etc", "eg", "ie", "no", "approx", "jr", "sr", "prof",
           "rs", "lt", "col", "gen", "mt", "ft", "inc", "ltd", "co", "fig", "dept", "est", "min", "max"}


def clean_for_speech(text: str) -> str:
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\[(\d+|source[^\]]*)\]", "", text, flags=re.I)  # [1] style cites
    text = re.sub(r"\*\*|__|[*_#`>|~]", "", text)                    # markdown leftovers
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)               # bullet points
    text = re.sub(r"\s+", " ", text)
    return text.strip()


class SentenceSplitter:
    """Feed it streamed text; it hands back complete sentences as soon as they're finished."""

    _END = re.compile(r"([.!?।…]+[\"')\]]*)(\s+)|\n+")

    def __init__(self):
        self.buf = ""

    def _is_false_stop(self, before: str) -> bool:
        m = re.search(r"(\S+)$", before)
        if not m:
            return False
        word = m.group(1).rstrip(".").lower().replace(".", "")
        if word in _ABBREV:
            return True
        return bool(re.fullmatch(r"[A-Za-z]", m.group(1).rstrip(".")))  # initials: "A. R. Rahman"

    _CLAUSE = re.compile(r"[,;:]\s+")

    def feed(self, delta: str, eager: bool = False) -> list[str]:
        """eager=True (nothing said yet this reply): also break at the first comma once there are ~5 words,
        so the voice starts sooner instead of waiting for a long first sentence."""
        self.buf += delta
        out, start = [], 0
        for m in self._END.finditer(self.buf):
            if m.group(1) and m.group(1).startswith(".") and self._is_false_stop(self.buf[start:m.start(1) + 1]):
                continue
            end = m.end(1) if m.group(1) else m.start()
            piece = self.buf[start:end].strip()
            if piece:
                out.append(piece)
            start = m.end()
        self.buf = self.buf[start:]
        if eager and not out:
            for m in self._CLAUSE.finditer(self.buf):
                head = self.buf[:m.start() + 1].strip()
                if len(head.split()) >= 5 and len(head) >= 25:
                    out.append(head)
                    self.buf = self.buf[m.end():]
                    break
        return out

    def flush(self) -> list[str]:
        piece, self.buf = self.buf.strip(), ""
        return [piece] if piece else []


class SystemTTS:
    """Offline fallback voice. Robotic, but it means the assistant never goes mute."""

    def __init__(self):
        self.kind = None
        if os.name == "nt":
            self.kind = "sapi"
        elif shutil.which("espeak-ng") or shutil.which("espeak"):
            self.kind = "espeak"

    def synth(self, text: str) -> tuple[np.ndarray, int] | None:
        if not self.kind:
            return None
        if self.kind == "sapi":
            with tempfile.TemporaryDirectory() as td:
                path = os.path.join(td, "out.wav")
                script = ("Add-Type -AssemblyName System.Speech; "
                          "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                          "$s.Rate = 1; $s.SetOutputToWaveFile($env:TTS_OUT); $s.Speak($env:TTS_TEXT); $s.Dispose()")
                env = dict(os.environ, TTS_TEXT=text, TTS_OUT=path)
                subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                               env=env, timeout=30, check=True, capture_output=True,
                               creationflags=0x08000000)
                data = Path(path).read_bytes()
        else:
            exe = shutil.which("espeak-ng") or shutil.which("espeak")
            data = subprocess.run([exe, "-v", "en-us", "-s", "165", "--stdout", "--stdin"], input=text.encode(),
                                  capture_output=True, timeout=30, check=True).stdout
        with wave.open(io.BytesIO(data)) as w:
            rate, width, ch = w.getframerate(), w.getsampwidth(), w.getnchannels()
            raw = w.readframes(w.getnframes())
        if width != 2:
            return None
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if ch > 1:
            audio = audio.reshape(-1, ch).mean(axis=1)
        return audio, rate


KANNADA = re.compile("[ಀ-೿]")  # Kannada script block
_KN_RUN = re.compile("[ಀ-೿][ಀ-೿\\s,.!?'\"-]*")


def has_kannada(text: str) -> bool:
    return bool(KANNADA.search(text or ""))


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- expressions
# Claude starts a sentence with one of these tags when the delivery should change, e.g.
# "[laugh] Haha, Maggi at 3 AM? Respect." Each engine gets the closest thing it can do: Sarvam and Edge get
# pace/pitch/loudness/expressiveness, Azure gets SSML prosody. The tag itself is never spoken.
EMOTIONS = {  # tone comes from pitch / loudness / expressiveness; pace barely moves so it never drags
    #             pace  pitch  loud  expressiveness
    "excited":   (1.07, 0.12, 1.15, 0.90),
    "happy":     (1.03, 0.08, 1.05, 0.80),
    "laugh":     (1.04, 0.10, 1.10, 0.90),
    "sarcastic": (0.98, -0.06, 1.00, 0.85),
    "surprised": (1.04, 0.18, 1.10, 0.85),
    "annoyed":   (1.04, -0.03, 1.15, 0.80),
    "whisper":   (0.97, -0.04, 0.60, 0.50),
    "calm":      (1.00, -0.03, 0.95, 0.50),
    "sad":       (0.96, -0.08, 0.90, 0.50),
    "sigh":      (0.97, -0.06, 0.95, 0.60),
}
_ALIASES = {"laughs": "laugh", "laughing": "laugh", "giggles": "laugh", "cheerful": "happy", "warm": "happy",
            "excitedly": "excited", "whispers": "whisper", "whispering": "whisper", "sighs": "sigh",
            "sympathetic": "calm", "gentle": "calm", "soft": "calm", "angry": "annoyed", "mock-offended": "annoyed",
            "shocked": "surprised", "dramatic": "surprised", "dry": "sarcastic", "teasing": "sarcastic",
            "smug": "sarcastic", "playful": "happy", "proud": "happy", "amused": "laugh", "curious": "surprised",
            "relieved": "calm", "tired": "sigh", "sleepy": "calm", "serious": "calm", "frustrated": "annoyed"}
_TAG = re.compile(r"\[([a-zA-Z][a-zA-Z -]{1,20})\]\s*")


def parse_expression(text: str) -> tuple[str | None, str]:
    """'[laugh] Haha, nice.' -> ('laugh', 'Haha, nice.'). Unknown [tags] are dropped, never spoken."""
    emotion = None
    for m in _TAG.finditer(text):
        name = m.group(1).strip().lower()
        name = _ALIASES.get(name, name)
        if emotion is None and name in EMOTIONS:
            emotion = name
    return emotion, re.sub(r"\s{2,}", " ", _TAG.sub("", text)).strip()


def strip_tags(text: str) -> str:
    return parse_expression(text)[1]


def _pct(x: float) -> str:
    return f"{x:+.0f}%"


def keep_warm(owner, url: str, every: float = 45.0):
    """Opening a fresh HTTPS connection costs ~1 s from India; a warm one ~0.15 s. While idle, touch the
    service every ~45 s through the same session so the next reply doesn't pay for the handshake.
    `owner` needs `.s` (requests.Session) and `.last_used`."""
    while True:
        time.sleep(every)
        if time.time() - owner.last_used > every - 5:
            try:
                owner.s.head(url, timeout=8)
                owner.last_used = time.time()
            except Exception:
                pass


# ---------------------------------------------------------------- voices
class AzureVoice:
    """Azure AI Speech (official, reliable). Indic voices (e.g. en-IN-ArjunIndicNeural) speak Indian English and
    Kannada with one voice; Kannada-script runs are tagged kn-IN so they're pronounced as Kannada."""
    name = "azure"

    def __init__(self, resource: str, key: str, voice: str, rate: str = "+0%"):
        import requests
        self.host = f"https://{resource}.cognitiveservices.azure.com"
        self.url = f"{self.host}/tts/cognitiveservices/v1"
        self.key, self.voice, self.rate = key, voice, rate
        self.s = requests.Session()
        self.last_used = 0.0
        threading.Thread(target=self._keep_warm, name="azure-tts-warm", daemon=True).start()

    def owns(self, voice: str) -> bool:
        return "Neural" in voice

    def _keep_warm(self):
        """A cold TLS connection to Azure costs ~2 s on the first sentence after a quiet spell. Keep it open
        with a free token request once a minute while idle."""
        while True:
            time.sleep(55)
            if time.time() - self.last_used > 50:
                try:
                    self.s.post(f"{self.host}/sts/v1.0/issueToken", headers={"Ocp-Apim-Subscription-Key": self.key},
                                timeout=8)
                    self.last_used = time.time()
                except Exception:
                    pass

    def ssml(self, text: str, emotion: str | None = None) -> str:
        body, last = [], 0
        for m in _KN_RUN.finditer(text):
            body.append(_xml(text[last:m.start()]))
            body.append(f'<lang xml:lang="kn-IN">{_xml(m.group(0))}</lang>')
            last = m.end()
        body.append(_xml(text[last:]))
        inner = "".join(body)
        if "Indic" not in self.voice and "Multilingual" not in self.voice and ":Dragon" not in self.voice:
            inner = _xml(text)  # <lang> is only allowed on multilingual voices
        base = float(self.rate.rstrip("%") or 0)
        pace, pitch, loud, _ = EMOTIONS.get(emotion, (1.0, 0.0, 1.0, 0.6))
        prosody = (f"rate='{_pct(base + (pace - 1) * 100)}' pitch='{_pct(pitch * 40)}' "
                   f"volume='{_pct((loud - 1) * 100)}'")
        return (f"<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='en-IN'>"
                f"<voice name='{self.voice}'><prosody {prosody}>{inner}</prosody></voice></speak>")

    def render(self, text: str, emotion: str | None = None) -> tuple[np.ndarray, int]:
        r = self.s.post(self.url, data=self.ssml(text, emotion).encode("utf-8"), timeout=(4, 12), headers={
            "Ocp-Apim-Subscription-Key": self.key, "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": "raw-24khz-16bit-mono-pcm", "User-Agent": "diy-speaker"})
        r.raise_for_status()
        self.last_used = time.time()
        return np.frombuffer(r.content, dtype=np.int16).astype(np.float32) / 32768.0, 24000


class SarvamVoice:
    """Sarvam Bulbul - Indian TTS, the most natural Kannada (and Kanglish) we found. One speaker for both
    languages: v4 personas like chetan_kn_conversation (bulbul:v4-flash) or v3 names like shubh (bulbul:v3)."""
    name = "sarvam"

    def __init__(self, key: str, speaker: str, rate: str = "+0%"):
        import requests
        self.key, self.voice, self.rate = key, speaker, rate
        self.s = requests.Session()
        self.last_used = 0.0
        threading.Thread(target=keep_warm, args=(self, "https://api.sarvam.ai/"), name="sarvam-tts-warm",
                         daemon=True).start()

    @staticmethod
    def owns(voice: str) -> bool:
        return bool(voice) and "Neural" not in voice and re.fullmatch(r"[a-z]+(_[a-z]+)*", voice) is not None

    def render(self, text: str, emotion: str | None = None) -> tuple[np.ndarray, int]:
        import base64
        base = 1.0 + float(self.rate.rstrip("%") or 0) / 100
        pace, pitch, loud, temp = EMOTIONS.get(emotion, (1.0, 0.0, 1.0, 0.6))
        model = "bulbul:v4-flash" if "_" in self.voice else "bulbul:v3"
        r = self.s.post("https://api.sarvam.ai/text-to-speech", timeout=(4, 15),
                        headers={"api-subscription-key": self.key},
                        json={"text": text, "language_code": "kn-IN" if has_kannada(text) else "en-IN",
                              "model": model, "speaker": self.voice, "pace": round(min(2.0, max(0.5, base * pace)), 2),
                              "pitch": pitch, "loudness": loud, "temperature": temp,
                              "speech_sample_rate": 24000, "output_audio_codec": "wav"})
        r.raise_for_status()
        self.last_used = time.time()
        with wave.open(io.BytesIO(base64.b64decode(r.json()["audios"][0]))) as w:
            rate, raw = w.getframerate(), w.readframes(w.getnframes())
        return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0, rate


class EdgeVoice:
    """Free Microsoft Edge read-aloud voices (unofficial; can rate-limit). English and Kannada voices."""
    name = "edge"

    def __init__(self, voice: str, kannada_voice: str, rate: str = "+0%"):
        import edge_tts  # noqa: F401  (fail early if missing)
        import miniaudio  # noqa: F401
        self.voice, self.kannada_voice, self.rate = voice, kannada_voice, rate
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, name="edge-tts", daemon=True).start()

    def owns(self, voice: str) -> bool:
        return "Neural" in voice and "Indic" not in voice

    async def _mp3(self, text: str, voice: str, rate: str, pitch: str, volume: str) -> bytes:
        import edge_tts
        buf = bytearray()
        async for chunk in edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=volume).stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        return bytes(buf)

    def render(self, text: str, emotion: str | None = None) -> tuple[np.ndarray, int]:
        import miniaudio
        voice = self.kannada_voice if has_kannada(text) else self.voice
        if "Neural" not in voice:
            voice = "en-IN-PrabhatNeural"  # a Sarvam speaker name isn't an Edge voice
        voice = voice.replace("IndicNeural", "Neural")  # Indic voices aren't on the free service
        pace, pitch, loud, _ = EMOTIONS.get(emotion, (1.0, 0.0, 1.0, 0.6))
        base = float(self.rate.rstrip("%") or 0)
        mp3 = asyncio.run_coroutine_threadsafe(
            self._mp3(text, voice, _pct(base + (pace - 1) * 100), f"{pitch * 60:+.0f}Hz", _pct((loud - 1) * 100)),
            self._loop).result(15)
        dec = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=TTS_RATE)
        return np.frombuffer(dec.samples, dtype=np.int16).astype(np.float32) / 32768.0, TTS_RATE


class TTS:
    """Tries each voice in order (e.g. Sarvam -> Azure -> free Edge -> offline system voice); caches short
    phrases on disk so stock replies play instantly, even offline."""

    def __init__(self, voices: list, cache_dir: Path | None = None, max_cache_chars: int = 60):
        self.voices = voices
        self.fallback = SystemTTS()
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_cache_chars = max_cache_chars
        self._mem: dict[str, tuple[np.ndarray, int]] = {}

    @property
    def voice(self) -> str:
        return self.voices[0].voice if self.voices else "system"

    @voice.setter
    def voice(self, v: str):
        """Pick a voice by name - Sarvam speaker or Azure/Edge voice; its engine moves to the front."""
        for i, eng in enumerate(self.voices):
            if eng.owns(v):
                eng.voice = v
                self.voices.insert(0, self.voices.pop(i))
                break
        else:
            log.warning("No voice engine can use %r - keeping %s", v, self.voice)
        self._mem.clear()

    @property
    def provider(self) -> str:
        return self.voices[0].name if self.voices else "system"

    def _key(self, text: str) -> str:
        v = self.voices[0] if self.voices else None
        return hashlib.sha1(f"{getattr(v, 'name', '')}|{self.voice}|{getattr(v, 'rate', '')}|{text}"
                            .encode()).hexdigest()[:20]

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        """Text (optionally starting with an [emotion] tag) -> (float32 mono audio, sample rate)."""
        if text in self._mem:
            return self._mem[text]
        emotion, clean = parse_expression(text)
        if not clean:
            return np.zeros(0, np.float32), TTS_RATE
        path = self.cache_dir / f"{self._key(text)}.npz" if self.cache_dir else None
        if path and path.exists():
            try:
                z = np.load(path)
                res = (z["a"].astype(np.float32) / 32768.0, int(z["r"]))
                self._mem[text] = res
                return res
            except Exception:
                pass
        for i, v in enumerate(self.voices):
            try:
                t0 = time.time()
                res = v.render(clean, emotion)
                log.debug("%s %.2fs for %d chars (%s)", v.name, time.time() - t0, len(clean), emotion or "neutral")
                break
            except Exception as e:
                log.warning("%s voice failed (%s: %s)%s", v.name, type(e).__name__, str(e)[:120],
                            " - trying the next one" if i + 1 < len(self.voices) else "")
        else:
            res = self.fallback.synth(clean)
            if res is None:
                raise RuntimeError("every voice failed")
            return res
        if path and len(text) <= self.max_cache_chars:
            try:
                np.savez(path, a=(res[0] * 32767).astype(np.int16), r=res[1])
                self._prune()
            except Exception:
                pass
        return res

    def prepare(self, text: str) -> None:
        """Pre-synthesise a stock phrase (memory + disk) so it plays instantly, even offline."""
        try:
            self._mem[text] = self.synth(text)
        except Exception as e:
            log.warning("Couldn't pre-synthesise %r: %s", text, e)

    def _prune(self, keep: int = 400):
        files = sorted(self.cache_dir.glob("*.np*"), key=lambda p: p.stat().st_mtime)
        for p in files[:-keep]:
            p.unlink(missing_ok=True)


def make_tts(cfg, voice: str | None = None, cache_dir: Path | None = None) -> TTS:
    """Voice engines, best first: Sarvam (most natural Kannada; needs SARVAM_API_KEY), Azure AI Speech (uses the
    Foundry key), free Edge voices, and finally an offline system voice. [tts] voice picks the speaker - a Sarvam
    name (e.g. chetan_kn_conversation) or an Azure one (e.g. en-IN-ArjunIndicNeural) - and its engine goes first."""
    import os
    t = cfg.tts
    voice = voice or t.voice
    rate = getattr(t, "rate", "+0%")
    az_voice = getattr(t, "azure_voice", "en-IN-ArjunIndicNeural")
    kn_voice = getattr(t, "kannada_voice", "kn-IN-GaganNeural")
    engines = []
    sv_key = os.environ.get("SARVAM_API_KEY", "")
    if sv_key:
        engines.append(SarvamVoice(sv_key, voice if SarvamVoice.owns(voice) else
                                   getattr(t, "sarvam_voice", "chetan_kn_conversation"), rate))
    az_key = os.environ.get("AZURE_SPEECH_KEY") or os.environ.get("ANTHROPIC_FOUNDRY_API_KEY", "")
    az_res = getattr(t, "azure_resource", "") or os.environ.get("AZURE_SPEECH_RESOURCE") or \
        os.environ.get("ANTHROPIC_FOUNDRY_RESOURCE", "")
    if az_key and az_res:
        engines.append(AzureVoice(az_res, az_key, voice if "Neural" in voice else az_voice, rate))
    try:
        engines.append(EdgeVoice(voice if "Neural" in voice else az_voice, kn_voice, rate))
    except Exception as e:
        log.warning("Edge voices unavailable: %s", e)
    tts = TTS(engines, cache_dir)
    if engines and not engines[0].owns(voice):
        tts.voice = voice  # e.g. an Azure voice was picked: move Azure to the front
    log.info("Voice: %s", " -> ".join(f"{v.name}:{v.voice}" for v in tts.voices) + " -> offline")
    return tts


class Utterance:
    """One spoken reply: sentences go in while the brain is still streaming; they're synthesised
    and played in order on two worker threads. cancel (barge-in / "stop") cuts it off instantly."""

    def __init__(self, tts: TTS, speaker, gain_fn: Callable[[], float], cancel: threading.Event,
                 on_sentence_start: Callable[[str], None] | None = None):
        self.tts, self.speaker, self.gain_fn, self.cancel = tts, speaker, gain_fn, cancel
        self.on_sentence_start = on_sentence_start
        self.spoken: list[str] = []
        self.first_audio_t: float | None = None
        self._in: queue.Queue = queue.Queue()
        self._out: queue.Queue = queue.Queue(maxsize=3)
        self._done = threading.Event()
        self._started = False
        self._closed = False

    def _start(self):
        if not self._started:
            self._started = True
            threading.Thread(target=self._synth_loop, name="tts-synth", daemon=True).start()
            threading.Thread(target=self._play_loop, name="tts-play", daemon=True).start()

    def add(self, sentence: str):
        text = clean_for_speech(sentence)
        if not strip_tags(text) or self._closed:
            return
        if self.speaker.muted:
            self.spoken.append(strip_tags(text))
            return
        self._start()
        self._in.put(text)

    def close(self):
        self._closed = True
        if self._started:
            self._in.put(None)
        else:
            self._done.set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def _synth_loop(self):
        while True:
            text = self._in.get()
            if text is None or self.cancel.is_set():
                break
            try:
                audio, rate = self.tts.synth(text)
            except Exception as e:
                log.error("TTS failed for %r: %s", text, e)
                continue
            while not self.cancel.is_set():
                try:
                    self._out.put((text, audio, rate), timeout=0.2)
                    break
                except queue.Full:
                    pass
        while not self._done.is_set():
            try:
                self._out.put(None, timeout=0.2)
                break
            except queue.Full:
                if self.cancel.is_set():
                    break

    def _play_loop(self):
        try:
            while True:
                try:
                    item = self._out.get(timeout=0.2)
                except queue.Empty:
                    if self.cancel.is_set():
                        break
                    continue
                if item is None or self.cancel.is_set():
                    break
                text, audio, rate = item
                if self.first_audio_t is None:
                    self.first_audio_t = time.time()
                if self.on_sentence_start:
                    self.on_sentence_start(strip_tags(text))  # captions show words, not [emotion] tags
                log.info("SAY: %s", text)
                self.speaker.play(audio, rate, gain=self.gain_fn(), stop=self.cancel)
                if not self.cancel.is_set():
                    self.spoken.append(strip_tags(text))
        finally:
            self._done.set()
