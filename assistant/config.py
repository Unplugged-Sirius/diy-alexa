"""Loads config.toml + .env into attribute-style objects (cfg.llm.model, ...)."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

ROOT = Path(__file__).resolve().parent.parent


def _ns(d):
    if isinstance(d, dict):
        return SimpleNamespace(**{k: _ns(v) for k, v in d.items()})
    return d


def load_env(path: Path) -> None:
    """Tiny .env reader (KEY=VALUE lines). Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if val and not val.endswith("..."):  # skip blanks and placeholders like gsk_...
            os.environ.setdefault(key, val)


def load(path: str | Path | None = None):
    path = Path(path) if path else ROOT / "config.toml"
    load_env(ROOT / ".env")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    cfg = _ns(data)
    cfg.root = ROOT
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "logs").mkdir(exist_ok=True)
    return cfg
