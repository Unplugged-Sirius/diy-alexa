"""Download background music (audio only) for wake-word augmentation.

Personal-use training data: songs are fetched with yt-dlp (ytsearch), decoded with ffmpeg
to 16 kHz mono WAV and stored under data/music/{train,heldout}/. Held-out songs are only
ever used for evaluation, never for training.

    python download_music.py            # downloads whatever is missing
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "data" / "music"

# (query, split). Mostly Bollywood / Indian pop with vocals, plus some English pop.
SONGS = [
    ("Kesariya Brahmastra Arijit Singh audio", "train"),
    ("Tum Hi Ho Aashiqui 2 audio", "train"),
    ("Chaleya Jawan audio song", "train"),
    ("Raataan Lambiyan Shershaah audio", "train"),
    ("Apna Bana Le Bhediya audio", "train"),
    ("Jhoome Jo Pathaan audio song", "train"),
    ("Kala Chashma Baar Baar Dekho audio", "train"),
    ("Naatu Naatu RRR Telugu audio", "train"),
    ("Srivalli Pushpa Hindi audio", "train"),
    ("Pasoori Coke Studio audio", "train"),
    ("Arabic Kuthu Beast audio song", "train"),
    ("Shape of You Ed Sheeran audio", "train"),
    ("Blinding Lights The Weeknd audio", "train"),
    ("Levitating Dua Lipa audio", "train"),
    # held out: evaluation only
    ("Tere Vaaste Zara Hatke Zara Bachke audio", "heldout"),
    ("Heeriye Arijit Singh Jasleen Royal audio", "heldout"),
    ("Kun Faya Kun Rockstar audio", "heldout"),
    ("Believer Imagine Dragons audio", "heldout"),
    ("As It Was Harry Styles audio", "heldout"),
]

# Prefer the yt-dlp next to this interpreter (the app's .venv has a recent one plus deno for
# YouTube's JS challenges); a stale system-wide yt-dlp gets HTTP 403s.
_BIN = Path(sys.executable).parent
YTDLP = str(_BIN / "yt-dlp.exe") if (_BIN / "yt-dlp.exe").exists() else (shutil.which("yt-dlp") or "yt-dlp")
os.environ["PATH"] = str(_BIN) + os.pathsep + os.environ.get("PATH", "")


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:40]


def fetch(query: str, split: str) -> str:
    d = OUT / split
    d.mkdir(parents=True, exist_ok=True)
    wav = d / f"{slug(query)}.wav"
    if wav.exists():
        return f"exists {wav.name}"
    raw_dir = OUT / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    tmpl = str(raw_dir / f"{slug(query)}.%(ext)s")
    cmd = [YTDLP, f"ytsearch1:{query}", "-f", "bestaudio/best", "--no-playlist", "--match-filter",
           "duration < 600", "-o", tmpl, "--quiet", "--no-warnings"]
    subprocess.run(cmd, check=True, timeout=600)
    src = next(p for p in raw_dir.glob(f"{slug(query)}.*") if p.suffix != ".part")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", "16000",
                    "-sample_fmt", "s16", str(wav)], check=True)
    src.unlink(missing_ok=True)
    return f"ok {wav.name}"


def main():
    with ThreadPoolExecutor(4) as ex:
        futs = {ex.submit(fetch, q, s): q for q, s in SONGS}
        for f, q in futs.items():
            try:
                print(f.result(), flush=True)
            except Exception as e:  # keep going; a missing song or two is fine
                print(f"FAILED {q}: {e}", flush=True)


if __name__ == "__main__":
    main()
