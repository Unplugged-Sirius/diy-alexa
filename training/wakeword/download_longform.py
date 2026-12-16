"""Download long-form real-world audio (TV shows, podcasts, news, song jukeboxes) as negatives.

openWakeWord's own models are trained against ~2000 h of general audio (ACAV100M); we can't use
that 17 GB file, so this adds a few hours of the kind of audio the speaker will actually hear:
Hindi/English TV, podcasts, news and long Bollywood/Indian/English music mixes.
Personal-use training data. Stored as raw 16 kHz mono int16 (data/longform/<split>/*.s16).

    python download_longform.py      # skips what's already there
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
OUT = HERE / "data" / "longform"

# (query, split, kind)
ITEMS = [
    ("Kapil Sharma show full episode", "train", "tv"),
    ("Hindi podcast full episode Ranveer Show", "train", "podcast"),
    ("Hindi news bulletin full episode Aaj Tak", "train", "news"),
    ("English podcast full episode interview", "train", "podcast"),
    ("BBC news full bulletin", "train", "news"),
    ("Hindi web series full episode", "train", "tv"),
    ("Bollywood romantic songs jukebox", "train", "music"),
    ("Punjabi songs jukebox nonstop", "train", "music"),
    ("Tamil hit songs jukebox", "train", "music"),
    ("English pop hits mix nonstop", "train", "music"),
    ("Arijit Singh songs jukebox", "train", "music"),
    ("Indian family vlog Hindi", "train", "vlog"),
    # second batch: more variety of what a living-room speaker hears
    ("Hindi serial full episode", "train", "tv"),
    ("Hindi stand up comedy full show", "train", "tv"),
    ("cricket match highlights Hindi commentary", "train", "tv"),
    ("Doraemon Hindi full episode", "train", "tv"),
    ("Hindi cooking show recipe full episode", "train", "tv"),
    ("NDTV English news debate full", "train", "news"),
    ("English podcast conversation full episode", "train", "podcast"),
    ("Hindi audiobook kahani", "train", "podcast"),
    ("Kishore Kumar old Hindi songs jukebox", "train", "music"),
    ("Bhojpuri songs jukebox", "train", "music"),
    ("Hindi lofi songs mix", "train", "music"),
    ("Bengali songs jukebox", "train", "music"),
    ("Hindi bhajan jukebox", "train", "music"),
    ("Telugu hit songs jukebox", "train", "music"),
    # held out: evaluation only
    ("Shark Tank India full episode", "heldout", "tv"),
    ("Hindi podcast full episode Raj Shamani", "heldout", "podcast"),
    ("90s Bollywood songs jukebox", "heldout", "music"),
    ("English talk show full episode", "heldout", "tv"),
]
MIN_S, MAX_S = 15 * 60, 80 * 60

_BIN = Path(sys.executable).parent
YTDLP = str(_BIN / "yt-dlp.exe") if (_BIN / "yt-dlp.exe").exists() else (shutil.which("yt-dlp") or "yt-dlp")
os.environ["PATH"] = str(_BIN) + os.pathsep + os.environ.get("PATH", "")


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:40]


def fetch(query: str, split: str, kind: str) -> str:
    d = OUT / split
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"{kind}__{slug(query)}.s16"
    if out.exists():
        return f"exists {out.name}"
    raw_dir = OUT / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    tmpl = str(raw_dir / f"{slug(query)}.%(ext)s")
    cmd = [YTDLP, f"ytsearch8:{query}", "-f", "bestaudio/best", "--max-downloads", "1",
           "--match-filter", f"duration >= {MIN_S} & duration <= {MAX_S} & !is_live",
           "-o", tmpl, "--quiet", "--no-warnings"]
    subprocess.run(cmd, timeout=1800)          # exits 101 after --max-downloads; that's fine
    src = [p for p in raw_dir.glob(f"{slug(query)}.*") if p.suffix not in (".part", ".ytdl")]
    if not src:
        raise RuntimeError("nothing downloaded")
    tmp = out.with_suffix(".tmp")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src[0]), "-ac", "1", "-ar", "16000",
                    "-f", "s16le", str(tmp)], check=True)
    tmp.replace(out)
    src[0].unlink(missing_ok=True)
    return f"ok {out.name} ({out.stat().st_size / 32000 / 60:.0f} min)"


def main():
    with ThreadPoolExecutor(4) as ex:
        futs = {ex.submit(fetch, *it): it[0] for it in ITEMS}
        for f, q in futs.items():
            try:
                print(f.result(), flush=True)
            except Exception as e:
                print(f"FAILED {q}: {e}", flush=True)


if __name__ == "__main__":
    main()
