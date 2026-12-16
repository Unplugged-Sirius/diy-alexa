"""Timers, alarms (one-off or repeating), reminders and music sleep timers.

Persisted to data/timers.json (atomically, so a power cut on the Pi can't corrupt it).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

log = logging.getLogger("timers")
KINDS = ("timer", "alarm", "reminder", "sleep")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def join_and(parts: list[str]) -> str:
    parts = [p for p in parts if p]
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def parse_repeat(r: str | None) -> set[int]:
    """'' -> no repeat; 'daily' / 'weekdays' / 'weekends' / 'mon,wed,fri' -> weekday numbers (Mon=0)."""
    r = (r or "").strip().lower()
    if not r or r in ("none", "once", "no"):
        return set()
    if r in ("daily", "everyday", "every day"):
        return set(range(7))
    if r in ("weekdays", "weekday"):
        return {0, 1, 2, 3, 4}
    if r in ("weekends", "weekend"):
        return {5, 6}
    out = set()
    for part in re.split(r"[,\s/]+", r):
        if part[:3] in DAYS:
            out.add(DAYS.index(part[:3]))
    if not out:
        raise ValueError(f"don't understand repeat={r!r}; use daily, weekdays, weekends or days like 'mon,thu'")
    return out


def normalize_repeat(r: str | None) -> str:
    days = parse_repeat(r)
    if not days:
        return ""
    if days == set(range(7)):
        return "daily"
    if days == {0, 1, 2, 3, 4}:
        return "weekdays"
    if days == {5, 6}:
        return "weekends"
    return ",".join(DAYS[d] for d in sorted(days))


def next_occurrence(after: datetime, hour: int, minute: int, days: set[int]) -> datetime:
    """First datetime strictly after `after` at hour:minute on one of `days` (any day if empty)."""
    cand = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= after:
        cand += timedelta(days=1)
    for _ in range(8):
        if not days or cand.weekday() in days:
            return cand
        cand += timedelta(days=1)
    return cand


def speak_duration(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour" + ("s" if h != 1 else ""))
    if m:
        parts.append(f"{m} minute" + ("s" if m != 1 else ""))
    if s and not h:
        parts.append(f"{s} second" + ("s" if s != 1 else ""))
    return " and ".join(parts) if parts else "0 seconds"


def speak_clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def parse_local(at: str) -> datetime:
    """Accepts 'YYYY-MM-DDTHH:MM[:SS]', 'HH:MM' (next occurrence) or '7:30 am' style times."""
    at = at.strip().lower().replace("a.m.", "am").replace("p.m.", "pm")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", at)
    if m and (m.group(2) or m.group(3)):
        hh, mm = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3) == "pm" and hh < 12:
            hh += 12
        if m.group(3) == "am" and hh == 12:
            hh = 0
        now = datetime.now()
        return next_occurrence(now, hh, mm, set())
    return datetime.fromisoformat(at.upper().replace("Z", "")).replace(tzinfo=None)


@dataclass
class Item:
    id: int
    kind: str           # timer | alarm | reminder | sleep
    due: float          # epoch seconds
    label: str = ""
    repeat: str = ""    # alarms: "" | daily | weekdays | weekends | "mon,wed"
    music: str = ""     # alarms: play this instead of beeping

    def when(self) -> str:
        dt = datetime.fromtimestamp(self.due)
        today = datetime.now().date()
        if dt.date() == today:
            day = "today"
        elif dt.date() == today + timedelta(days=1):
            day = "tomorrow"
        elif dt.date() - today < timedelta(days=7):
            day = "on " + dt.strftime("%A")
        else:
            day = "on " + dt.strftime("%A %d %B")
        return f"{speak_clock(dt)} {day}"

    def remaining(self) -> str:
        return speak_duration(max(0, self.due - time.time()))

    def repeat_text(self) -> str:
        r = normalize_repeat(self.repeat)
        if not r:
            return ""
        if r in ("daily", "weekdays", "weekends"):
            return {"daily": "every day", "weekdays": "every weekday", "weekends": "every weekend"}[r]
        return "every " + join_and([DAY_NAMES[DAYS.index(d)] for d in r.split(",")])

    def describe(self) -> str:
        if self.kind == "timer":
            return f"a {self.label + ' ' if self.label else ''}timer with {self.remaining()} left"
        if self.kind == "alarm":
            rep = self.repeat_text()
            base = f"an alarm at {speak_clock(datetime.fromtimestamp(self.due))} {rep}" if rep else \
                f"an alarm for {self.when()}"
            return base + (f" called {self.label}" if self.label else "")
        if self.kind == "sleep":
            return f"a sleep timer that stops the music in {self.remaining()}"
        return f"a reminder to {self.label} at {self.when()}"


class Scheduler:
    def __init__(self, path: Path, on_fire: Callable[[Item], None]):
        self.path = Path(path)
        self.on_fire = on_fire
        self.lock = threading.Lock()
        self.items: list[Item] = []
        self._next_id = 1
        self._load()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)

    def start(self):
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self):
        self._stop.set()

    # ---- persistence ----
    def _load(self):
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            names = {f.name for f in fields(Item)}
            now = time.time()
            for d in raw:
                it = Item(**{k: v for k, v in d.items() if k in names})
                if it.repeat and it.due < now - 600:
                    self._roll_forward(it, now)
                # anything that came due while we were off: still fire it if < 10 min late
                if it.due > now - 600:
                    self.items.append(it)
            self._next_id = max([i.id for i in self.items], default=0) + 1
        except Exception as e:
            log.warning("Couldn't load timers: %s", e)

    def _save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(i) for i in self.items], indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log.warning("Couldn't save timers: %s", e)

    @staticmethod
    def _roll_forward(it: Item, now: float):
        dt = datetime.fromtimestamp(it.due)
        nxt = next_occurrence(max(dt, datetime.fromtimestamp(now)), dt.hour, dt.minute, parse_repeat(it.repeat))
        it.due = nxt.timestamp()

    # ---- api ----
    def add(self, kind: str, due: float, label: str = "", repeat: str = "", music: str = "") -> Item:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind}")
        with self.lock:
            if kind == "sleep":  # only one sleep timer at a time, like Alexa
                self.items = [i for i in self.items if i.kind != "sleep"]
            it = Item(self._next_id, kind, float(due), label or "", normalize_repeat(repeat), music or "")
            self._next_id += 1
            self.items.append(it)
            self._save()
        log.info("Added %s", it)
        return it

    def list(self, kind: str | None = None) -> list[Item]:
        with self.lock:
            return sorted([i for i in self.items if kind in (None, "", "all", i.kind)], key=lambda i: i.due)

    def cancel(self, kind: str | None = None, item_id: int | None = None, label: str | None = None) -> int:
        with self.lock:
            before = len(self.items)

            def match(i: Item) -> bool:
                if item_id is not None:
                    return i.id == item_id
                if kind not in (None, "", "all", i.kind):
                    return False
                if label:
                    return label.lower() in i.label.lower() or label.lower() in i.music.lower()
                return True

            self.items = [i for i in self.items if not match(i)]
            n = before - len(self.items)
            if n:
                self._save()
        return n

    def snooze(self, it: Item, minutes: float = 9) -> Item:
        return self.add("alarm", time.time() + minutes * 60, it.label, music=it.music)

    def _loop(self):
        while not self._stop.is_set():
            now = time.time()
            due: list[Item] = []
            with self.lock:
                changed = False
                for i in list(self.items):
                    if i.due <= now:
                        due.append(Item(**asdict(i)))
                        if i.repeat:
                            self._roll_forward(i, now + 1)
                        else:
                            self.items.remove(i)
                        changed = True
                if changed:
                    self._save()
            for it in due:
                try:
                    self.on_fire(it)
                except Exception:
                    log.exception("on_fire failed")
            self._stop.wait(0.25)
