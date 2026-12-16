# "STG" wake word: training pipeline

Trains `models/stg.onnx`, a tiny openWakeWord classifier for the wake word **"STG"** (S-T-G said
quickly, Indian-English style: "es-tee-jee", "yes-tee-jee", "yestege", optionally "hey S T G").
It plugs into the standard openWakeWord pipeline like the built-in `alexa` model:
input float32 `[1, 16, 96]` (16 frames of the shared `embedding_model.onnx` features),
output `[1, 1]` probability.

```python
from openwakeword.model import Model
m = Model(wakeword_models=[r"d:\diy-alexa\models\stg.onnx"], inference_framework="onnx")
score = m.predict(frame_1280_int16)["stg"]
```

Results, thresholds and caveats are in [REPORT.md](REPORT.md).

## Layout

| file | what it does |
|---|---|
| `texts.py` | positive spellings, confusable phrases, English / Hindi / Hinglish sentences |
| `gen_tts.py` | edge-tts clips for every text x ~62 voices (English locales + 9 Indian languages), random rate/pitch; 12 voices held out for evaluation |
| `download_music.py` | 19 songs via yt-dlp (14 train, 5 held out for evaluation only) |
| `download_longform.py` | ~20 h of long-form real-world audio via yt-dlp: Hindi/English TV, podcasts, news, cartoons, cricket, and Bollywood/Punjabi/Tamil/Telugu/Bengali/English jukeboxes (negatives; 3 items held out for evaluation) |
| `common.py` | audio I/O, synthetic room impulse responses, mic EQ, small-speaker simulation, noise, openWakeWord feature extraction |
| `make_features.py` | augmentation (music at -5..+15 dB SNR, babble, TV, noise, reverb, speed, EQ, gain) and features, using `openwakeword.utils.AudioFeatures.embed_clips` exactly like `openwakeword/train.py` (2 s clips, word ending 0-250 ms before the end -> 16 frames) |
| `train.py` | trains openWakeWord's `dnn` model (+dropout, hard-negative mining, optional distillation) and exports ONNX |
| `ensemble.py` | averages trained runs into one ONNX graph (the shipped model = 2 DNNs averaged) |
| `baseline_alexa.py` | the built-in `alexa` model on the same held-out voices / music, for comparison |
| `report.py` | markdown tables for REPORT.md |
| `evaluate.py` | recall / false accepts on held-out voices, songs, RIRs and openWakeWord's HF validation features |
| `stream_check.py` | end-to-end check: WAVs -> 1280-sample frames -> `openwakeword.model.Model.predict` with the exported ONNX |

Everything bulky lives in `data/` (gitignored): TTS clips, songs, the HF features, packed audio,
features and training runs.

## Retrain from scratch

Use the training venv (`d:\diy-alexa\.venv-train`: torch CPU, scipy, onnx, onnxruntime,
edge-tts, miniaudio, openwakeword 0.6.0 `--no-deps`, scikit-learn). Keep the app's `.venv` light.

```powershell
cd d:\diy-alexa\training\wakeword
$py = "d:\diy-alexa\.venv-train\Scripts\python.exe"
$env:PIP_CACHE_DIR = "d:\diy-alexa\training\wakeword\data\pipcache"   # C: is nearly full

# one-time setup of the training venv (if it doesn't exist)
#   python -m venv d:\diy-alexa\.venv-train
#   & $py -m pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
#   & $py -m pip install --no-cache-dir numpy scipy onnx onnxruntime tqdm requests edge-tts miniaudio scikit-learn
#   & $py -m pip install --no-cache-dir --no-deps openwakeword==0.6.0
#   copy the feature models (melspectrogram.onnx, embedding_model.onnx) from
#   d:\diy-alexa\.venv\Lib\site-packages\openwakeword\resources\models\ to the same folder in .venv-train

# 1. data (resumable; ~45 min for TTS at 8 requests in flight)
& $py gen_tts.py
& d:\diy-alexa\.venv\Scripts\python.exe download_music.py      # the app venv has a current yt-dlp + deno
& d:\diy-alexa\.venv\Scripts\python.exe download_longform.py
curl.exe -L -o data\hf\validation_set_features.npy https://huggingface.co/datasets/davidscripka/openwakeword_features/resolve/main/validation_set_features.npy

# 2. augmentation + features (~25 min on 4 workers; each worker needs ~2 GB, so don't go higher on 16 GB RAM)
& $py make_features.py --repack --force --workers 4

# 3. train two members (+ evaluation each, ~12 min each on CPU), average them into one ONNX, install
& $py train.py --name f1_h128 --steps 12000 --dropout 0.3 --max_neg_weight 15 --threads 10
& $py train.py --name r3a_w10 --steps 10000 --dropout 0.3 --max_neg_weight 10 --threads 10
& $py ensemble.py ens_f1_r3a f1_h128 r3a_w10 --install          # -> d:\diy-alexa\models\stg.onnx
& $py report.py datauns\ens_f1_r3a 0.55                       # markdown tables for REPORT.md
#   (r3a_w10 was trained before pos_train_music.npy existed; to reproduce it exactly, move that file
#    aside while training it. Either way the ensemble of two differently-weighted members is what helps.)
# Run only one training at a time on 16 GB RAM (each needs ~2 GB).

# 4. end-to-end check through openwakeword.model.Model with the app's own venv
& $py stream_check.py build
& d:\diy-alexa\.venv\Scripts\python.exe stream_check.py run --model d:\diy-alexa\models\stg.onnx --threshold 0.5
```

## Adding your own recordings (recommended)

TTS voices are only an approximation of how you say "STG". Real recordings of the people who
will use the speaker help more than anything else.

1. Record clips into `d:\diy-alexa\data\wake_samples\*.wav` (16 kHz mono 16-bit; the dashboard
   will do this). One "STG" per file, 0.3-1.9 s after trimming silence (longer clips are skipped).
   Vary it: normal / fast / lazy, "yes-tee-jee", near and far from the mic, with and without music
   playing. 30-100 clips from each person is a good start.
2. Rebuild the positive features and retrain:

   ```powershell
   & $py make_features.py --only user_pos_train      # packs wake_samples and augments each clip 40x
   & $py train.py --name f1_mine --steps 12000 --dropout 0.3 --max_neg_weight 15 --threads 10
   & $py train.py --name r3a_mine --steps 10000 --dropout 0.3 --max_neg_weight 10 --threads 10
   & $py ensemble.py ens_mine f1_mine r3a_mine --install     # evaluates, exports, copies to models\stg.onnx
   & d:\diy-alexa\.venv\Scripts\python.exe stream_check.py run --model d:\diy-alexa\models\stg.onnx --threshold 0.55
   ```

   Note `make_features.py` needs the packed caches from a previous full run (`data/cache`), and
   `pack_all` re-reads `wake_samples` every time, so just re-run step 2 whenever new clips arrive.

   The recordings get the same augmentation as the TTS positives (music at -5..+15 dB, babble,
   noise, reverb, EQ, gain) and make up a quarter of every training batch's positives.
3. Recordings of things that wrongly woke it up can be added as negatives the same way: put them
   in a folder, add them as a `neg_conf`-style set (see `make_features.py`), retrain.

## Using it in the app

`config.toml` -> `[wakeword] model = "d:/diy-alexa/models/stg.onnx"`, `threshold = 0.55`
(see REPORT.md). Not changed here: that file is owned by the app. The model is ~1.7 MB (two
averaged 214k-parameter MLPs); the classifier adds ~0.1 ms per 80 ms frame on the laptop, i.e.
negligible next to openWakeWord's shared embedding model on a Pi 3B.
