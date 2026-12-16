"""Apples-to-apples baseline: how does the built-in openWakeWord "alexa" model do on the SAME
held-out voices, held-out music and SNRs that evaluate.py uses for STG?

Synthesises "Alexa" with the 12 held-out edge-tts voices (several rates/pitches), builds the same
eval clips (clean / +5 dB / 0 dB / -3 dB music / reverb) and scores alexa_v0.1.onnx.

    python baseline_alexa.py      -> data/baseline_alexa_recall.json
"""
from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path

import numpy as np

import common as C
import gen_tts
import make_features as M

ALEXA = Path(r"d:\diy-alexa\.venv\Lib\site-packages\openwakeword\resources\models\alexa_v0.1.onnx")


def synth():
    rng = random.Random(7)
    jobs = []
    for v in sorted(gen_tts.HELDOUT_VOICES):
        for t in ["Alexa", "Alexa!", "Alexa.", "Alexa?"]:
            for _ in range(2):
                rate, pitch = gen_tts.prosody(rng)
                jobs.append(dict(kind="alexa", text=t, voice=v, rate=rate, pitch=pitch, split="heldout",
                                 path=f"tts/alexa/{v}__{abs(hash((t, rate, pitch))) % 10**10}.wav"))

    async def run():
        sem = asyncio.Semaphore(6)
        stats = {"ok": 0, "skip": 0, "fail": 0}
        with open(C.DATA / "tts" / "alexa_manifest.jsonl", "w", encoding="utf-8") as mf:
            await asyncio.gather(*[gen_tts.synth(j, sem, mf, stats) for j in jobs])
        print(stats)
    asyncio.run(run())
    rows = [json.loads(l) for l in (C.DATA / "tts" / "alexa_manifest.jsonl").read_text(encoding="utf-8").splitlines() if l]
    rows = [r for r in rows if (C.DATA / r["path"]).exists()]
    C.Packed.write("alexa_heldout", [C.load_wav(C.DATA / r["path"]) for r in rows], rows)


def main():
    if not (C.CACHE / "alexa_heldout.npy").exists():
        synth()
    M._init()
    M.W["alexa_heldout"] = C.Packed("alexa_heldout")
    import onnxruntime as ort
    s = ort.InferenceSession(str(ALEXA), providers=["CPUExecutionProvider"])
    name = s.get_inputs()[0].name
    n = len(M.W["alexa_heldout"])
    res = {"n": n}
    for cond in ["clean", "music5", "music0", "music-3", "reverb"]:
        feats = np.concatenate([M.job_eval(("alexa_heldout", list(range(a, min(n, a + 32))), 777 + k, cond))
                                for k, a in enumerate(range(0, n, 32))]).astype(np.float32)
        mx = np.array([max(s.run(None, {name: f[None, i:i + 16]})[0][0, 0] for i in range(f.shape[0] - 15))
                       for f in feats])
        res[cond] = {str(t): float((mx >= t).mean()) for t in (0.3, 0.5, 0.7)}
        print(cond, res[cond], flush=True)
    (C.DATA / "baseline_alexa_recall.json").write_text(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
