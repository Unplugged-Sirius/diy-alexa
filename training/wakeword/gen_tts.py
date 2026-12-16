"""Generate positive / confusable-negative / general-speech clips with edge-tts.

Output: data/tts/<kind>/<voice>__<hash>.wav (16 kHz mono int16, leading/trailing silence trimmed)
and a manifest data/tts/manifest.jsonl with one line per clip:
    {"path", "kind", "text", "voice", "split", "rate", "pitch"}
kind  = pos | neg_conf | neg_speech
split = train | heldout   (decided per *voice*: held-out voices never appear in training)

Resumable: clips that already exist are skipped. ~8 requests in flight at a time.

    python gen_tts.py                 # everything
    python gen_tts.py --kinds pos     # just positives
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import sys
import wave
from pathlib import Path

import numpy as np

import texts

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
OUT = DATA / "tts"
SR = 16000

# Voices held out entirely for evaluation (~15%). Same-speaker variants (e.g. Andrew and
# AndrewMultilingual) are held out together.
HELDOUT_VOICES = {
    "en-IN-PrabhatNeural", "en-US-GuyNeural", "en-US-JennyNeural", "en-US-AndrewNeural",
    "en-US-AndrewMultilingualNeural", "en-GB-OliverNeural", "en-AU-NatashaNeural", "en-SG-WayneNeural",
    "kn-IN-GaganNeural", "ta-IN-PallaviNeural", "te-IN-MohanNeural", "hi-IN-SwaraNeural",
}
INDIC = ("hi", "mr", "bn", "gu", "kn", "ml", "ta", "te", "ur")


def pick_voices(all_voices: list[dict]) -> list[str]:
    out = []
    for v in all_voices:
        name, loc = v["ShortName"], v["Locale"]
        lang = loc.split("-")[0]
        if loc.startswith("en-") or (loc.endswith("-IN") and lang in INDIC) or name == "en-AU-WilliamMultilingualNeural":
            out.append(name)
    return sorted(set(out))


def split_of(voice: str) -> str:
    return "heldout" if voice in HELDOUT_VOICES else "train"


def lang_of(voice: str) -> str:
    return voice.split("-")[0]


def prosody(rng: random.Random) -> tuple[str, str]:
    rate = rng.randint(-25, 20)
    pitch = rng.randint(-15, 15)
    return f"{rate:+d}%", f"{pitch:+d}Hz"


def build_jobs(voices: list[str], kinds: set[str], seed: int = 1234) -> list[dict]:
    rng = random.Random(seed)
    jobs = []

    def add(kind, text, voice, n_prosody=1):
        for _ in range(n_prosody):
            rate, pitch = prosody(rng)
            jobs.append(dict(kind=kind, text=text, voice=voice, rate=rate, pitch=pitch, split=split_of(voice)))

    for v in voices:
        lang = lang_of(v)
        indic = lang in INDIC
        if "pos" in kinds:
            for t in texts.POSITIVE_LATIN:
                add("pos", t, v, 2 if indic else 3)
            for t in texts.POSITIVE_HEY:
                add("pos", t, v, 1)
            for t in texts.POSITIVE_NATIVE.get(lang, []):
                add("pos", t, v, 4)
        if "neg_conf" in kinds:
            for t in texts.CONFUSABLE_LATIN:
                add("neg_conf", t, v, 1)
            if lang in ("hi", "mr") or v.startswith("en-IN"):
                for t in texts.CONFUSABLE_HINDI:
                    add("neg_conf", t, v, 2 if lang in ("hi", "mr") else 1)
    if "neg_speech" in kinds:
        en_voices = [v for v in voices if v.startswith("en-")]
        hi_voices = [v for v in voices if lang_of(v) in ("hi", "mr") or v.startswith("en-IN")]
        ind_voices = [v for v in voices if v.startswith("en-IN") or lang_of(v) in INDIC]
        for t in texts.SPEECH_EN:  # 3 random English voices each + 1 Indian-accented
            for v in rng.sample(en_voices, 3) + rng.sample(ind_voices, 1):
                add("neg_speech", t, v)
        for t in texts.SPEECH_HI:
            for v in rng.sample(hi_voices, 3):
                add("neg_speech", t, v)
        for t in texts.SPEECH_HINGLISH:
            for v in rng.sample(ind_voices, 3):
                add("neg_speech", t, v)
        # the assistant's own reply voice: its speech must never wake it up
        for t in rng.sample(texts.SPEECH_EN, 40):
            add("neg_speech", t, "en-IN-NeerjaNeural")
    for j in jobs:
        h = hashlib.sha1(f"{j['text']}|{j['rate']}|{j['pitch']}".encode()).hexdigest()[:10]
        j["path"] = str(Path("tts") / j["kind"] / f"{j['voice']}__{h}.wav").replace("\\", "/")
    # de-duplicate (identical text+prosody+voice)
    return list({j["path"]: j for j in jobs}.values())


def decode_trim(mp3: bytes) -> np.ndarray:
    import miniaudio
    d = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=SR)
    x = np.frombuffer(d.samples, dtype=np.int16).astype(np.float32)
    return trim_silence(x).astype(np.int16)


def trim_silence(x: np.ndarray, frame: int = 160, rel_db: float = -35.0, margin: int = 480) -> np.ndarray:
    n = len(x) // frame
    if n < 2:
        return x
    rms = np.sqrt(np.mean(x[: n * frame].reshape(n, frame) ** 2, axis=1) + 1e-9)
    thr = max(rms.max() * 10 ** (rel_db / 20), 30.0)
    idx = np.where(rms > thr)[0]
    if len(idx) == 0:
        return x
    a = max(0, idx[0] * frame - margin)
    b = min(len(x), (idx[-1] + 1) * frame + margin)
    return x[a:b]


def write_wav(path: Path, x: np.ndarray):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(x.astype(np.int16).tobytes())
    tmp.replace(path)


async def synth(job: dict, sem: asyncio.Semaphore, manifest, stats: dict):
    import edge_tts
    out = DATA / job["path"]
    if out.exists():
        stats["skip"] += 1
        return
    async with sem:
        for attempt in range(6):
            try:
                comm = edge_tts.Communicate(job["text"], job["voice"], rate=job["rate"], pitch=job["pitch"])
                buf = bytearray()
                async for chunk in comm.stream():
                    if chunk["type"] == "audio":
                        buf.extend(chunk["data"])
                if not buf:
                    raise RuntimeError("no audio")
                x = decode_trim(bytes(buf))
                if len(x) < 1600:
                    raise RuntimeError("too short")
                write_wav(out, x)
                manifest.write(json.dumps(job, ensure_ascii=False) + "\n")
                manifest.flush()
                stats["ok"] += 1
                return
            except Exception as e:  # throttling / transient network errors: back off and retry
                if attempt == 5:
                    stats["fail"] += 1
                    print(f"FAILED {job['voice']} {job['text']!r}: {e}", file=sys.stderr, flush=True)
                    return
                await asyncio.sleep(1.5 * 2 ** attempt + random.random())


async def main_async(args):
    import edge_tts
    voices_file = DATA / "voices.json"
    if voices_file.exists():
        all_voices = json.loads(voices_file.read_text(encoding="utf-8"))
    else:
        all_voices = await edge_tts.list_voices()
        DATA.mkdir(parents=True, exist_ok=True)
        voices_file.write_text(json.dumps(all_voices), encoding="utf-8")
    voices = pick_voices(all_voices)
    jobs = build_jobs(voices, set(args.kinds))
    (DATA / "voice_split.json").write_text(json.dumps(
        {"train": [v for v in voices if split_of(v) == "train"],
         "heldout": [v for v in voices if split_of(v) == "heldout"]}, indent=1), encoding="utf-8")
    # general speech first (needed for babble/conversation negatives), then positives, then confusables
    order = {"neg_speech": 0, "pos": 1, "neg_conf": 2}
    random.Random(0).shuffle(jobs)
    jobs.sort(key=lambda j: order[j["kind"]])
    print(f"{len(voices)} voices ({sum(split_of(v) == 'heldout' for v in voices)} held out), {len(jobs)} clips", flush=True)
    sem = asyncio.Semaphore(args.concurrency)
    stats = {"ok": 0, "skip": 0, "fail": 0}
    OUT.mkdir(parents=True, exist_ok=True)
    queue: asyncio.Queue = asyncio.Queue()
    for j in jobs:
        queue.put_nowait(j)
    with open(OUT / "manifest.jsonl", "a", encoding="utf-8") as manifest:
        async def worker():
            while not queue.empty():
                j = queue.get_nowait()
                await synth(j, sem, manifest, stats)
                done = stats["ok"] + stats["skip"] + stats["fail"]
                if done % 250 == 0:
                    print(f"{done}/{len(jobs)} {stats}", flush=True)
        await asyncio.gather(*[worker() for _ in range(args.concurrency)])
    print("done", stats, flush=True)


def load_manifest() -> list[dict]:
    """Manifest rows whose wav exists (last write wins)."""
    rows = {}
    mf = OUT / "manifest.jsonl"
    if mf.exists():
        for line in mf.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:      # a line being written right now
                    continue
                if (DATA / r["path"]).exists():
                    rows[r["path"]] = r
    return list(rows.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--kinds", nargs="+", default=["pos", "neg_conf", "neg_speech"])
    ap.add_argument("--concurrency", type=int, default=8)
    asyncio.run(main_async(ap.parse_args()))
