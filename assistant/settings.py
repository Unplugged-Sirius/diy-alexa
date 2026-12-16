"""Live settings: start from config.toml, changes from the dashboard (or by voice, like the volume) are
validated, applied immediately and remembered in data/settings.json across restarts."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path

log = logging.getLogger("settings")

VOICES = [  # Sarvam (most natural Kannada; needs SARVAM_API_KEY), then Azure voices
    ("chetan_kn_conversation", "Chetan - natural Kannada + English, male (Sarvam, default)"),
    ("gokul", "Gokul - Kannada + English, male (Sarvam)"),
    ("vijay", "Vijay - Kannada + English, male (Sarvam)"),
    ("shubh", "Shubh - Kannada + English, male (Sarvam)"),
    ("aditya", "Aditya - Kannada + English, male (Sarvam)"),
    ("chaitra_kn_conversation", "Chaitra - natural Kannada + English, female (Sarvam)"),
    ("kavya", "Kavya - Kannada + English, female (Sarvam)"),
    ("en-IN-PrabhatIndicNeural", "Prabhat - English + Kannada, male (Azure)"),
    ("en-IN-ArjunIndicNeural", "Arjun - English + Kannada, male"),
    ("en-IN-AartiIndicNeural", "Aarti - English + Kannada, female"),
    ("en-IN-NeerjaIndicNeural", "Neerja - English + Kannada, female"),
    ("kn-IN-GaganNeural", "Gagan - Kannada, male"),
    ("kn-IN-SapnaNeural", "Sapna - Kannada, female"),
    ("en-IN-AaravNeural", "Aarav - Indian English, male"),
    ("en-US-AndrewNeural", "Andrew - US English, male"),
    ("en-GB-RyanNeural", "Ryan - British English, male"),
]


def _g(section, key, default):
    return getattr(section, key, default) if section is not None else default


def _clock_span(v: str) -> str:
    v = (v or "").strip()
    if v and not re.fullmatch(r"\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}", v):
        raise ValueError("quiet_hours must look like 22:30-07:00 (or be empty)")
    return v.replace(" ", "")


SCHEMA = {  # key: (type/validator, (min, max) or None)
    "volume": (int, (0, 10)),
    "wake_threshold": (float, (0.1, 0.95)),
    "music_wake_threshold": (float, (0.1, 0.95)),
    "quiet_hours": (_clock_span, None),
    "quiet_volume": (int, (0, 10)),
    "follow_up": (bool, None),
    "barge_in": (bool, None),
    "voice": (str, None),
    "effort": (str, None),
}


class Settings:
    def __init__(self, cfg, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()
        a, au, ww, bi, llm = cfg.assistant, cfg.audio, cfg.wakeword, getattr(cfg, "barge_in", None), cfg.llm
        self.values = {
            "volume": int(_g(au, "start_volume", 6)),
            "wake_threshold": float(_g(ww, "threshold", 0.5)),
            "music_wake_threshold": float(_g(ww, "music_threshold", 0.35)),
            "quiet_hours": str(_g(au, "quiet_hours", "")),
            "quiet_volume": int(_g(au, "quiet_volume", 3)),
            "follow_up": bool(_g(a, "follow_up", True)),
            "barge_in": bool(_g(bi, "enabled", True)),
            "voice": str(cfg.tts.voice),
            "effort": str(_g(llm, "effort", "low") or "low"),
        }
        self.defaults = dict(self.values)
        self.overrides: dict = {}  # only what the user changed is saved, so config.toml defaults still apply
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                for k, v in saved.items():
                    if k in SCHEMA:
                        v = self._validate(k, v)
                        if v != self.defaults[k]:
                            self.values[k] = self.overrides[k] = v
            except Exception as e:
                log.warning("Ignoring bad %s: %s", self.path.name, e)

    @staticmethod
    def _validate(key: str, value):
        kind, rng = SCHEMA[key]
        if kind is bool:
            v = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
        else:
            v = kind(value)
        if rng is not None:
            v = max(rng[0], min(rng[1], v))
        if key == "effort" and v not in ("low", "medium", "high"):
            raise ValueError("effort must be low, medium or high")
        if key == "voice" and not (re.fullmatch(r"[a-z]{2}-[A-Z]{2}-\w+Neural", v) or
                                   re.fullmatch(r"[a-z]+(_[a-z]+)*", v)):
            raise ValueError("voice must be a Sarvam speaker (chetan_kn_conversation) or an Azure voice name")
        return v

    def __getitem__(self, key):
        return self.values[key]

    def update(self, changes: dict) -> dict:
        """Validate + store. Returns only the keys that actually changed (unknown keys are rejected)."""
        changed = {}
        with self.lock:
            for k, v in changes.items():
                if k not in SCHEMA:
                    raise ValueError(f"unknown setting {k!r}")
                v = self._validate(k, v)
                if self.values.get(k) != v:
                    self.values[k] = v
                    changed[k] = v
                    if v == self.defaults[k]:
                        self.overrides.pop(k, None)
                    else:
                        self.overrides[k] = v
            if changed:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.overrides, indent=1), encoding="utf-8")
                os.replace(tmp, self.path)
        return changed

    def as_dict(self) -> dict:
        return {**self.values, "voices": [{"name": n, "label": l} for n, l in VOICES]}
