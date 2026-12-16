"""End-of-speech detection: decides when you've started and finished talking."""
from __future__ import annotations

import logging
from typing import Callable

import numpy as np

from .audio import FRAME, SAMPLE_RATE

log = logging.getLogger("vad")
FRAME_S = FRAME / SAMPLE_RATE  # 0.08 s


def rms(frame: np.ndarray) -> float:
    return float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) if len(frame) else 0.0


class Endpointer:
    def __init__(self, aggressiveness=2, no_speech_timeout_s=6.0, end_silence_s=0.8,
                 max_utterance_s=45.0, min_speech_s=0.25, min_rms=80.0, end_silence_long_s=1.4,
                 long_after_s=2.5):
        self.no_speech_timeout = no_speech_timeout_s
        self.end_silence = end_silence_s
        self.end_silence_long = end_silence_long_s
        self.long_after_s = long_after_s
        self.max_len = max_utterance_s
        self.min_speech = min_speech_s
        self.min_rms = min_rms  # quiet USB mics: lower this (see --test-mic levels)
        try:
            import webrtcvad
            self.vad = webrtcvad.Vad(int(aggressiveness))
        except Exception:
            log.warning("webrtcvad not available - falling back to an energy-based detector")
            self.vad = None

    def voiced(self, frame: np.ndarray) -> bool:
        """Does this 80 ms frame contain voice (ignoring loudness)?"""
        if self.vad is None:
            return True
        sub = 160
        raw = frame.astype(np.int16).tobytes()
        return sum(self.vad.is_speech(raw[i * 2 * sub:(i + 1) * 2 * sub], SAMPLE_RATE)
                   for i in range(len(frame) // sub)) >= 4

    def is_speech(self, frame: np.ndarray, ambient_rms: float) -> bool:
        if self.vad is not None:
            sub = 160  # 10 ms sub-frames
            raw = frame.astype(np.int16).tobytes()
            voiced = sum(
                self.vad.is_speech(raw[i * 2 * sub:(i + 1) * 2 * sub], SAMPLE_RATE)
                for i in range(len(frame) // sub)
            )
            # also require some energy so fan/AC hum that fools the VAD doesn't count
            return voiced >= 3 and rms(frame) > max(self.min_rms, 1.5 * ambient_rms)
        return rms(frame) > max(self.min_rms * 2.5, 2.5 * ambient_rms)

    def capture(self, read: Callable[[], np.ndarray], ambient_rms: float = 0.0,
                ignore_first_s: float = 0.4, no_speech_timeout: float | None = None,
                prior_speech_s: float = 0.0) -> np.ndarray | None:
        """Pull frames from `read()` until the utterance ends. Returns int16 audio or None.
        The first `ignore_first_s` is recorded but not counted as speech, so the mic hearing
        our own wake chime can't fool it into thinking you've already started talking."""
        no_speech_limit = self.no_speech_timeout if no_speech_timeout is None else no_speech_timeout
        frames: list[np.ndarray] = []
        elapsed = speech = silence = 0.0
        started = False
        while True:
            frame = read()
            frames.append(frame)
            elapsed += FRAME_S
            if elapsed <= ignore_first_s:
                continue
            if self.is_speech(frame, ambient_rms):
                speech += FRAME_S
                silence = 0.0
                if speech >= 0.16:
                    started = True
            else:
                silence += FRAME_S
            # Short commands end fast; once someone is talking at length, allow thinking pauses.
            talked = speech + prior_speech_s  # a continuation knows you've already been talking a while
            needed = self.end_silence if talked < self.long_after_s else max(self.end_silence, self.end_silence_long)
            if started and silence >= needed:
                break
            if not started and elapsed >= no_speech_limit:
                log.info("No speech heard")
                return None
            if elapsed >= self.max_len:
                break
        if speech < self.min_speech:
            return None
        # trim most of the trailing silence (keep 0.3 s) - shorter upload, fewer hallucinations
        keep = max(1, len(frames) - int(max(0.0, silence - 0.3) / FRAME_S))
        return np.concatenate(frames[:keep])
