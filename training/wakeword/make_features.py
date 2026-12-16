"""Augment audio and compute openWakeWord features for training and evaluation.

Reads   data/tts/manifest.jsonl (gen_tts.py), data/music/{train,heldout}/*.wav (download_music.py),
        d:/diy-alexa/data/wake_samples/*.wav (the user's own recordings, optional extra positives)
Writes  data/cache/*.npy            packed int16 audio (memory-mapped by the workers)
        data/features/*.npy         float16 features
            clip sets   (N, 16, 96): pos_train, conf_train           - 2 s windows, word ends 0-250 ms before the end
            eval sets   (N, 29, 96): pos_eval_<cond>, conf_eval_<cond> - 3.04 s windows, score = max over 16-frame windows
            stream sets (T, 96)    : neg_music_train, neg_speech_train, eval_music, eval_speech, eval_speech_music
                                     (+ <name>_bounds.npy with segment boundaries so windows never straddle two segments)

    python make_features.py                    # everything that's missing
    python make_features.py --only pos_train   # rebuild one set (e.g. after adding your own recordings)
    python make_features.py --force            # rebuild all
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np

import common as C

USER_SAMPLES = Path(r"d:\diy-alexa\data\wake_samples")
EVAL_N = 48640          # 3.04 s eval clips -> 29 embedding frames
EVAL_END = (2.2, 2.6)   # where the word ends inside an eval clip (s)
CLIP_ROUNDS_POS = 10    # augmented copies per TTS positive
CLIP_ROUNDS_POS_MUSIC = 6   # extra copies over music only, SNR -3..+12 dB
CLIP_ROUNDS_USER = 40   # augmented copies per user recording
CLIP_ROUNDS_CONF = 3

# ------------------------------------------------------------------ packing
def pack_all(force=False):
    sys.path.insert(0, str(C.HERE))
    from gen_tts import load_manifest
    C.CACHE.mkdir(parents=True, exist_ok=True)
    rows = load_manifest()
    groups = {}
    for r in rows:
        kind = {"pos": "pos", "neg_conf": "conf", "neg_speech": "speech"}[r["kind"]]
        groups.setdefault(f"tts_{kind}_{r['split']}", []).append(r)
    for name, rs in groups.items():
        if (C.CACHE / f"{name}.npy").exists() and not force:
            continue
        rs.sort(key=lambda r: r["path"])
        clips = [C.load_wav(C.DATA / r["path"]) for r in rs]
        C.Packed.write(name, clips, rs)
        print(f"packed {name}: {len(rs)} clips, {sum(map(len, clips)) / C.SR / 60:.1f} min", flush=True)
    for split in ("train", "heldout"):
        name = f"music_{split}"
        if (C.CACHE / f"{name}.npy").exists() and not force:
            continue
        files = sorted((C.DATA / "music" / split).glob("*.wav"))
        clips = [C.load_wav(f) for f in files]
        C.Packed.write(name, clips, [{"path": f.name} for f in files])
        print(f"packed {name}: {len(files)} songs, {sum(map(len, clips)) / C.SR / 60:.1f} min", flush=True)
    # the user's own recordings (always re-packed: the dashboard may have added more)
    files = sorted(USER_SAMPLES.glob("*.wav")) if USER_SAMPLES.exists() else []
    clips, meta = [], []
    for f in files:
        try:
            x = trim(C.load_wav(f))
            if 0.25 * C.SR < len(x) < 1.9 * C.SR:
                clips.append(x)
                meta.append({"path": str(f)})
            else:
                print(f"skipping {f.name}: {len(x) / C.SR:.2f} s after trimming (want 0.25-1.9 s)")
        except Exception as e:
            print(f"skipping {f.name}: {e}")
    if clips:
        C.Packed.write("user_pos", clips, meta)
    else:
        for suf in (".npy", "_offsets.npy", "_meta.json"):
            (C.CACHE / f"user_pos{suf}").unlink(missing_ok=True)
    print(f"user recordings: {len(clips)}", flush=True)


def trim(x, frame=160, rel_db=-35.0, margin=480):
    n = len(x) // frame
    r = np.sqrt(np.mean(x[: n * frame].reshape(n, frame) ** 2, axis=1) + 1e-12)
    thr = max(r.max() * 10 ** (rel_db / 20), 1e-3)
    idx = np.where(r > thr)[0]
    if len(idx) == 0:
        return x
    return x[max(0, idx[0] * frame - margin): min(len(x), (idx[-1] + 1) * frame + margin)]


# ------------------------------------------------------------------ worker state
W = {}


def _init(split_banks=True):
    import onnxruntime  # noqa: F401  (load early)
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    for name in ["tts_pos_train", "tts_pos_heldout", "tts_conf_train", "tts_conf_heldout",
                 "tts_speech_train", "tts_speech_heldout", "music_train", "music_heldout", "user_pos"]:
        if (C.CACHE / f"{name}.npy").exists():
            W[name] = C.Packed(name)
    W["rir_train"] = C.rir_bank(400, seed=1)
    W["rir_eval"] = C.rir_bank(100, seed=2)
    C.features()


def _music(rng, split, n):
    m = W[f"music_{split}"]
    i = rng.integers(len(m))
    a, b = m.offsets[i], m.offsets[i + 1]
    # skip the first/last 5 s (fades), take n samples
    lo, hi = a + 5 * C.SR, max(a + 5 * C.SR + 1, b - 5 * C.SR - n)
    s = rng.integers(lo, hi)
    return m.audio[s:s + n].astype(np.float32) / 32768.0


def _babble(rng, split, n):
    sp = W[f"tts_speech_{split}"]
    out = np.zeros(n, np.float32)
    for _ in range(rng.integers(1, 4)):
        c = sp.get(rng.integers(len(sp)))
        c = c * 10 ** (rng.uniform(-6, 0) / 20)
        off = rng.integers(-len(c) // 2, n)
        a, b = max(0, off), min(n, off + len(c))
        if b > a:
            out[a:b] += c[a - off:b - off]
    return out


def background(rng, kind, split, n, rirs):
    if kind == "music":
        bg = _music(rng, split, n)
        if rng.random() < 0.8:
            bg = C.speaker_sim(rng, bg)
    elif kind == "babble":
        bg = _babble(rng, split, n)
    elif kind == "tv":
        b = _babble(rng, split, n)       # TV: dialogue over a soundtrack
        bg = b + C.mix_at_snr(C.rms(b) + 1e-4, _music(rng, split, n), rng.uniform(0, 10))
    elif kind == "noise":
        bg = C.colored_noise(rng, n)
        if rng.random() < 0.3:   # fluctuating noise (fan / traffic / water)
            env = np.interp(np.arange(n), np.linspace(0, n, 8), rng.uniform(0.3, 1.0, 8))
            bg = bg * env.astype(np.float32)
    else:
        return None
    if rng.random() < 0.5:
        bg = C.apply_rir(bg, rirs[rng.integers(len(rirs))])
    return bg.astype(np.float32)


def render(rng, speech, n, end, split, bg_kind=None, snr=None, rir=None, eq=True, ctx_speech=None,
           speed=None):
    """One augmented example: `speech` ends at sample `end` of an n-sample window."""
    rirs = W["rir_train"] if split == "train" else W["rir_eval"]
    s = speech
    if speed is not None:
        s = C.speed_perturb(s, speed)
    level = C.active_rms(s)
    tail = int(0.4 * C.SR)
    if rir is not None:
        s = C.apply_rir(np.concatenate([s, np.zeros(tail, np.float32)]), rir)
        level = C.active_rms(s)
    else:
        s = np.concatenate([s, np.zeros(tail, np.float32)])
    x = np.zeros(n + tail, np.float32)
    start = end - (len(s) - tail)
    a = max(0, start)
    x[a:start + len(s)] = s[a - start:]
    x = x[:n]
    if ctx_speech is not None:          # someone was talking just before the wake word
        c = ctx_speech * (level / (C.active_rms(ctx_speech) + 1e-9)) * 10 ** (rng.uniform(-6, 3) / 20)
        cend = max(0, start - int(rng.uniform(0.1, 0.5) * C.SR))
        cs = cend - len(c)
        if cend > 0:
            x[max(0, cs):cend] += c[max(0, -cs):]
    if bg_kind:
        bg = background(rng, bg_kind, split, n, rirs)
        x = x + C.mix_at_snr(level, bg, snr)
    # microphone self-noise / room tone: never digital silence
    x = x + C.colored_noise(rng, n) * level / 10 ** (rng.uniform(35, 65) / 20)
    if eq:
        x = C.mic_eq(rng, x)
    # input level: speech at -42..-14 dBFS; loud music may clip the ADC
    x = x * (10 ** (rng.uniform(-42, -14) / 20) / (level + 1e-9))
    return C.to_int16(x)


def train_bg(rng):
    """Background mix for training clips: lots of music (priority #1), some babble/TV/noise."""
    r = rng.random()
    if r < 0.50:
        return "music", rng.uniform(-5, 15)
    if r < 0.60:
        return "babble", rng.uniform(0, 15)
    if r < 0.68:
        return "tv", rng.uniform(-3, 12)
    if r < 0.80:
        return "noise", rng.uniform(0, 25)
    return None, None


# ------------------------------------------------------------------ jobs
def job_clips(args):
    """Training clips (N, 16, 96): source packed set, indices, seed, is_positive."""
    src, idxs, seed, positive = args[:4]
    music_only = len(args) > 4 and args[4] == "music"
    rng = np.random.default_rng(seed)
    P = W[src]
    out = []
    for i in idxs:
        sp = P.get(i)
        end = C.CLIP - int(rng.uniform(0, 0.25) * C.SR)
        if not positive and rng.random() < 0.25:     # confusables anywhere in the window, too
            end = int(rng.uniform(0.3, 1.0) * C.CLIP)
        bg, snr = ("music", rng.uniform(-3, 12)) if music_only else train_bg(rng)
        rir = W["rir_train"][rng.integers(400)] if rng.random() < 0.5 else None
        speed = rng.uniform(0.88, 1.12) if rng.random() < 0.35 else None
        ctx = W["tts_speech_train"].get(rng.integers(len(W["tts_speech_train"]))) if rng.random() < 0.15 else None
        out.append(render(rng, sp, C.CLIP, end, "train", bg, snr, rir, rng.random() < 0.8, ctx, speed))
    return C.embed_clips(np.stack(out)).astype(np.float16)


def job_eval(args):
    """Eval clips (N, 29, 96) under a fixed condition, held-out voices/music/RIRs."""
    src, idxs, seed, cond = args
    rng = np.random.default_rng(seed)
    P = W[src]
    out = []
    for i in idxs:
        sp = P.get(i)
        end = int(rng.uniform(*EVAL_END) * C.SR)
        bg, snr, rir = None, None, None
        if cond.startswith("music"):
            bg, snr = "music", float(cond[5:])
        if cond == "reverb":
            rir = W["rir_eval"][rng.integers(100)]
        out.append(render(rng, sp, EVAL_N, end, "heldout", bg, snr, rir, eq=(cond != "clean")))
    return C.embed_clips(np.stack(out)).astype(np.float16)


def _concat_speech(rng, P, idxs, gap=(0.15, 1.2), rirs=None):
    parts = []
    for i in idxs:
        c = P.get(i)
        c = c / (C.active_rms(c) + 1e-9) * 10 ** (rng.uniform(-6, 3) / 20)
        if rirs is not None and rng.random() < 0.5:
            c = C.apply_rir(np.concatenate([c, np.zeros(4000, np.float32)]), rirs[rng.integers(len(rirs))])
        parts += [c, np.zeros(int(rng.uniform(*gap) * C.SR), np.float32)]
    return np.concatenate(parts)


def job_stream(args):
    """Negative streams (T, 96)."""
    kind, payload, seed = args
    rng = np.random.default_rng(seed)
    if kind in ("music_train", "music_heldout"):
        split = kind.split("_")[1]
        rirs = W["rir_train"] if split == "train" else W["rir_eval"]
        song, a, b = payload                       # one ~30 s segment of a song (keeps memory low)
        m = W[f"music_{split}"]
        x = m.audio[m.offsets[song] + a: m.offsets[song] + b].astype(np.float32) / 32768.0
        x = C.speaker_sim(rng, x) if rng.random() < 0.8 else x
        if rng.random() < 0.7:
            x = C.apply_rir(x, rirs[rng.integers(len(rirs))])
        lvl = C.rms(x)
        x = x + C.colored_noise(rng, len(x)) * lvl / 10 ** (rng.uniform(30, 60) / 20)
        x = C.mic_eq(rng, x) if split == "train" or rng.random() < 0.5 else x
        x = x * (10 ** (rng.uniform(-35, -10) / 20) / (C.rms(x) + 1e-9))
        return C.embed_stream(C.to_int16(x))
    if kind == "longform":
        path, a, b, split = payload
        rirs = W["rir_train"] if split == "train" else W["rir_eval"]
        x = np.memmap(path, dtype=np.int16, mode="r")[a:b].astype(np.float32) / 32768.0
        is_music = Path(path).name.startswith("music__")
        if rng.random() < (0.8 if is_music else 0.5):     # played through a (small) speaker
            x = C.speaker_sim(rng, x)
        if rng.random() < 0.7:
            x = C.apply_rir(x, rirs[rng.integers(len(rirs))])
        lvl = C.rms(x) + 1e-6
        x = x + C.colored_noise(rng, len(x)) * lvl / 10 ** (rng.uniform(30, 60) / 20)
        if split == "train":
            x = C.mic_eq(rng, x)
        x = x * (10 ** (rng.uniform(-35, -12) / 20) / (C.rms(x) + 1e-9))
        return C.embed_stream(C.to_int16(x))
    # speech streams: (src_names, indices list, with_music)
    srcs, idxs, music_snr = payload
    split = "train" if srcs[0].endswith("train") else "heldout"
    rirs = W["rir_train"] if split == "train" else W["rir_eval"]
    pieces = []
    for src, ii in zip(srcs, idxs):
        pieces.append(_concat_speech(rng, W[src], ii, rirs=rirs))
    x = np.concatenate(pieces)
    lvl = C.active_rms(x)
    if music_snr is not None:
        m = W[f"music_{split}"]
        bg = np.concatenate([m.get(rng.integers(len(m))) for _ in range(1 + len(x) // (120 * C.SR))])
        off = rng.integers(0, max(1, len(bg) - len(x)))
        bg = bg[off:off + len(x)]
        if len(bg) < len(x):
            bg = np.pad(bg, (0, len(x) - len(bg)))
        bg = C.speaker_sim(rng, bg)
        x = x + C.mix_at_snr(lvl, bg, music_snr)
    x = x + C.colored_noise(rng, len(x)) * lvl / 10 ** (rng.uniform(35, 60) / 20)
    if split == "train":
        x = C.mic_eq(rng, x)
    x = x * (10 ** (rng.uniform(-38, -16) / 20) / (lvl + 1e-9))
    return C.embed_stream(C.to_int16(x))


# ------------------------------------------------------------------ drivers
def save_clips(name, pool, jobs, fn):
    t = time.time()
    res = [r for r in pool.imap(fn, jobs)]
    arr = np.concatenate(res) if res else np.zeros((0, 16, 96), np.float16)
    np.save(C.FEAT / f"{name}.npy", arr)
    print(f"{name}: {arr.shape} in {time.time() - t:.0f}s", flush=True)


def save_streams(name, pool, jobs):
    t = time.time()
    res = list(pool.imap(job_stream, jobs))
    lens = [len(r) for r in res]
    arr = np.concatenate(res).astype(np.float16)
    np.save(C.FEAT / f"{name}.npy", arr)
    np.save(C.FEAT / f"{name}_bounds.npy", np.concatenate([[0], np.cumsum(lens)]).astype(np.int64))
    print(f"{name}: {arr.shape} ({arr.shape[0] * 0.08 / 3600:.2f} h) in {time.time() - t:.0f}s", flush=True)


def song_segments(name, seg_s=30):
    """(song, start, end) sample ranges of ~30 s covering each song."""
    off = np.load(C.CACHE / f"{name}_offsets.npy")
    out = []
    for i in range(len(off) - 1):
        n = int(off[i + 1] - off[i])
        for a in range(0, n, seg_s * C.SR):
            if n - a >= 5 * C.SR:
                out.append((i, a, min(n, a + seg_s * C.SR)))
    return out


def longform_segments(split, kinds=None, seg_s=30):
    out = []
    for f in sorted((C.DATA / "longform" / split).glob("*.s16")):
        if kinds and f.name.split("__")[0] not in kinds:
            continue
        n = f.stat().st_size // 2
        for a in range(0, n, seg_s * C.SR):
            if n - a >= 5 * C.SR:
                out.append((str(f), a, min(n, a + seg_s * C.SR), split))
    return out


def chunks(idxs, k):
    return [idxs[i:i + k] for i in range(0, len(idxs), k)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--repack", action="store_true")
    args = ap.parse_args()
    C.FEAT.mkdir(parents=True, exist_ok=True)
    pack_all(force=args.repack)

    def want(name):
        if args.only:
            return name in args.only
        return args.force or not (C.FEAT / f"{name}.npy").exists()

    sizes = {n: len(C.Packed(n)) for n in ["tts_pos_train", "tts_pos_heldout", "tts_conf_train",
                                           "tts_conf_heldout", "tts_speech_train", "tts_speech_heldout",
                                           "music_train", "music_heldout"]}
    if (C.CACHE / "user_pos.npy").exists():
        sizes["user_pos"] = len(C.Packed("user_pos"))
    print(sizes, flush=True)
    seed = itertools.count(10_000_000, 7919)

    with Pool(args.workers, initializer=_init) as pool:
        if want("pos_train"):
            jobs = []
            for r in range(CLIP_ROUNDS_POS):
                for ch in chunks(list(range(sizes["tts_pos_train"])), 64):
                    jobs.append(("tts_pos_train", ch, next(seed), True))
            save_clips("pos_train", pool, jobs, job_clips)
        if want("pos_train_music"):     # extra copies of every positive over music (priority #1)
            jobs = []
            for r in range(CLIP_ROUNDS_POS_MUSIC):
                for ch in chunks(list(range(sizes["tts_pos_train"])), 64):
                    jobs.append(("tts_pos_train", ch, next(seed), True, "music"))
            save_clips("pos_train_music", pool, jobs, job_clips)
        if want("user_pos_train"):
            jobs = []
            if sizes.get("user_pos"):
                for r in range(CLIP_ROUNDS_USER):
                    for ch in chunks(list(range(sizes["user_pos"])), 64):
                        jobs.append(("user_pos", ch, next(seed), True))
            save_clips("user_pos_train", pool, jobs, job_clips)
        if want("conf_train"):
            jobs = []
            for r in range(CLIP_ROUNDS_CONF):
                for ch in chunks(list(range(sizes["tts_conf_train"])), 64):
                    jobs.append(("tts_conf_train", ch, next(seed), False))
            save_clips("conf_train", pool, jobs, job_clips)
        for cond in ["clean", "music5", "music0", "reverb", "music-3"]:
            if want(f"pos_eval_{cond}"):
                jobs = [("tts_pos_heldout", ch, 777 + k, cond)
                        for k, ch in enumerate(chunks(list(range(sizes["tts_pos_heldout"])), 32))]
                save_clips(f"pos_eval_{cond}", pool, jobs, job_eval)
        for cond in ["clean", "music5"]:
            if want(f"conf_eval_{cond}"):
                jobs = [("tts_conf_heldout", ch, 999 + k, cond)
                        for k, ch in enumerate(chunks(list(range(sizes["tts_conf_heldout"])), 32))]
                save_clips(f"conf_eval_{cond}", pool, jobs, job_eval)
        if want("neg_music_train"):
            jobs = [("music_train", seg, next(seed)) for _ in range(3) for seg in song_segments("music_train")]
            save_streams("neg_music_train", pool, jobs)
        if want("eval_music"):
            jobs = [("music_heldout", seg, 4242 + k) for k, seg in enumerate(song_segments("music_heldout"))]
            save_streams("eval_music", pool, jobs)
        if want("neg_speech_train"):
            rng = np.random.default_rng(5)
            jobs = []
            for v in range(3):
                sp = rng.permutation(sizes["tts_speech_train"])
                cf = rng.permutation(sizes["tts_conf_train"])
                # ~2-3 minute streams mixing sentences and confusable words
                for a, b in zip(chunks(list(sp), 8), chunks(list(cf), 30)):
                    snr = None if rng.random() < 0.4 else float(rng.uniform(-5, 15))
                    jobs.append(("speech", (["tts_speech_train", "tts_conf_train"], [a, b], snr), next(seed)))
            save_streams("neg_speech_train", pool, jobs)
        if want("neg_longform_train") and longform_segments("train"):
            jobs = [("longform", seg, next(seed)) for seg in longform_segments("train")]
            save_streams("neg_longform_train", pool, jobs)
        if want("eval_tv") and longform_segments("heldout", {"tv", "podcast", "news", "vlog"}):
            jobs = [("longform", seg, 5151 + k) for k, seg in enumerate(longform_segments("heldout", {"tv", "podcast", "news", "vlog"}))]
            save_streams("eval_tv", pool, jobs)
        if want("eval_music_mix") and longform_segments("heldout", {"music"}):
            jobs = [("longform", seg, 6161 + k) for k, seg in enumerate(longform_segments("heldout", {"music"}))]
            save_streams("eval_music_mix", pool, jobs)
        for name, snr in [("eval_speech", None), ("eval_speech_music", 5.0)]:
            if want(name):
                rng = np.random.default_rng(6 if snr is None else 7)
                sp = rng.permutation(sizes["tts_speech_heldout"])
                cf = rng.permutation(sizes["tts_conf_heldout"])
                jobs = [("speech", (["tts_speech_heldout", "tts_conf_heldout"], [a, b], snr), 31337 + k)
                        for k, (a, b) in enumerate(zip(chunks(list(sp), 4), chunks(list(cf), 30)))]
                save_streams(name, pool, jobs)


if __name__ == "__main__":
    main()
