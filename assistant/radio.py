"""Internet radio via the free, open radio-browser.info directory (no API key)."""
from __future__ import annotations

import logging
import random

import requests

log = logging.getLogger("radio")
MIRRORS = ["de1.api.radio-browser.info", "de2.api.radio-browser.info", "fi1.api.radio-browser.info",
           "all.api.radio-browser.info"]
HEADERS = {"User-Agent": "diy-alexa/2.0"}


def _get(path: str, params: dict) -> list[dict]:
    last = None
    for host in random.sample(MIRRORS[:-1], 3) + MIRRORS[-1:]:
        try:
            r = requests.get(f"https://{host}{path}", params=params, headers=HEADERS, timeout=6)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
    raise RuntimeError(f"radio directory unreachable: {last}")


def search(query: str, country: str = "") -> list[dict]:
    """Best matches first. Tries station names, then tags (genres like 'lofi', 'jazz', 'bollywood')."""
    base = {"hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": 25}
    res = _get("/json/stations/search", {**base, "name": query})
    if not res:
        res = _get("/json/stations/search", {**base, "tag": query.lower()})
    if not res and " " in query:
        res = _get("/json/stations/search", {**base, "tagList": ",".join(query.lower().split())})
    res = [s for s in res if s.get("url_resolved") or s.get("url")]
    q = query.lower()

    def score(s):
        name = (s.get("name") or "").lower()
        return (
            name.strip() == q,                                   # exact name match
            bool(country) and s.get("countrycode") == country,  # local stations first
            q in name,
            s.get("lastcheckok") == 1,
            int(s.get("clickcount") or 0),
        )

    res.sort(key=score, reverse=True)
    return [{"name": (s.get("name") or query).strip(), "url": s.get("url_resolved") or s.get("url"),
             "country": s.get("country", ""), "codec": s.get("codec", ""), "bitrate": s.get("bitrate", 0),
             "tags": s.get("tags", ""), "favicon": s.get("favicon", "")} for s in res]
