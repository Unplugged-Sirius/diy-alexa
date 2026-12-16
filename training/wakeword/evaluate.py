"""Evaluate a trained STG model on held-out data (voices, songs, RIRs and HF negatives never used
for training) and write metrics.json + a markdown table.

    python evaluate.py data/runs/run1
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import torch

import common as C
from train import hf_split, load_stream, make_model

THRESHOLDS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95]
FINE = [round(x, 3) for x in list(np.arange(0.05, 0.95, 0.05)) + [0.95, 0.97, 0.98, 0.99, 0.995, 0.998, 0.999]]
REAL_NEG = ("hf_validation_heldout", "eval_music_mix", "eval_tv", "eval_music")
COOLDOWN = 19            # frames (1.5 s, the app's cooldown_s) between two triggers
POS_CONDS = ["clean", "music5", "music0", "music-3", "reverb"]


class Ensemble(torch.nn.Module):
    """Average of several trained models' probabilities (exported as one ONNX graph)."""

    def __init__(self, members):
        super().__init__()
        self.members = torch.nn.ModuleList(members)

    def forward(self, x):
        return torch.stack([m(x) for m in self.members]).mean(0)


def load_model(run: Path):
    run = Path(run)
    if (run / "members.json").exists():
        return Ensemble([load_model(C.DATA / "runs" / r) for r in json.loads((run / "members.json").read_text())]).eval()
    info = json.loads((run / "train_info.json").read_text())
    m = make_model(info.get("arch", "dnn"), info["hidden"], info["blocks"], 0.0)
    m.load_state_dict(torch.load(run / "model.pt"))
    return m.eval()


@torch.no_grad()
def score_windows(m, arr: np.ndarray, starts: np.ndarray, bs: int = 8192) -> np.ndarray:
    out = []
    for i in range(0, len(starts), bs):
        s = starts[i:i + bs]
        x = torch.from_numpy(arr[s[:, None] + np.arange(16)[None, :]].astype(np.float32))
        out.append(m(x).squeeze(1).numpy())
    return np.concatenate(out) if out else np.zeros(0)


@torch.no_grad()
def clip_max(m, feats: np.ndarray) -> np.ndarray:
    """Max score over all 16-frame windows of each eval clip (= streaming detection)."""
    n, t, _ = feats.shape
    idx = np.arange(t - 16 + 1)[:, None] + np.arange(16)[None, :]
    x = torch.from_numpy(feats[:, idx].reshape(-1, 16, 96).astype(np.float32))
    return m(x).reshape(n, -1).max(dim=1).values.numpy()


def stream_scores(m, arr, bounds):
    """Per-segment arrays of frame scores."""
    res = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        if b - a >= 16:
            res.append(score_windows(m, arr, np.arange(a, b - 15)))
    return res


def count_triggers(seg_scores, thr):
    n = 0
    for s in seg_scores:
        last = -10 ** 9
        for t in np.where(s >= thr)[0]:
            if t - last >= COOLDOWN:
                n += 1
                last = t
    return n


