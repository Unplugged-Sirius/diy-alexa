"""Print markdown tables for a run (metrics.json from evaluate.py, stream_check.json from
stream_check.py run --out). Used to fill in REPORT.md.

    python report.py data/runs/run1 [threshold] [music_threshold]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

NAMES = {
    "clean": "held-out voices, clean",
    "music5": "held-out voices + held-out music, +5 dB SNR",
    "music0": "held-out voices + held-out music, 0 dB SNR",
    "music-3": "held-out voices + held-out music, -3 dB SNR",
    "reverb": "held-out voices, reverb (held-out synthetic RIRs)",
    "hf_validation_heldout": "openWakeWord HF validation features (held-out 1/3)",
    "eval_music": "held-out songs (through small-speaker sim + room)",
    "eval_music_mix": "held-out 90s Bollywood jukebox (through speaker + room)",
    "eval_tv": "held-out TV show / podcast audio (Hindi + English)",
    "eval_speech": "held-out voices: conversation + confusable phrases",
    "eval_speech_music": "same conversation + held-out music at +5 dB",
}


def main(run, thr=0.5, thr_music=None):
    run = Path(run)
    m = json.loads((run / "metrics.json").read_text(encoding="utf-8"))
    ths = m["thresholds"]
    if "fine_thresholds" in m:          # finer grid (0.05 steps) when available
        ths = m["fine_thresholds"]
        m["recall"], m["fa_per_hour"] = m["recall_fine"], m["fa_fine"]
        m["conf_fa_rate"] = {}
    cols = [t for t in (thr, thr_music) if t is not None]
    idx = [min(range(len(ths)), key=lambda i: abs(ths[i] - t)) for t in cols]
    head = " | ".join(f"@ {ths[i]:g}" for i in idx)
    print(f"| recall (n={m.get('n_pos_eval')}) | {head} |\n|---|" + "---|" * len(idx))
    for k, v in m["recall"].items():
        print(f"| {NAMES.get(k, k)} | " + " | ".join(f"{v[i] * 100:.1f}%" for i in idx) + " |")
    print(f"\n| false accepts | hours | {head} |\n|---|---|" + "---|" * len(idx))
    for k, v in m["fa_per_hour"].items():
        print(f"| {NAMES.get(k, k)} | {m['hours'][k]:.2f} | " + " | ".join(f"{v[i]:.2f} /h" for i in idx) + " |")
    for k, v in m["conf_fa_rate"].items():
        print(f"| confusable phrases, held-out voices ({k}; n={m.get('n_conf_eval')}) | - | "
              + " | ".join(f"{v[i] * 100:.1f}% of clips" for i in idx) + " |")
    sc = run / "stream_check.json"
    if sc.exists():
        rows = json.loads(sc.read_text())
        print("\n| file | length | wake words | detected | median peak | min peak | false triggers | max score elsewhere | ms/frame |\n|---|---|---|---|---|---|---|---|---|")
        for r in rows:
            print(f"| {r['file']} | {r['seconds']} s | {r.get('words', 0)} | {r.get('detected', '-')} | "
                  f"{r.get('median_peak', '-')} | {r.get('min_peak', '-')} | {r['false_triggers']} | "
                  f"{r['max_score_outside_words']} | {r['ms_per_frame']} |")


if __name__ == "__main__":
    a = sys.argv[1:]
    main(a[0], float(a[1]) if len(a) > 1 else 0.5, float(a[2]) if len(a) > 2 else None)
