"""End-to-end streaming check through the app's real pipeline.

1) build (training venv): writes 16 kHz test WAVs from HELD-OUT voices and songs into
   data/stream_check/, with a JSON sidecar listing when each wake word ends.
2) run (any env with openwakeword - e.g. the app's .venv): feeds each WAV in 1280-sample frames to
   openwakeword.model.Model(wakeword_models=[stg.onnx], inference_framework="onnx").predict()
   and reports the peak score per wake word and any triggers away from the wake words.

    .venv-train\\Scripts\\python stream_check.py build
    .venv\\Scripts\\python stream_check.py run --model d:\\diy-alexa\\models\\stg.onnx --threshold 0.5
"""
from __future__ import annotations

import argparse
import json
import time
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
OUT = HERE / "data" / "stream_check"
SR = 16000


def build(n_words=24, seed=11):
    import common as C
    rng = np.random.default_rng(seed)
    pos, music = C.Packed("tts_pos_heldout"), C.Packed("music_heldout")
    speech, conf = C.Packed("tts_speech_heldout"), C.Packed("tts_conf_heldout")
    rirs = C.rir_bank(100, seed=2)
    OUT.mkdir(parents=True, exist_ok=True)
    picks = rng.choice(len(pos), size=n_words, replace=False)

    def song(n, k):
        x = np.concatenate([music.get(i) for i in np.roll(np.arange(len(music)), -k)])
        off = int(rng.integers(5 * SR, len(x) - n - 5 * SR))
        return C.speaker_sim(rng, x[off:off + n])

    def words_file(name, snr):
        gap = 4 * SR
        n = gap * (n_words + 1)
        voice = np.zeros(n, np.float32)
        ends, meta = [], []
        for j, i in enumerate(picks):
            w = pos.get(i)
            if j % 3 == 2:
                w = C.apply_rir(np.concatenate([w, np.zeros(6000, np.float32)]), rirs[rng.integers(100)])[:len(w) + 6000]
            w = w / (C.active_rms(w) + 1e-9) * 0.05
            end = gap * (j + 1) + int(rng.uniform(-0.5, 0.5) * SR)
            voice[end - len(w):end] += w
            ends.append(end / SR)
            meta.append({"start_s": (end - len(w)) / SR, "end_s": end / SR, "text": pos.meta[i]["text"], "voice": pos.meta[i]["voice"]})
        if snr is None:
            x = voice + C.colored_noise(rng, n) * 0.05 / 10 ** (45 / 20)
        else:
            x = voice + C.mix_at_snr(0.05, song(n, j), snr)
            x = x + C.colored_noise(rng, n) * 0.05 / 10 ** (50 / 20)
        x = x / (np.abs(x).max() + 1e-9) * 0.7
        C.write_wav(OUT / f"{name}.wav", x)
        (OUT / f"{name}.json").write_text(json.dumps({"words": meta}, indent=1, ensure_ascii=False), encoding="utf-8")

    words_file("pos_clean", None)
    words_file("pos_music+5dB", 5.0)
    words_file("pos_music0dB", 0.0)
    # negatives: held-out music, held-out conversation + confusable phrases (with/without music)
    x = song(180 * SR, 0)
    C.write_wav(OUT / "neg_music.wav", x / (np.abs(x).max() + 1e-9) * 0.7)
    (OUT / "neg_music.json").write_text(json.dumps({"words": []}))
    parts = []
    for i in rng.permutation(len(speech))[:40]:
        parts += [speech.get(i) / (C.active_rms(speech.get(i)) + 1e-9) * 0.05, np.zeros(int(0.6 * SR), np.float32)]
    for i in rng.permutation(len(conf))[:100]:
        parts += [conf.get(i) / (C.active_rms(conf.get(i)) + 1e-9) * 0.05, np.zeros(int(0.7 * SR), np.float32)]
    sp = np.concatenate(parts)
    sp = sp + C.colored_noise(rng, len(sp)) * 0.05 / 10 ** (45 / 20)
    C.write_wav(OUT / "neg_conversation.wav", sp / (np.abs(sp).max() + 1e-9) * 0.7)
    (OUT / "neg_conversation.json").write_text(json.dumps({"words": []}))
    spm = sp + C.mix_at_snr(0.05, song(len(sp), 2), 5.0)
    C.write_wav(OUT / "neg_conversation_music+5dB.wav", spm / (np.abs(spm).max() + 1e-9) * 0.7)
    (OUT / "neg_conversation_music+5dB.json").write_text(json.dumps({"words": []}))
    print("wrote", sorted(p.name for p in OUT.glob("*.wav")))


def read_wav(path):
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def run(model_path, threshold, cooldown_s=1.5):
    from openwakeword.model import Model
    m = Model(wakeword_models=[str(model_path)], inference_framework="onnx")
    name = list(m.models.keys())[0]
    rows, summary = [], {}
    for wav in sorted(OUT.glob("*.wav")):
        meta = json.loads(wav.with_suffix(".json").read_text(encoding="utf-8"))
        x = read_wav(wav)
        m.reset()
        scores, t0 = [], time.perf_counter()
        for i in range(0, len(x) - 1280 + 1, 1280):                      # exactly like the app: 80 ms frames
            scores.append(float(m.predict(x[i:i + 1280])[name]))
        ms = (time.perf_counter() - t0) / max(1, len(scores)) * 1000
        scores = np.array(scores)
        t = (np.arange(len(scores)) + 1) * 1280 / SR                      # time at the end of each frame
        hit_mask = np.zeros(len(scores), bool)
        peaks = []
        for w in meta["words"]:
            # the wake word may fire as soon as the "G" starts, i.e. before the clip's end
            win = (t >= w.get("start_s", w["end_s"] - 1.0)) & (t <= w["end_s"] + 1.5)
            hit_mask |= win
            peaks.append(float(scores[win].max()))
        # triggers like the app: score >= threshold and >= cooldown since the last one
        trig, last = [], -1e9
        for ti, s in zip(t, scores):
            if s >= threshold and ti - last >= cooldown_s:
                trig.append(ti)
                last = ti
        false_trig = [ti for ti in trig if not hit_mask[int(round(ti * SR / 1280)) - 1]]
        dur_h = len(x) / SR / 3600
        r = {"file": wav.name, "seconds": round(len(x) / SR, 1), "ms_per_frame": round(ms, 2)}
        if peaks:
            r.update(words=len(peaks), detected=int(sum(p >= threshold for p in peaks)),
                     median_peak=round(float(np.median(peaks)), 3), min_peak=round(min(peaks), 3))
        r.update(false_triggers=len(false_trig), max_score_outside_words=round(float(scores[~hit_mask].max()), 3))
        rows.append(r)
        print(r, flush=True)
    return rows


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["build", "run"])
    ap.add_argument("--model", default=r"d:\diy-alexa\models\stg.onnx")
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.mode == "build":
        build()
    else:
        rows = run(a.model, a.threshold)
        if a.out:
            Path(a.out).write_text(json.dumps(rows, indent=1))
