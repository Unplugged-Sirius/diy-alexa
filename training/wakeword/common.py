"""Shared audio I/O, augmentation and feature helpers for the STG wake-word pipeline.

Feature extraction uses openwakeword.utils.AudioFeatures exactly like openwakeword/train.py:
16 kHz int16 clips of 2.0 s (32000 samples) -> embed_clips() -> (N, 16, 96), with the wake word
ending 0-250 ms before the end of the clip (openWakeWord's create_fixed_size_clip uses 0-200 ms).
"""
from __future__ import annotations

import json
import wave
from pathlib import Path

import numpy as np
from scipy import signal

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
CACHE = DATA / "cache"
FEAT = DATA / "features"
SR = 16000
CLIP = 32000            # 2 s -> 16 embedding frames, the model input
N_FRAMES = 16
HF_VAL = DATA / "hf" / "validation_set_features.npy"


# ------------------------------------------------------------------ audio io
def load_wav(path) -> np.ndarray:
    """16 kHz mono 16-bit WAV -> float32 in [-1, 1]. Resamples / downmixes if needed."""
    with wave.open(str(path), "rb") as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise ValueError(f"{path}: need 16-bit PCM")
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != SR:
        g = np.gcd(sr, SR)
        x = signal.resample_poly(x, SR // g, sr // g).astype(np.float32)
    return x


def write_wav(path, x: np.ndarray):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if x.dtype != np.int16:
        x = to_int16(x)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(x.tobytes())


def to_int16(x: np.ndarray) -> np.ndarray:
    return (np.clip(x, -1.0, 1.0) * 32767).astype(np.int16)


class Packed:
    """Many variable-length int16 clips stored in one memory-mapped array (shared by workers)."""

    def __init__(self, name: str):
        self.audio = np.load(CACHE / f"{name}.npy", mmap_mode="r")
        self.offsets = np.load(CACHE / f"{name}_offsets.npy")
        self.meta = json.loads((CACHE / f"{name}_meta.json").read_text(encoding="utf-8"))

    def __len__(self):
        return len(self.meta)

    def get(self, i: int) -> np.ndarray:
        a, b = self.offsets[i], self.offsets[i + 1]
        return self.audio[a:b].astype(np.float32) / 32768.0

    @staticmethod
    def write(name: str, clips: list[np.ndarray], meta: list[dict]):
        CACHE.mkdir(parents=True, exist_ok=True)
        lens = [len(c) for c in clips]
        offsets = np.concatenate([[0], np.cumsum(lens)]).astype(np.int64)
        arr = np.lib.format.open_memmap(CACHE / f"{name}.npy", mode="w+", dtype=np.int16, shape=(int(offsets[-1]),))
        for c, a in zip(clips, offsets[:-1]):
            arr[a:a + len(c)] = to_int16(c) if c.dtype != np.int16 else c
        arr.flush()
        del arr
        np.save(CACHE / f"{name}_offsets.npy", offsets)
        (CACHE / f"{name}_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


# ------------------------------------------------------------------ levels
def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)) + 1e-12))


def active_rms(x: np.ndarray, frame: int = 320) -> float:
    """RMS over the 'active' frames (within 30 dB of the loudest) - the level of the speech itself."""
    n = len(x) // frame
    if n < 1:
        return rms(x)
    f = np.sqrt(np.mean(x[: n * frame].reshape(n, frame).astype(np.float64) ** 2, axis=1) + 1e-12)
    act = f[f > f.max() * 10 ** (-30 / 20)]
    return float(np.sqrt(np.mean(act ** 2)))


def mix_at_snr(fg_level: float, bg: np.ndarray, snr_db: float) -> np.ndarray:
    """Scale bg so that fg_level / rms(bg) = snr_db."""
    b = rms(bg)
    if b < 1e-6:
        return bg * 0
    return bg * (fg_level / b / 10 ** (snr_db / 20))


# ------------------------------------------------------------------ room impulse responses
def synth_rir(rng: np.random.Generator) -> np.ndarray:
    """Synthetic RIR: direct path + sparse early reflections + exponentially decaying (and
    progressively low-passed) diffuse tail. RT60 0.15-0.9 s."""
    rt60 = rng.uniform(0.15, 0.9)
    n = int(min(1.0, rt60 * 1.1) * SR)
    t = np.arange(n) / SR
    tail = rng.standard_normal(n) * np.exp(-6.908 * t / rt60)
    # air absorption: the late tail loses highs - blend a low-passed copy in over time
    sos = signal.butter(2, rng.uniform(2500, 6000), "low", fs=SR, output="sos")
    lp = signal.sosfilt(sos, tail)
    w = np.clip(t / (rt60 * 0.5), 0, 1)
    tail = (1 - w) * tail + w * lp
    pre = int(rng.uniform(0.002, 0.01) * SR)        # gap between direct sound and the diffuse tail
    tail[:pre] = 0
    rir = tail * rng.uniform(0.1, 0.6)
    for _ in range(rng.integers(3, 10)):            # early reflections
        k = int(rng.uniform(0.002, 0.05) * SR)
        if k < n:
            rir[k] += rng.uniform(-0.6, 0.6)
    rir[0] = 1.0                                     # direct path
    # direct-to-reverberant ratio: scale the rest relative to the direct path
    rir[1:] *= rng.uniform(0.3, 1.5)
    return (rir / np.sqrt(np.sum(rir ** 2))).astype(np.float32)