def evaluate_run(run: Path, verbose=True) -> dict:
    run = Path(run)
    m = load_model(run)
    res = {"thresholds": THRESHOLDS, "recall": {}, "fa_per_hour": {}, "conf_fa_rate": {}, "hours": {}}
    for cond in POS_CONDS:
        f = C.FEAT / f"pos_eval_{cond}.npy"
        if f.exists():
            mx = clip_max(m, np.load(f))
            res["recall"][cond] = [float((mx >= t).mean()) for t in THRESHOLDS]
            res.setdefault("recall_fine", {})[cond] = [float((mx >= t).mean()) for t in FINE]
            res.setdefault("n_pos_eval", len(mx))
            if cond in ("clean", "music5"):   # which spellings / voices it misses at 0.5
                meta = json.loads((C.CACHE / "tts_pos_heldout_meta.json").read_text(encoding="utf-8"))
                for key in ("text", "voice"):
                    tot, hit = {}, {}
                    for s_, r in zip(mx, meta):
                        tot[r[key]] = tot.get(r[key], 0) + 1
                        hit[r[key]] = hit.get(r[key], 0) + int(s_ >= 0.5)
                    res.setdefault("recall_by", {})[f"{cond}_{key}"] = sorted(
                        ((k, round(hit[k] / tot[k], 3), tot[k]) for k in tot), key=lambda t: t[1])
    conf_meta = json.loads((C.CACHE / "tts_conf_heldout_meta.json").read_text(encoding="utf-8"))
    for cond in ["clean", "music5"]:
        f = C.FEAT / f"conf_eval_{cond}.npy"
        if f.exists():
            mx = clip_max(m, np.load(f))
            res["conf_fa_rate"][cond] = [float((mx >= t).mean()) for t in THRESHOLDS]
            res.setdefault("n_conf_eval", len(mx))
            if cond == "clean":   # which phrases fool it at 0.5
                bad = {}
                for s, r in zip(mx, conf_meta):
                    if s >= 0.5:
                        bad[r["text"]] = bad.get(r["text"], 0) + 1
                res["conf_offenders_at_0.5"] = sorted(bad.items(), key=lambda kv: -kv[1])[:15]
    streams = {}
    _, (hf, hb) = hf_split()
    streams["hf_validation_heldout"] = (hf, hb)
    for name in ["eval_music", "eval_music_mix", "eval_tv", "eval_speech", "eval_speech_music"]:
        if (C.FEAT / f"{name}.npy").exists():
            streams[name] = load_stream(name)
    for name, (arr, b) in streams.items():
        segs = stream_scores(m, arr, b)
        hours = sum(len(s) for s in segs) * 0.08 / 3600
        res["hours"][name] = hours
        res["fa_per_hour"][name] = [count_triggers(segs, t) / hours for t in THRESHOLDS]
        res.setdefault("fa_fine", {})[name] = [count_triggers(segs, t) / hours for t in FINE]
        res.setdefault("max_score", {})[name] = float(max(s.max() for s in segs))
    res["fine_thresholds"] = FINE
    res["operating_points"] = operating_points(res)
    (run / "metrics.json").write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
    if verbose:
        print(table(res))
        for op in res["operating_points"]:
            print(op)
    return res


def operating_points(res, targets=(0.5, 1.0, 2.0, 3.0)):
    """Lowest threshold whose false accepts/hour on real-world held-out negatives (HF validation,
    TV, music; time-weighted) is <= target, and the recall there."""
    names = [n for n in REAL_NEG if n in res.get("fa_fine", {})]
    hrs = sum(res["hours"][n] for n in names)
    out = []
    for tgt in targets:
        for i, t in enumerate(FINE):
            fa = sum(res["fa_fine"][n][i] * res["hours"][n] for n in names) / hrs
            if fa <= tgt:
                out.append({"target_fa_h": tgt, "threshold": t, "fa_h": round(fa, 2),
                            **{f"recall_{k}": round(v[i], 3) for k, v in res["recall_fine"].items()}})
                break
    return out


def table(res) -> str:
    th = res["thresholds"]
    lines = ["| metric | " + " | ".join(f"{t:g}" for t in th) + " |", "|---|" + "---|" * len(th)]
    for k, v in res["recall"].items():
        lines.append(f"| recall {k} | " + " | ".join(f"{x * 100:.1f}%" for x in v) + " |")
    for k, v in res["conf_fa_rate"].items():
        lines.append(f"| confusable clips firing ({k}) | " + " | ".join(f"{x * 100:.1f}%" for x in v) + " |")
    for k, v in res["fa_per_hour"].items():
        lines.append(f"| FA/h {k} ({res['hours'][k]:.2f} h) | " + " | ".join(f"{x:.2f}" for x in v) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    evaluate_run(Path(sys.argv[1]))


def baseline_onnx(onnx_path, names=("hf_validation_heldout", "eval_music", "eval_music_mix", "eval_tv")):
    """False accepts/hour of another openWakeWord ONNX model (e.g. the built-in alexa_v0.1) on the
    same held-out negative streams, for reference."""
    import onnxruntime as ort
    s = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    inp = s.get_inputs()[0].name
    out = {}
    for name in names:
        if name == "hf_validation_heldout":
            _, (arr, b) = hf_split()
        elif (C.FEAT / f"{name}.npy").exists():
            arr, b = load_stream(name)
        else:
            continue
        segs = []
        for a, e in zip(b[:-1], b[1:]):
            if e - a >= 16:
                segs.append(np.array([s.run(None, {inp: arr[i:i + 16][None].astype(np.float32)})[0][0, 0]
                                      for i in range(a, e - 15)]))
        hours = sum(len(x) for x in segs) * 0.08 / 3600
        out[name] = {"hours": hours, "fa_per_hour": {t: count_triggers(segs, t) / hours for t in THRESHOLDS}}
        print(name, f"{hours:.2f} h", {t: round(v, 2) for t, v in out[name]["fa_per_hour"].items()}, flush=True)
    return out
