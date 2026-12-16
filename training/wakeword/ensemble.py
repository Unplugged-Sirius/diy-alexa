"""Average several trained runs into one ONNX model (what models/stg.onnx is), evaluate it and
optionally install it.

    python ensemble.py ens_f1_r3a f1_h128 r3a_w10            # -> data/runs/ens_f1_r3a/stg.onnx + metrics
    python ensemble.py ens_f1_r3a f1_h128 r3a_w10 --install  # also copy to d:/diy-alexa/models/stg.onnx

The exported graph takes the same [1, 16, 96] input and returns the mean of the members'
probabilities as [1, 1], so it is a drop-in openWakeWord model.
"""
from __future__ import annotations

import argparse
import json
import shutil

import evaluate
from train import RUNS, export_onnx

MODELS = r"d:\diy-alexa\models\stg.onnx"

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("members", nargs="+")
    ap.add_argument("--install", action="store_true")
    a = ap.parse_args()
    run = RUNS / a.name
    run.mkdir(parents=True, exist_ok=True)
    (run / "members.json").write_text(json.dumps(a.members))
    m = evaluate.load_model(run)
    export_onnx(m, run / "stg.onnx")
    evaluate.evaluate_run(run)
    if a.install:
        shutil.copy(run / "stg.onnx", MODELS)
        print("installed", MODELS)
