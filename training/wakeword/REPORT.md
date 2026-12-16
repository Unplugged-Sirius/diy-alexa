# STG wake word: model report

**Model:** `models/stg.onnx` (1.72 MB), loaded with `openwakeword.model.Model(wakeword_models=["models/stg.onnx"], inference_framework="onnx")`.

- Score key `"stg"`. Input float32 [1,16,96], output [1,1]: the same interface as `alexa_v0.1.onnx`.
- Average of two openWakeWord-style DNN classifiers (214k parameters each), trained with different negative weights. The ensemble beat every single model.
- 0.11 ms per 80 ms frame for the classifier and ~3 ms for the whole wake pipeline on the laptop. Fine for a Pi 3B.
- Smaller alternative: `data/runs/f1_h128/stg.onnx` (839 KB, single model, use a threshold of ~0.8). It's clearly weaker.

## Thresholds

| situation | threshold |
|---|---|
| normal | **0.55** |
| while music plays | **0.5 – 0.55**, never lower |

False accepts on real held-out audio drop from 3.5/h to 1.9/h between 0.5 and 0.55. Going lower during music buys little recall and adds false wakes. If it wakes by itself, raise it to 0.7–0.8. If it misses you, try 0.5.

## Metrics (all held out: 12 unseen voices, 5 songs + a jukebox, TV, room impulse responses)

| Recall | STG @0.55 | alexa_v0.1 @0.5 (same test) |
|---|---|---|
| clean | **91.7%** | 93.8% |
| music, +5 dB SNR | **70.9%** | 46.9% |
| music, 0 dB SNR | **42.1%** | 18.8% |
| music, -3 dB SNR | 18.2% | 10.4% |
| reverb (RT60 0.15–0.9 s) | 77.2% | 90.6% |

| False accepts per hour | hours | STG @0.55 | alexa_v0.1 @0.5 |
|---|---|---|---|
| openWakeWord validation features | 3.49 | 2.86 | 3.15 |
| held-out songs (through a speaker + room) | 0.32 | 0 | 3.11 |
| 90s Bollywood jukebox | 1.02 | 0.98 | 2.95 |
| TV / talk show (Hindi + English) | 0.96 | 0 | 5.22 |
| **all, time-weighted** | 5.79 | **1.9** | 3.5 |

These music numbers are without echo cancellation. In the app, AEC and ducking-on-voice help a lot on top.

**Confusables** at 0.55: 3% fire in quiet. Nearly all of them are one consonant away from STG: "S P G" 7/12, "S D G" 7/12, "S C G" 4/12, "it's TG" 3/12. "yesterday", "estimate", "steady", "testing", "yes sir", GST/STD/OTP and Hindi sentences essentially never fire.

**Streaming check** (`stream_check.py`, frame-by-frame through `Model.predict`):
- 24/24 detected clean.
- 16/24 detected at +5 dB music.
- 11/24 detected at 0 dB music.
- 0 false triggers on 3 min of held-out songs.

## How it was trained

- **Positives:** 2,282 edge-tts clips from 50 voices:
  - English locales: en-IN/US/GB/AU/… .
  - Indian-language voices (hi/mr/bn/gu/kn/ml/ta/te/ur) saying "S T G", "STG", "es tee gee", "yes tee jee", "yestege" and "hey S T G" at varied rates and pitches.
- **Augmentation:** ×16 per clip:
  - music from 14 training songs (Bollywood/Punjabi/Tamil/Telugu/English, with vocals) at -5..+15 dB through a small-speaker simulation;
  - babble, TV and noise;
  - synthetic rooms, speed ±12%, mic EQ, level variation.
- **Negatives:**
  - 4,756 confusable phrases;
  - 4.2 h of synthetic English/Hindi/Hinglish conversation;
  - 2.6 h of the training songs;
  - 17.8 h of real TV, podcasts, news, cricket and jukeboxes;
  - 7 h of openWakeWord validation features;
  - hard-negative mining.
- **Training:** CPU torch, AdamW + cosine schedule, EMA. About 13 min per model. The whole pipeline took about 2 h, mostly waiting on throttled TTS.

## Caveats

- **Every positive is a synthetic voice.** Real voices may score differently. Recording 30–100 real "STG"s per person (`python -m assistant --record-wake 30`, some with music playing) and retraining (see README) is the most valuable next step.
- At loud music (0 dB) it catches ~4 in 10. Echo cancellation and ducking are what make music work in practice.
- Reverb recall (77%) is below the built-in model's.
- The false-accept rates come from only ~6 h of held-out audio, so small values have wide error bars. The thresholds were tuned on the same held-out sets.
