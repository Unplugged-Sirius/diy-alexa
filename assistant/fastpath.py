"""Instant local handling of common one-word commands - no LLM round trip, like Alexa.

Anything that doesn't match exactly goes to Claude.
"""
from __future__ import annotations

import re

_NUM = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
        "seven": 7, "eight": 8, "nine": 9, "ten": 10, "max": 10, "maximum": 10}

_RULES: list[tuple[str, str]] = [
    ("stop", r"(stop|stop it|stop (the )?(music|song|alarm|timer)|cancel|shut up|(be )?quiet|silence|"
             r"band karo|bas|ruko|ruk ja)"),
    ("pause", r"(pause|pause (it|this|the )?(music|song)?|hold on)"),
    ("resume", r"(resume|continue|unpause|play|resume (the )?(music|song)|continue (playing|the music)|"
               r"keep playing|play again)"),
    ("next", r"(next|next (song|track|one)|skip|skip (it|this|this song|song|track)|play (the )?next( song)?|"
             r"agla gaana|agla)"),
    ("previous", r"(previous|previous (song|track)|go back|last song|play (the )?previous( song)?|back)"),
    ("vol_up", r"(volume up|louder|turn (it )?up|increase (the )?volume|raise (the )?volume|"
               r"turn up (the )?volume|awaaz badhao)"),
    ("vol_down", r"(volume down|softer|quieter|lower|turn (it )?down|decrease (the )?volume|"
                 r"lower (the )?volume|turn down (the )?volume|reduce (the )?volume|awaaz kam karo)"),
    ("what_playing", r"(what('s| is) (this|playing|this song|the song)( called)?|"
                     r"which song is (this|playing)|what song is (this|playing))"),
    ("time", r"(what('s| is) the time|what time is it|tell me the time|time|the time|current time|"
             r"what time it is|kitne baje (hain|hai|hue)|time kya (hai|hua|ho gaya))"),
    ("date", r"(what('s| is) (the|today's) date( today)?|what day is (it|today)|what('s| is) today|today's date|date|"
             r"what('s| is) the day|aaj (kya|kaunsi) date hai|aaj kaun ?sa din hai)"),
    ("snooze", r"(snooze|snooze (it|the alarm|alarm|that)|(five|5) more minutes)"),
    # Kannada / Kanglish (as Whisper writes them: Kannada words in Kannada script)
    ("stop", r"(ನಿಲ್ಲಿಸು|ನಿಲ್ಸು|ನಿಲ್ಲಿಸಿ|ಸಾಕು|ಸುಮ್ನಿರು|ಸ್ಟಾಪ್|stop ಮಾಡು|ಹಾಡು ನಿಲ್ಲಿಸು|music stop ಮಾಡು)"),
    ("pause", r"(pause ಮಾಡು|ಪಾಸ್ ಮಾಡು|ಸ್ವಲ್ಪ ನಿಲ್ಲಿಸು)"),
    ("resume", r"(continue ಮಾಡು|resume ಮಾಡು|ಮತ್ತೆ ಹಾಕು|play ಮಾಡು)"),
    ("next", r"(ಮುಂದಿನ ಹಾಡು( ಹಾಕು)?|next (song|ಹಾಡು)( ಹಾಕು)?|ಬೇರೆ ಹಾಡು( ಹಾಕು)?|next ಹಾಕು|skip ಮಾಡು)"),
    ("vol_up", r"((volume|ಸೌಂಡ್|sound|ವಾಲ್ಯೂಮ್) (ಸ್ವಲ್ಪ |ಸಲ್ಪ )?ಜಾಸ್ತಿ ಮಾಡು|ಜೋರಾಗಿ( ಹಾಕು)?)"),
    ("vol_down", r"((volume|ಸೌಂಡ್|sound|ವಾಲ್ಯೂಮ್) (ಸ್ವಲ್ಪ |ಸಲ್ಪ )?ಕಡಿಮೆ ಮಾಡು|ಮೆಲ್ಲಗೆ( ಹಾಕು)?)"),
]
_COMPILED = [(name, re.compile(rf"^{pat}$")) for name, pat in _RULES]
_VOL = re.compile(r"^(?:set )?(?:the )?volume (?:to |at )?(?:level )?(\d{1,2}|" + "|".join(_NUM) + r")$")
_WAKE_NAMES = {"alexa", "jarvis", "computer", "stg", "s t g", "s.t.g", "yes t g", "yes tg", "yes tee gee",
               "yestege", "yestegi", "estg", "es tee gee", "esteegee", "s t ji", "st g", "s tg"}


def set_wake_name(name: str):
    """Strip the configured assistant name from the start of commands too (e.g. 'Jarvis, stop')."""
    if name:
        _WAKE_NAMES.add(name.lower().strip())


def normalize(text: str) -> str:
    t = text.lower().strip()
    t = re.sub(r"[^\w\s'ಀ-೿]", " ", t)  # keep Kannada (its vowel signs aren't \w)
    t = re.sub(r"\s+", " ", t).strip()
    names = "|".join(re.escape(n) for n in sorted(_WAKE_NAMES, key=len, reverse=True))
    t = re.sub(r"^((actually|okay|ok|so|um+|uh+|hmm+|well|and|listen|hey)\b ?)+", "", t)  # leading fillers
    t = re.sub(rf"^(hey |ok |okay )?({names})\b ?", "", t)
    t = re.sub(r"^((actually|okay|ok|so|um+|uh+|well)\b ?)+", "", t)
    t = re.sub(r"\b(please|now|right now)\b", "", t)
    t = re.sub(r"^(can you|could you|will you) ", "", t)
    return re.sub(r"\s+", " ", t).strip()


def match(text: str) -> tuple[str, int | None] | None:
    t = normalize(text)
    if not t:
        return None
    m = _VOL.match(t)
    if m:
        v = m.group(1)
        level = int(v) if v.isdigit() else _NUM[v]
        return ("vol_set", max(0, min(10, level)))
    for name, rx in _COMPILED:
        if rx.match(t):
            return (name, None)
    return None


_TRAILING = re.compile(
    r"\b(and|or|but|so|because|cause|is|are|was|were|the|a|an|to|of|for|with|that|which|who|if|when|then|"
    r"my|your|our|their|um|uh|umm|like|basically|also|about|from|in|on|at|can|could|should|would|will|"
    r"what|how|why|where|please|aur|ki|ke|ka|toh|matlab)$")


def sounds_unfinished(text: str) -> bool:
    """Whisper output that sounds like the speaker paused mid-thought: ends with a comma/dash/ellipsis,
    has no end punctuation, or ends on a connecting word ("...and", "...what I want is")."""
    t = (text or "").strip()
    if not t:
        return False
    if t.endswith((",", "-", "…", "...", ";", ":")):
        return True
    if t[-1] in ".?!":  # Whisper's end punctuation is a good "finished" signal ("What's the weather like?")
        return False
    words = re.sub(r"[^\w\s']", " ", t.lower()).split()
    return bool(words) and len(words) > 1 and bool(_TRAILING.search(words[-1]))


def match_routine(text: str, routines: dict[str, str]) -> str | None:
    """Routines are trigger phrase -> instructions for Claude (see [routines] in config.toml)."""
    t = normalize(text)
    for phrase, instructions in (routines or {}).items():
        if t == normalize(phrase):
            return instructions
    return None