def rir_bank(n: int, seed: int) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    return [synth_rir(rng) for _ in range(n)]


def apply_rir(x: np.ndarray, rir: np.ndarray) -> np.ndarray:
    y = signal.fftconvolve(x, rir)[: len(x)]
    r = rms(y)
    return (y * (rms(x) / r) if r > 0 else y).astype(np.float32)


# ------------------------------------------------------------------ filters / EQ
def _peaking(f0, gain_db, q):
    a = 10 ** (gain_db / 40)
    w0 = 2 * np.pi * f0 / SR
    alpha = np.sin(w0) / (2 * q)
    b = [1 + alpha * a, -2 * np.cos(w0), 1 - alpha * a]
    a_ = [1 + alpha / a, -2 * np.cos(w0), 1 - alpha / a]
    return signal.tf2sos(b, a_)


def mic_eq(rng: np.random.Generator, x: np.ndarray) -> np.ndarray:
    """Random microphone / room coloration: high-pass, optional low-pass, 1-3 peaking bands."""
    sos = [signal.butter(rng.integers(1, 3), rng.uniform(50, 250), "high", fs=SR, output="sos")]
    if rng.random() < 0.4:
        sos.append(signal.butter(2, rng.uniform(3500, 7500), "low", fs=SR, output="sos"))
    for _ in range(rng.integers(1, 4)):
        sos.append(_peaking(rng.uniform(150, 6000), rng.uniform(-8, 8), rng.uniform(0.5, 3)))
    return signal.sosfilt(np.vstack(sos), x).astype(np.float32)


def speaker_sim(rng: np.random.Generator, x: np.ndarray) -> np.ndarray:
    """Music coming out of a small speaker: weak bass, some coloration, sometimes a bit of distortion."""
    sos = [signal.butter(2, rng.uniform(90, 300), "high", fs=SR, output="sos")]
    for _ in range(rng.integers(0, 3)):
        sos.append(_peaking(rng.uniform(300, 6000), rng.uniform(-6, 6), rng.uniform(0.7, 2)))
    y = signal.sosfilt(np.vstack(sos), x).astype(np.float32)
    if rng.random() < 0.2:
        d = rng.uniform(1.5, 4)
        p = np.max(np.abs(y)) + 1e-9
        y = np.tanh(d * y / p) * p / np.tanh(d)
    return y


def colored_noise(rng: np.random.Generator, n: int, chunk: int = 10 * SR) -> np.ndarray:
    """White (beta 0) .. brown (beta 2) noise, unit RMS. Generated in <=10 s chunks (low memory)."""
    beta = rng.uniform(0, 2)
    out = np.empty(n, np.float32)
    for a in range(0, n, chunk):
        m = min(chunk, n - a)
        spec = np.fft.rfft(rng.standard_normal(m).astype(np.float32))
        f = np.fft.rfftfreq(m, 1 / SR).astype(np.float32)
        if len(f) > 1:
            f[0] = f[1]
            spec /= f ** (beta / 2)
        y = np.fft.irfft(spec, m).astype(np.float32)
        out[a:a + m] = y / (rms(y) + 1e-9)
    return out


def speed_perturb(x: np.ndarray, factor: float) -> np.ndarray:
    """Resample by `factor` (changes tempo and pitch together, like playing faster/slower)."""
    up = 100
    down = int(round(100 * factor))
    return signal.resample_poly(x, up, down).astype(np.float32)


def place(x: np.ndarray, n: int, end_gap: int) -> np.ndarray:
    """Put x in an n-sample window so that it ends end_gap samples before the window end."""
    out = np.zeros(n, dtype=np.float32)
    end = n - end_gap
    start = end - len(x)
    if start < 0:
        x = x[-start:]
        start = 0
    out[start:end] = x
    return out


# ------------------------------------------------------------------ features
_F = None


def features():
    """openWakeWord's own AudioFeatures (melspectrogram.onnx + embedding_model.onnx)."""
    global _F
    if _F is None:
        from openwakeword.utils import AudioFeatures
        _F = AudioFeatures(inference_framework="onnx", ncpu=1)
    return _F


def embed_clips(clips_int16: np.ndarray) -> np.ndarray:
    """(N, samples) int16 -> (N, frames, 96) float32, exactly like openwakeword train.py."""
    return features().embed_clips(clips_int16, batch_size=len(clips_int16), ncpu=1)


def embed_stream(x_int16: np.ndarray, chunk_s: int = 120) -> np.ndarray:
    """Long int16 audio -> (T, 96) embedding frames (one per 80 ms / 1280 samples), the same frames
    AudioFeatures._get_embeddings gives for the whole clip at once. Processed in chunks (to bound
    memory) that start on 1280-sample boundaries and overlap by >= one embedding receptive field."""
    F = features()
    hop = 1280
    ov = 11 * hop                     # >= 76 mel frames * 160 + 480 samples, multiple of hop
    step = max(1, chunk_s * SR // hop) * hop
    out, produced, i = [], 0, 0
    while i < len(x_int16):
        a = max(0, i - ov)
        seg = np.ascontiguousarray(x_int16[a: i + step])
        if len(seg) < 76 * 160 + 480:
            break
        e = F._get_embeddings(seg).reshape(-1, 96)
        g0 = a // hop                 # global frame index of e[0]
        if produced > g0:
            e = e[produced - g0:]
        out.append(e)
        produced = max(produced, g0) + len(e)
        i += step
    return np.concatenate(out).astype(np.float32) if out else np.zeros((0, 96), np.float32)
