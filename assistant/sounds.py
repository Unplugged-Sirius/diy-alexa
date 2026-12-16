"""Synthesised UI sounds (no asset files needed). All mono float32 @ 24 kHz."""
from __future__ import annotations

import numpy as np

SR = 24000


def _tone(freq: float, dur: float, vol: float = 0.35) -> np.ndarray:
    t = np.arange(int(SR * dur)) / SR
    wave = np.sin(2 * np.pi * freq * t) + 0.25 * np.sin(2 * np.pi * 2 * freq * t)
    env = np.minimum(1.0, t / 0.01) * np.exp(-t * 5.0)  # quick attack, soft decay
    return (vol * wave * env).astype(np.float32)


def _gap(dur: float) -> np.ndarray:
    return np.zeros(int(SR * dur), dtype=np.float32)


def wake_chime() -> np.ndarray:
    """Rising two-note 'I'm listening' sound."""
    return np.concatenate([_tone(660, 0.12), _tone(990, 0.22)])


def done_chime() -> np.ndarray:
    """Falling two-note 'ok/never mind' sound."""
    return np.concatenate([_tone(880, 0.10, 0.25), _tone(587, 0.18, 0.25)])


def error_chime() -> np.ndarray:
    return np.concatenate([_tone(330, 0.15), _gap(0.05), _tone(330, 0.15)])


def reminder_chime() -> np.ndarray:
    return np.concatenate([_tone(784, 0.15), _tone(988, 0.15), _tone(1175, 0.3)])


def alarm_pattern() -> np.ndarray:
    """One ~1.6 s cycle of the alarm; loop it."""
    beep = _tone(1046, 0.18, 0.5)
    return np.concatenate([beep, _gap(0.08), beep, _gap(0.08), beep, _gap(0.9)])


def followup_chime() -> np.ndarray:
    """A short, soft blip: 'still listening' (follow-up mode, no wake word needed)."""
    return _tone(1046, 0.09, 0.18)
