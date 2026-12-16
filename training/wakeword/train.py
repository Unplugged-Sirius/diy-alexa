"""Train the STG wake-word classifier on openWakeWord features and export it to ONNX.

Model: openWakeWord's own "dnn" architecture (Flatten -> Linear -> LayerNorm -> ReLU -> [Linear ->
LayerNorm -> ReLU] -> Linear -> Sigmoid) over [16, 96] embedding frames, so it drops into
openwakeword.model.Model like the built-in models: input float32 [1, 16, 96], output [1, 1].

Each step draws a batch from: augmented positives, augmented confusable phrases, music streams,
speech/TV streams and openWakeWord's precomputed validation features (train part, see hf_split()).

    python train.py                          # -> data/runs/<name>/stg.onnx (+ metrics), see --help
    python train.py --name h96 --hidden 96
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import torch
from torch import nn

import common as C

RUNS = C.DATA / "runs"


# ------------------------------------------------------------------ data
def hf_split(block: int = 7500):
    """openWakeWord validation_set_features.npy (~10.7 h, one 96-d frame per 80 ms) split into
    10-minute blocks: every 3rd block is held out for false-accept evaluation (~3.6 h)."""
    x = np.load(C.HF_VAL, mmap_mode="r")
    n = x.shape[0]
    blocks = [(a, min(n, a + block)) for a in range(0, n, block)]
    train = [b for i, b in enumerate(blocks) if i % 3 != 2]
    held = [b for i, b in enumerate(blocks) if i % 3 == 2]

    def cat(bs):
        arr = np.concatenate([np.asarray(x[a:b]) for a, b in bs]).astype(np.float16)
        bounds = np.concatenate([[0], np.cumsum([b - a for a, b in bs])]).astype(np.int64)
        return arr, bounds
    return cat(train), cat(held)


def window_starts(bounds: np.ndarray, n: int = C.N_FRAMES, step: int = 1) -> np.ndarray:
    """Start indices of n-frame windows that stay inside one segment."""
    out = [np.arange(a, b - n + 1, step) for a, b in zip(bounds[:-1], bounds[1:]) if b - a >= n]
    return np.concatenate(out).astype(np.int64) if out else np.zeros(0, np.int64)


def load_stream(name):
    return np.load(C.FEAT / f"{name}.npy"), np.load(C.FEAT / f"{name}_bounds.npy")


class Sampler:
    def __init__(self, seed=0):
        self.rng = np.random.default_rng(seed)
        pos = [np.load(C.FEAT / "pos_train.npy")]
        up = C.FEAT / "user_pos_train.npy"
        self.user = np.load(up) if up.exists() else np.zeros((0, 16, 96), np.float16)
        pm = C.FEAT / "pos_train_music.npy"
        if pm.exists():
            pos.append(np.load(pm))
        self.pos = np.concatenate(pos) if len(pos) > 1 else pos[0]
        self.conf = np.load(C.FEAT / "conf_train.npy")
        self.streams = {}
        for name in ["neg_music_train", "neg_speech_train", "neg_longform_train"]:
            if (C.FEAT / f"{name}.npy").exists():
                arr, b = load_stream(name)
                self.streams[name] = (arr, window_starts(b))
        (hf, hb), _ = hf_split()
        self.streams["hf"] = (hf, window_starts(hb))
        print("positives", self.pos.shape, "user", self.user.shape, "confusable", self.conf.shape,
              {k: (v[0].shape[0], len(v[1])) for k, v in self.streams.items()}, flush=True)

    def windows(self, name, k):
        arr, starts = self.streams[name]
        s = starts[self.rng.integers(len(starts), size=k)]
        return arr[s[:, None] + np.arange(C.N_FRAMES)[None, :]]

    @torch.no_grad()
    def mine(self, model, keep=30000, stride=2, bs=4096):
        """Score (a strided subset of) every negative window and keep the highest-scoring ones as a
        hard-negative pool, sampled in every batch (hard negative mining)."""
        model.eval()
        cand_scores, cand_ref = [], []
        for name, (arr, starts) in self.streams.items():
            st = starts[self.rng.integers(stride):: stride]
            for i in range(0, len(st), bs):
                ss = st[i:i + bs]
                x = torch.from_numpy(arr[ss[:, None] + np.arange(C.N_FRAMES)[None, :]].astype(np.float32))
                cand_scores.append(model.logits(x).squeeze(1).numpy())
                cand_ref.append(np.stack([np.full(len(ss), list(self.streams).index(name)), ss], 1))
        for i in range(0, len(self.conf), bs):
            x = torch.from_numpy(self.conf[i:i + bs].astype(np.float32))
            cand_scores.append(model.logits(x).squeeze(1).numpy())
            cand_ref.append(np.stack([np.full(len(x), -1), np.arange(i, i + len(x))], 1))
        sc = np.concatenate(cand_scores)
        ref = np.concatenate(cand_ref)
        top = np.argsort(-sc)[:keep]
        names = list(self.streams)
        hard = []
        for k, j in ref[top]:
            if k < 0:
                hard.append(self.conf[j])
            else:
                arr = self.streams[names[k]][0]
                hard.append(arr[j:j + C.N_FRAMES])
        self.hard = np.stack(hard)
        model.train()
        p = 1 / (1 + np.exp(-sc[top]))
        return dict(n=len(top), p_min=float(p.min()), p_median=float(np.median(p)),
                    frac_conf=float((ref[top][:, 0] < 0).mean()))

    def batch(self, n_pos, n_conf, n_music, n_speech, n_hf, n_hard=0, n_long=0):
        parts, labels = [], []
        if len(self.user) and n_pos >= 8:      # the user's own voice: 1/4 of the positives
            k = n_pos // 4
            parts.append(self.user[self.rng.integers(len(self.user), size=k)])
            n_pos -= k
        parts.append(self.pos[self.rng.integers(len(self.pos), size=n_pos)])
        npos = sum(len(p) for p in parts)
        parts.append(self.conf[self.rng.integers(len(self.conf), size=n_conf)])
        parts.append(self.windows("neg_music_train", n_music))
        parts.append(self.windows("neg_speech_train", n_speech))
        parts.append(self.windows("hf", n_hf))
        if n_long and "neg_longform_train" in self.streams:
            parts.append(self.windows("neg_longform_train", n_long))
        if n_hard and getattr(self, "hard", None) is not None:
            parts.append(self.hard[self.rng.integers(len(self.hard), size=n_hard)])
        x = np.concatenate(parts).astype(np.float32)
        y = np.zeros(len(x), np.float32)
        y[:npos] = 1
        return torch.from_numpy(x), torch.from_numpy(y)


# ------------------------------------------------------------------ model
class FCNBlock(nn.Module):
    def __init__(self, dim, dropout):
        super().__init__()
        self.fcn_layer = nn.Linear(dim, dim)
        self.layer_norm = nn.LayerNorm(dim)
        self.relu = nn.ReLU()
        self.drop = nn.Dropout(dropout)

    def forward(self, x):
        return self.drop(self.relu(self.layer_norm(self.fcn_layer(x))))


class Net(nn.Module):
    """openwakeword.train.Model(model_type="dnn") layout, plus dropout (a no-op after export)."""

    def __init__(self, input_shape=(16, 96), hidden=128, n_blocks=1, dropout=0.2):
        super().__init__()
        self.flatten = nn.Flatten()
        self.layer1 = nn.Linear(input_shape[0] * input_shape[1], hidden)
        self.layernorm1 = nn.LayerNorm(hidden)
        self.relu1 = nn.ReLU()
        self.drop1 = nn.Dropout(dropout)
        self.blocks = nn.ModuleList([FCNBlock(hidden, dropout) for _ in range(n_blocks)])
        self.last_layer = nn.Linear(hidden, 1)
        self.last_act = nn.Sigmoid()

    def logits(self, x):
        x = self.drop1(self.relu1(self.layernorm1(self.layer1(self.flatten(x)))))
        for b in self.blocks:
            x = b(x)
        return self.last_layer(x)

    def forward(self, x):
        return self.last_act(self.logits(x))


class ConvNet(nn.Module):
    """Small temporal conv alternative (~70k params): 2 conv layers over the 16 frames + MLP head."""

    def __init__(self, input_shape=(16, 96), hidden=64, n_blocks=1, dropout=0.2):
        super().__init__()
        c = hidden
        self.conv1 = nn.Conv1d(input_shape[1], c, 3)
        self.norm1 = nn.LayerNorm([c, input_shape[0] - 2])
        self.conv2 = nn.Conv1d(c, c, 3, dilation=2)
        self.norm2 = nn.LayerNorm([c, input_shape[0] - 6])
        self.drop = nn.Dropout(dropout)
        self.fc = nn.Linear(c * (input_shape[0] - 6), c)
        self.out = nn.Linear(c, 1)
        self.act = nn.Sigmoid()

    def logits(self, x):
        x = x.transpose(1, 2)
        x = torch.relu(self.norm1(self.conv1(x)))
        x = torch.relu(self.norm2(self.conv2(x)))
        x = self.drop(torch.relu(self.fc(self.drop(x.flatten(1)))))
        return self.out(x)

    def forward(self, x):
        return self.act(self.logits(x))


def make_model(arch, hidden, blocks, dropout):
    return (ConvNet if arch == "conv" else Net)(hidden=hidden, n_blocks=blocks, dropout=dropout)


def export_onnx(model: nn.Module, path: Path):
    model = model.cpu().eval()
    dummy = torch.rand(1, C.N_FRAMES, 96)
    kw = dict(input_names=["input"], output_names=["stg"], opset_version=13)
    try:
        torch.onnx.export(model, dummy, str(path), dynamo=False, **kw)
    except TypeError:
        torch.onnx.export(model, dummy, str(path), **kw)
    import onnxruntime as ort
    s = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    i, o = s.get_inputs()[0], s.get_outputs()[0]
    assert list(i.shape) == [1, 16, 96] and list(o.shape) == [1, 1], (i.shape, o.shape)
    ref = model(dummy).detach().numpy()
    got = s.run(None, {i.name: dummy.numpy()})[0]
    assert np.allclose(ref, got, atol=1e-5), (ref, got)
    return path


# ------------------------------------------------------------------ train
def train(args):
    torch.manual_seed(args.seed)
    run = RUNS / args.name
    run.mkdir(parents=True, exist_ok=True)
    S = Sampler(args.seed)
    model = make_model(args.arch, args.hidden, args.blocks, args.dropout)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.wd)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"params {n_params:,}", flush=True)
    teacher = None
    if args.teacher:            # distillation: match an (ensemble) teacher's probabilities
        import evaluate
        teacher = evaluate.load_model(RUNS / args.teacher)
    ema = torch.optim.swa_utils.AveragedModel(model, multi_avg_fn=torch.optim.swa_utils.get_ema_multi_avg_fn(0.999))
    t0 = time.time()
    warm = args.steps // 10
    hist = []
    for step in range(args.steps):
        lr = args.lr * (step / warm if step < warm else 0.5 * (1 + np.cos(np.pi * (step - warm) / (args.steps - warm))))
        for g in opt.param_groups:
            g["lr"] = lr
        if args.mine_every and step >= warm and (step - warm) % args.mine_every == 0:
            st = S.mine(model)
            print(f"  mined hard negatives: {st}", flush=True)
        x, y = S.batch(args.n_pos, args.n_conf, args.n_music, args.n_speech, args.n_hf, args.n_hard, args.n_long)
        if args.feat_noise > 0:
            x = x + torch.randn_like(x) * args.feat_noise
        model.train()
        logit = model.logits(x).squeeze(1)
        # negative weight ramps up over training (openWakeWord does the same, more aggressively)
        wneg = 1 + (args.max_neg_weight - 1) * min(1.0, step / (0.6 * args.steps))
        w = torch.where(y > 0, torch.ones_like(y), torch.full_like(y, wneg))
        target = y * (1 - args.smooth) + args.smooth / 2
        if teacher is not None:
            with torch.no_grad():
                target = (1 - args.kd_label) * teacher(x).squeeze(1) + args.kd_label * y
        loss_el = nn.functional.binary_cross_entropy_with_logits(logit, target, reduction="none")
        # hard example mining: ignore easy examples (like openwakeword's p>=0.001 / p<0.999 filter)
        with torch.no_grad():
            p = torch.sigmoid(logit)
            keep = ((y > 0) & (p < 0.999)) | ((y == 0) & (p >= 0.001))
        loss = (loss_el * w * keep).sum() / (w * keep).sum().clamp(min=1.0)
        opt.zero_grad()
        loss.backward()
        nn.utils.clip_grad_norm_(model.parameters(), 5.0)
        opt.step()
        ema.update_parameters(model)
        if step % 500 == 0 or step == args.steps - 1:
            with torch.no_grad():
                pp = p[y > 0]
                pn = p[y == 0]
                rec = (pp >= 0.5).float().mean().item()
                fpr = (pn >= 0.5).float().mean().item()
            hist.append(dict(step=step, loss=loss.item(), lr=lr, wneg=wneg, recall=rec, fpr=fpr))
            print(f"step {step:6d} loss {loss.item():.4f} lr {lr:.2e} wneg {wneg:.1f} "
                  f"batch recall {rec:.3f} batch fpr {fpr:.4f}  {time.time() - t0:.0f}s", flush=True)
    final = ema.module
    final.eval()
    torch.save(final.state_dict(), run / "model.pt")
    export_onnx(final, run / "stg.onnx")
    info = dict(vars(args), params=n_params, train_seconds=time.time() - t0, history=hist)
    (run / "train_info.json").write_text(json.dumps(info, indent=1))
    print(f"exported {run / 'stg.onnx'} ({(run / 'stg.onnx').stat().st_size / 1024:.0f} KB) "
          f"in {time.time() - t0:.0f}s", flush=True)
    return run


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="run1")
    ap.add_argument("--arch", default="dnn", choices=["dnn", "conv"])
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--blocks", type=int, default=1)
    ap.add_argument("--dropout", type=float, default=0.2)
    ap.add_argument("--steps", type=int, default=12000)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--wd", type=float, default=1e-2)
    ap.add_argument("--max_neg_weight", type=float, default=20.0)
    ap.add_argument("--smooth", type=float, default=0.0)
    ap.add_argument("--feat_noise", type=float, default=0.0)
    ap.add_argument("--n_pos", type=int, default=256)
    ap.add_argument("--n_conf", type=int, default=256)
    ap.add_argument("--n_music", type=int, default=256)
    ap.add_argument("--n_speech", type=int, default=256)
    ap.add_argument("--n_hf", type=int, default=512)
    ap.add_argument("--n_hard", type=int, default=512)
    ap.add_argument("--n_long", type=int, default=512)
    ap.add_argument("--mine_every", type=int, default=1500)
    ap.add_argument("--teacher", default="", help="run name of a teacher (e.g. an ensemble) to distill")
    ap.add_argument("--kd_label", type=float, default=0.1, help="weight of the true label in distillation targets")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--no_eval", action="store_true")
    args = ap.parse_args()
    torch.set_num_threads(args.threads)
    run = train(args)
    if not args.no_eval:
        import evaluate
        evaluate.evaluate_run(run)


if __name__ == "__main__":
    main()
