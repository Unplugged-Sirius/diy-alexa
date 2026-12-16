"""Speech-to-text with Groq's hosted Whisper (OpenAI-compatible endpoint)."""
from __future__ import annotations

import io
import json
import logging
import os
import re
import time
import wave

import numpy as np
import requests

from .audio import SAMPLE_RATE

log = logging.getLogger("stt")
URL = "https://api.groq.com/openai/v1/audio/transcriptions"

# Whisper's classic hallucinations on noise/silence
_HALLUCINATIONS = {
    "", "you", "thank you", "thanks for watching", "thank you for watching", "bye",
    "subtitles by the amaraorg community", "please subscribe", "so", "okay", "hmm",
}


def to_wav(audio: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(audio.astype(np.int16).tobytes())
    return buf.getvalue()


def is_junk(text: str) -> bool:
    # keep letters of every script (Kannada too!) - only punctuation/symbols go
    norm = re.sub(r"[^\w\s]", "", text.lower(), flags=re.UNICODE)
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm in _HALLUCINATIONS


def _keep_warm(owner, url: str, every: float = 45.0):
    """A fresh HTTPS connection costs ~1 s from India, a warm one ~0.15 s: touch the service every ~45 s so
    the next question doesn't pay for the handshake."""
    import threading

    def loop():
        while True:
            time.sleep(every)
            try:
                owner.session.head(url, timeout=8)
            except Exception:
                pass
    threading.Thread(target=loop, name="stt-warm", daemon=True).start()


class SarvamSTT:
    """Sarvam Saaras v4 - built for Indian languages: Kannada, English and Kanglish mid-sentence.
    Needs SARVAM_API_KEY (free tier at dashboard.sarvam.ai)."""

    def __init__(self, keyterms: list[str] | None = None, model: str = "saaras:v4"):
        self.key = os.environ.get("SARVAM_API_KEY", "")
        if not self.key:
            raise RuntimeError("SARVAM_API_KEY missing")
        self.model, self.keyterms = model, [k for k in (keyterms or []) if k][:50]
        self.session = requests.Session()
        _keep_warm(self, "https://api.sarvam.ai/")

    def transcribe(self, audio: np.ndarray) -> str:
        return self.transcribe_file(to_wav(audio[-30 * SAMPLE_RATE:]), "speech.wav", "audio/wav")  # 30 s max

    def transcribe_bytes(self, data: bytes, content_type: str = "audio/webm") -> str:
        ct = (content_type or "audio/webm").split(";")[0].strip().lower()
        return self.transcribe_file(data, "speech." + ct.split("/")[-1].replace("x-", ""), ct)

    def transcribe_file(self, blob: bytes, filename: str, mime: str) -> str:
        # codemix = Kannada in Kannada script, English words (song names!) in English letters
        data = {"model": self.model, "mode": "codemix", "language_code": "unknown"}
        if self.keyterms:
            data["keyterms"] = json.dumps(self.keyterms)
        r = self.session.post("https://api.sarvam.ai/speech-to-text", headers={"api-subscription-key": self.key},
                              files={"file": (filename, blob, mime)}, data=data, timeout=(5, 20))
        r.raise_for_status()
        j = r.json()
        text = (j.get("transcript") or "").strip()
        log.debug("Sarvam heard [%s %.2f]: %s", j.get("language_code"), j.get("language_probability") or 0, text)
        return "" if is_junk(text) else text


def make_stt(cfg):
    """[stt] provider: "auto" (Sarvam if SARVAM_API_KEY is set, else Groq Whisper), "sarvam" or "groq"."""
    s = cfg.stt
    provider = (getattr(s, "provider", "auto") or "auto").lower()
    if provider in ("auto", "sarvam") and os.environ.get("SARVAM_API_KEY"):
        try:
            stt = SarvamSTT(list(getattr(s, "keyterms", []) or []))
            log.info("Speech-to-text: Sarvam Saaras v4 (Kannada + English)")
            return stt
        except Exception as e:
            log.warning("Sarvam STT unavailable (%s) - using Groq Whisper", e)
    log.info("Speech-to-text: Groq %s", s.model)
    return GroqSTT(s.model, s.language, s.prompt)


class GroqSTT:
    def __init__(self, model: str, language: str = "", prompt: str = ""):
        self.key = os.environ.get("GROQ_API_KEY", "")
        if not self.key:
            raise RuntimeError("GROQ_API_KEY missing - put it in .env")
        self.model, self.language, self.prompt = model, language, prompt
        self.session = requests.Session()  # keep-alive = faster repeat calls
        _keep_warm(self, "https://api.groq.com/")

    def transcribe(self, audio: np.ndarray) -> str:
        return self.transcribe_file(to_wav(audio), "speech.wav", "audio/wav")

    def transcribe_bytes(self, data: bytes, content_type: str = "audio/webm") -> str:
        """A recording from the dashboard's browser mic (webm/ogg/mp4/wav) - Whisper takes these as-is."""
        ct = (content_type or "audio/webm").split(";")[0].strip().lower()
        ext = {"audio/webm": "webm", "video/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a",
               "audio/x-m4a": "m4a", "audio/aac": "m4a", "audio/mpeg": "mp3", "audio/wav": "wav",
               "audio/x-wav": "wav", "audio/wave": "wav"}.get(ct, "webm")
        return self.transcribe_file(data, f"speech.{ext}", ct)

    def transcribe_file(self, blob: bytes, filename: str, mime: str) -> str:
        data = {"model": self.model, "response_format": "json", "temperature": "0"}
        if self.language:
            data["language"] = self.language
        if self.prompt:
            data["prompt"] = self.prompt
        for attempt in range(2):
            try:
                r = self.session.post(
                    URL,
                    headers={"Authorization": f"Bearer {self.key}"},
                    files={"file": (filename, blob, mime)},
                    data=data,
                    timeout=(5, 20),
                )
                if r.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    log.warning("Groq STT %s - retrying once", r.status_code)
                    time.sleep(0.4)
                    continue
                r.raise_for_status()
                break
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == 1:
                    raise
                log.warning("Groq STT network error (%s) - retrying once", e)
                self.session = requests.Session()
        text = (r.json().get("text") or "").strip()
        # Whisper sometimes repeats a short phrase ("What's playing? What's playing?") - keep one copy
        m = re.fullmatch(r"(.{3,80}?[.?!]?)(?:\s+\1)+", text, flags=re.I)
        if m:
            text = m.group(1)
        if is_junk(text):
            log.info("Ignoring junk transcript: %r", text)
            return ""
        return text
