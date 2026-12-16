"""Small persistent stores: long-term memory ("remember that ...") and lists (shopping, to-do, ...).

Plain JSON in data/, written atomically so a power cut on the Pi can't corrupt it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path

log = logging.getLogger("store")

_LIST_ALIASES = {
    "grocery": "shopping", "groceries": "shopping", "shopping": "shopping",
    "todo": "to-do", "to do": "to-do", "to-do": "to-do", "tasks": "to-do", "task": "to-do",
}


class JsonFile:
    def __init__(self, path: Path, default):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.data = default
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning("Couldn't read %s (%s) - starting empty", self.path.name, e)

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def similarity(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.9
    wa, wb = _words(a), _words(b)
    overlap = len(wa & wb) / max(1, min(len(wa), len(wb)))
    return max(overlap * 0.85, SequenceMatcher(None, a, b).ratio())


class Memory:
    """Facts the user asked us to remember. Shown to Claude at the start of each conversation."""

    def __init__(self, path: Path, max_facts: int = 200):
        self.f = JsonFile(path, [])
        self.max_facts = max_facts

    @property
    def facts(self) -> list[dict]:
        return list(self.f.data)

    def add(self, text: str) -> dict:
        text = text.strip().rstrip(".")
        with self.f.lock:
            for fact in self.f.data:  # update in place if it's basically the same fact
                if similarity(fact["text"], text) >= 0.92:
                    fact["text"], fact["t"] = text, time.time()
                    self.f.save()
                    return fact
            fact = {"text": text, "t": time.time()}
            self.f.data.append(fact)
            self.f.data = self.f.data[-self.max_facts:]
            self.f.save()
        log.info("Remembered: %s", text)
        return fact

    def forget(self, query: str) -> list[str]:
        q = query.strip().lower()
        with self.f.lock:
            if q in ("everything", "all", "all of it"):
                gone = [f["text"] for f in self.f.data]
                self.f.data = []
            else:
                scored = sorted(((similarity(q, f["text"]), f) for f in self.f.data), key=lambda x: -x[0])
                gone = [f["text"] for s, f in scored if s >= 0.5][:3] if scored else []
                if not gone and scored and scored[0][0] >= 0.35:
                    gone = [scored[0][1]["text"]]
                self.f.data = [f for f in self.f.data if f["text"] not in gone]
            if gone:
                self.f.save()
        return gone

    def as_prompt(self) -> str:
        if not self.f.data:
            return ""
        return "\n".join(f"- {f['text']}" for f in self.f.data)


class Lists:
    """Named lists of items: shopping, to-do, packing, ..."""

    def __init__(self, path: Path):
        self.f = JsonFile(path, {})

    @staticmethod
    def norm_name(name: str) -> str:
        n = (name or "shopping").lower().strip()
        n = re.sub(r"\b(my|the|list)\b", " ", n)
        n = re.sub(r"\s+", " ", n).strip() or "shopping"
        return _LIST_ALIASES.get(n, n)

    def names(self) -> list[str]:
        return [k for k, v in self.f.data.items() if v]

    def get(self, name: str) -> list[str]:
        return list(self.f.data.get(self.norm_name(name), []))

    def add(self, name: str, items: list[str]) -> tuple[list[str], list[str]]:
        key = self.norm_name(name)
        added, dupes = [], []
        with self.f.lock:
            lst = self.f.data.setdefault(key, [])
            for it in items:
                it = it.strip()
                if not it:
                    continue
                if any(similarity(it, x) >= 0.92 for x in lst):
                    dupes.append(it)
                else:
                    lst.append(it)
                    added.append(it)
            self.f.save()
        return added, dupes

    def remove(self, name: str, items: list[str]) -> tuple[list[str], list[str]]:
        key = self.norm_name(name)
        removed, missing = [], []
        with self.f.lock:
            lst = self.f.data.get(key, [])
            for it in items:
                best = max(lst, key=lambda x: similarity(it, x), default=None)
                if best is not None and similarity(it, best) >= 0.6:
                    lst.remove(best)
                    removed.append(best)
                else:
                    missing.append(it)
            self.f.save()
        return removed, missing

    def clear(self, name: str) -> int:
        key = self.norm_name(name)
        with self.f.lock:
            n = len(self.f.data.get(key, []))
            self.f.data[key] = []
            self.f.save()
        return n
