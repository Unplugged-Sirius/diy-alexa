
"""'Alexa' wake word via openWakeWord (runs locally, ONNX backend)."""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

log = logging.getLogger("wakeword")


def skip_training_imports():
    """openwakeword's __init__ imports its *training* helper, which pulls in scipy + scikit-learn (~60 MB,
    seconds to import on a Pi 3B). Detection never uses it, so stand a stub in for that one module."""
    import sys
    import types
    name = "openwakeword.custom_verifier_model"
    if name not in sys.modules:
        stub = types.ModuleType(name)

        def train_custom_verifier(*args, **kwargs):
            raise RuntimeError("diy-alexa only detects wake words; train with the scripts in training/")

        stub.train_custom_verifier = train_custom_verifier
        sys.modules[name] = stub


def download_feature_models():
    """The shared melspectrogram + embedding models (scripts/setup_pi.sh runs this once)."""
    skip_training_imports()
    from openwakeword.utils import download_models
    download_models(["__features_only__"])  # an empty list would fetch EVERY built-in wake word


class WakeWord:
    def __init__(self, model: str = "alexa"):
        skip_training_imports()
        from openwakeword.model import Model
        from openwakeword.utils import download_models

        # "alexa", a path to a custom .onnx, or several separated by commas ("alexa,hey_jarvis")
        from .config import ROOT
        models = [m.strip() for m in str(model).split(",") if m.strip()]
        # custom models given relative to the project folder work from any working directory
        models = [str(ROOT / m) if m.endswith(".onnx") and not Path(m).is_absolute() else m for m in models]
        builtin = [m for m in models if not (m.endswith(".onnx") or Path(m).exists())]
        try:
            # fetches the shared feature models + the named wake word models on first run
            # (an empty list would download EVERY built-in model - a name matching none fetches only the
            # shared feature models)
            download_models(builtin or ["__features_only__"])
        except Exception as e:
            log.warning("Model download step failed (%s) - trying with whatever is cached", e)
        self.model = Model(wakeword_models=models, inference_framework="onnx")
        # spoken names, e.g. "alexa", "stg" - so the assistant never triggers on itself saying them
        self.names = [k.lower().split("_v")[0].replace("_", " ") for k in self.model.models]
        log.info("Wake word model loaded: %s", list(self.model.models.keys()))

    def score(self, frame: np.ndarray) -> float:
        scores = self.model.predict(frame)
        return float(max(scores.values())) if scores else 0.0

    def reset(self):
        """Clear internal buffers so audio from before (e.g. our own voice) can't trigger it."""
        try:
            self.model.reset()
        except Exception:
            pass
