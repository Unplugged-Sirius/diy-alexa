"""Tools Claude can call. Each returns a dict; if it has a 'speak' key (and the tool is 'terminal')
the result is spoken directly without a second LLM round trip - that's what makes 'play X' snappy."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from . import radio, weather
from .timers import join_and, next_occurrence, parse_local, parse_repeat, speak_clock, speak_duration

log = logging.getLogger("tools")

_KIND = {"type": "string", "enum": ["timer", "alarm", "reminder", "sleep", "all"]}

BASE_SPECS = [
    {
        "name": "play_music",
        "description": "Play music from YouTube Music on the speaker. Use for any request to play a song, artist, "
                       "album, playlist, mood or genre (e.g. 'play some lofi', 'play Arijit Singh', 'play Kesariya'). "
                       "After a song or artist, similar songs keep playing automatically.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for, e.g. 'Kesariya Arijit Singh'"},
                "kind": {"type": "string", "enum": ["song", "artist", "album", "playlist", "mood"],
                         "description": "song=a specific track; artist=an artist's songs; "
                                        "mood=genre/vibe/activity like 'workout' or '90s bollywood'"},
            },
            "required": ["query", "kind"],
        },
    },
    {
        "name": "play_radio",
        "description": "Play a live internet radio station by name or genre, e.g. 'Radio Mirchi', 'Vividh Bharati', "
                       "'BBC World Service', 'jazz radio'. Use when the user says radio or names a station.",
        "input_schema": {
            "type": "object",
            "properties": {"station": {"type": "string", "description": "Station name or genre"}},
            "required": ["station"],
        },
    },
    {
        "name": "music_control",
        "description": "Control what's currently playing (music or radio).",
        "input_schema": {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": [
                "pause", "resume", "stop", "next", "previous", "shuffle", "now_playing"]}},
            "required": ["action"],
        },
    },
    {
        "name": "set_volume",
        "description": "Set the speaker volume on a 0-10 scale, or change it relative to now.",
        "input_schema": {
            "type": "object",
            "properties": {
                "level": {"type": "integer", "minimum": 0, "maximum": 10},
                "change": {"type": "integer", "minimum": -10, "maximum": 10,
                           "description": "Relative change, e.g. 2 for 'a bit louder', -3 for 'much quieter'"},
            },
        },
    },
    {
        "name": "set_timer",
        "description": "Start a countdown timer.",
        "input_schema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "integer", "minimum": 1},
                "label": {"type": "string", "description": "Optional name, e.g. 'pasta'"},
            },
            "required": ["seconds"],
        },
    },
    {
        "name": "set_alarm",
        "description": "Set an alarm for a clock time, optionally repeating and optionally waking the user "
                       "with music instead of the alarm sound.",
        "input_schema": {
            "type": "object",
            "properties": {
                "time": {"type": "string", "description": "Local time 'HH:MM' (24h; next occurrence) or ISO local "
                                                          "datetime 'YYYY-MM-DDTHH:MM' for a specific day"},
                "label": {"type": "string"},
                "repeat": {"type": "string", "description": "'' for one-off, or 'daily', 'weekdays', 'weekends', "
                                                            "or days like 'mon,wed,fri'"},
                "music": {"type": "string", "description": "Optional: song, artist or mood to wake up to"},
            },
            "required": ["time"],
        },
    },
    {
        "name": "set_reminder",
        "description": "Remind the user of something later (spoken out loud). Give seconds_from_now OR at.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "What to remind, phrased for speech, "
                                                             "e.g. 'check on the mushrooms'"},
                "seconds_from_now": {"type": "integer", "minimum": 1},
                "at": {"type": "string", "description": "ISO local datetime 'YYYY-MM-DDTHH:MM'"},
            },
            "required": ["message"],
        },
    },
    {
        "name": "list_timers",
        "description": "List active timers, alarms, reminders and/or the music sleep timer.",
        "input_schema": {"type": "object", "properties": {"kind": _KIND}},
    },
    {
        "name": "cancel_timers",
        "description": "Cancel timers/alarms/reminders/sleep timer, optionally only those whose label matches.",
        "input_schema": {
            "type": "object",
            "properties": {"kind": _KIND, "label": {"type": "string"}},
        },
    },
    {
        "name": "sleep_timer",
        "description": "Stop (fade out) the music after some minutes, e.g. 'stop the music in 30 minutes'. "
                       "0 cancels the sleep timer.",
        "input_schema": {
            "type": "object",
            "properties": {"minutes": {"type": "number", "minimum": 0}},
            "required": ["minutes"],
        },
    },
    {
        "name": "get_weather",
        "description": "Current weather and up to 7-day forecast. Leave location empty for the user's home city.",
        "input_schema": {
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "City name, empty for home"},
                "days": {"type": "integer", "minimum": 1, "maximum": 7},
            },
        },
    },
    {
        "name": "manage_list",
        "description": "Shopping list, to-do list, or any other named list: add, remove, read out or clear items.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "remove", "read", "clear"]},
                "list": {"type": "string", "description": "List name, e.g. 'shopping', 'to-do', 'packing'"},
                "items": {"type": "array", "items": {"type": "string"},
                          "description": "Items to add or remove, each as a short phrase, e.g. ['milk', '2 kg rice']"},
            },
            "required": ["action", "list"],
        },
    },
    {
        "name": "remember",
        "description": "Save a lasting fact the user wants you to remember (people, birthdays, preferences, "
                       "where things are). Write it as a short third-person statement, e.g. "
                       "\"Priya's birthday is on 4 March\".",
        "input_schema": {
            "type": "object",
            "properties": {"fact": {"type": "string"}},
            "required": ["fact"],
        },
    },
    {
        "name": "forget",
        "description": "Forget a previously remembered fact (or 'everything').",
        "input_schema": {
            "type": "object",
            "properties": {"what": {"type": "string"}},
            "required": ["what"],
        },
    },
]

SMART_HOME_SPEC = {
    "name": "smart_home",
    "description": "Control or check smart-home devices through Home Assistant. Devices: {devices}.",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["turn_on", "turn_off", "toggle", "set_brightness", "set_temperature",
                                                  "set_fan_speed", "open", "close", "lock", "unlock", "activate",
                                                  "status"]},
            "device": {"type": "string", "description": "Device, room or scene name as the user said it"},
            "value": {"type": "number", "description": "Brightness or fan percent, or temperature in C"},
        },
        "required": ["action", "device"],
    },
}

SAY_PROP = {
    "type": "string",
    "description": "Optional: your spoken line for this, in character and in the user's language (Kannada in "
                   "Kannada script). Short. For an action it replaces the default confirmation, so confirm it "
                   "(e.g. 'Ten minutes, starting now. Don't let the pasta win.'). For music, what's-playing, "
                   "lists and timers it's said just before the result. Answer anything else the user asked here too.",
}
# results that are looked up (spoken after your "say") rather than simply confirmed
LOOKUPS = {"play_music", "play_radio", "list_timers"}

# Results from these can be spoken as-is (no second LLM call)
TERMINAL = {"play_music", "play_radio", "music_control", "set_volume", "set_timer", "set_alarm", "set_reminder",
            "list_timers", "cancel_timers", "sleep_timer", "manage_list", "remember", "forget"}


class ToolBox:
    def __init__(self, app):
        self.app = app  # the Assistant: gives access to music, scheduler, volume, config, stores
        self._specs = None

    # ---- what Claude sees ----
    def specs(self) -> list[dict]:
        if self._specs is None:
            specs = [dict(s) for s in BASE_SPECS]
            home = getattr(self.app, "home", None)
            if home is not None:
                try:
                    names = home.device_names()
                    spec = dict(SMART_HOME_SPEC)
                    spec["description"] = spec["description"].format(devices=", ".join(names) or "unknown")
                    specs.append(spec)
                except Exception as e:
                    log.warning("Home Assistant unreachable at startup (%s) - smart home disabled", e)
                    self.app.home = None
            terminal = self.terminal_tools()
            for i, spec in enumerate(specs):  # every simple action can carry Claude's own in-character line
                if spec["name"] in terminal:
                    schema = dict(spec["input_schema"])
                    schema["properties"] = {**schema.get("properties", {}), "say": SAY_PROP}
                    specs[i] = {**spec, "input_schema": schema}
            self._specs = specs
        return self._specs

    def terminal_tools(self) -> set[str]:
        return TERMINAL | ({"smart_home"} if getattr(self.app, "home", None) else set())

    def extra_rules(self) -> str:
        if getattr(self.app, "home", None):
            return ("\n- Lights, fans, AC, plugs, scenes and other devices: smart_home. Say the device name the "
                    "way the user did.")
        return ""

    def run(self, name: str, args: dict) -> dict:
        log.info("TOOL %s %s", name, args)
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return {"ok": False, "error": f"unknown tool {name}"}
        args = {k: v for k, v in (args or {}).items() if k != "say"}  # "say" is for the voice, not the tool
        try:
            return fn(**args)
        except Exception as e:
            log.exception("tool %s failed", name)
            return {"ok": False, "error": str(e)}

    # ---- music ----
    def _music(self):
        if self.app.music is None and hasattr(self.app, "start_music"):
            self.app.start_music()  # it may have failed at boot (slow Pi) - try again now
        if self.app.music is None:
            raise RuntimeError("The music player isn't available (is mpv installed?)")
        return self.app.music

    def t_play_music(self, query: str, kind: str = "song") -> dict:
        return self._music().play(query, kind)

    def t_play_radio(self, station: str) -> dict:
        m = self._music()
        hits = radio.search(station, country=getattr(self.app.cfg.assistant, "country", ""))
        if not hits:
            return {"ok": False, "error": f"I couldn't find a radio station called {station}"}
        return m.play_stream(hits[0]["url"], hits[0]["name"], hits[0].get("favicon", ""))

    def t_music_control(self, action: str) -> dict:
        m = self._music()
        return {
            "pause": m.pause, "stop": m.pause, "resume": m.resume, "next": m.next,
            "previous": m.previous, "shuffle": m.shuffle, "now_playing": m.now_playing,
        }[action]()

    # ---- volume ----
    def t_set_volume(self, level: int | None = None, change: int | None = None) -> dict:
        if level is None and change is None:
            return {"ok": False, "error": "give level or change"}
        new = level if level is not None else self.app.volume + int(change)
        self.app.set_volume(new)
        return {"ok": True, "speak": "", "volume": self.app.volume}

    # ---- timers ----
    def t_set_timer(self, seconds: int, label: str = "") -> dict:
        self.app.scheduler.add("timer", time.time() + int(seconds), label or "")
        name = f"{label} timer" if label else "timer"
        return {"ok": True, "speak": f"{speak_duration(seconds)} {name}, starting now."}

    def t_set_alarm(self, time: str, label: str = "", repeat: str = "", music: str = "") -> dict:  # noqa: A002
        dt = parse_local(time)
        now = datetime.now()
        if repeat:
            days = parse_repeat(repeat)
            dt = next_occurrence(now, dt.hour, dt.minute, days)
        elif dt <= now:
            return {"ok": False, "error": f"{dt} is in the past"}
        it = self.app.scheduler.add("alarm", dt.timestamp(), label or "", repeat, music)
        speak = f"Alarm set for {speak_clock(dt)} {it.repeat_text()}" if it.repeat else f"Alarm set for {it.when()}"
        if music:
            speak += f", and I'll wake you up with {music}"
        return {"ok": True, "speak": speak + "."}

    def t_set_reminder(self, message: str, seconds_from_now: int | None = None, at: str | None = None) -> dict:
        if seconds_from_now:
            due = time.time() + int(seconds_from_now)
        elif at:
            due = parse_local(at).timestamp()
        else:
            return {"ok": False, "error": "need seconds_from_now or at"}
        if due <= time.time():
            return {"ok": False, "error": "that time is in the past"}
        it = self.app.scheduler.add("reminder", due, message)
        when = f"in {speak_duration(due - time.time())}" if due - time.time() < 3600 else f"at {it.when()}"
        return {"ok": True, "speak": f"Okay, I'll remind you {when}."}

    def t_list_timers(self, kind: str = "all") -> dict:
        items = self.app.scheduler.list(kind)
        if not items:
            what = "timers, alarms or reminders" if kind in (None, "", "all") else (
                "sleep timer" if kind == "sleep" else f"{kind}s")
            return {"ok": True, "speak": f"You don't have any {what}."}
        parts = [i.describe() for i in items[:5]]
        speak = "You have " + join_and(parts) + "."
        if len(items) > 5:
            speak += f" And {len(items) - 5} more."
        return {"ok": True, "speak": speak}

    def t_cancel_timers(self, kind: str = "all", label: str = "") -> dict:
        n = self.app.scheduler.cancel(kind=kind, label=label or None)
        if n == 0:
            return {"ok": True, "speak": "There was nothing to cancel."}
        what = {"timer": "timer", "alarm": "alarm", "reminder": "reminder", "sleep": "sleep timer"}.get(kind, "item")
        if n == 1:
            return {"ok": True, "speak": f"Okay, {what} cancelled." if what != "item" else "Okay, cancelled."}
        return {"ok": True, "speak": f"Cancelled {n} {what}s."}

    def t_sleep_timer(self, minutes: float) -> dict:
        if not minutes or minutes <= 0:
            n = self.app.scheduler.cancel(kind="sleep")
            return {"ok": True, "speak": "Sleep timer cancelled." if n else "There's no sleep timer."}
        self.app.scheduler.add("sleep", time.time() + float(minutes) * 60)
        return {"ok": True, "speak": f"Okay, I'll stop the music in {speak_duration(float(minutes) * 60)}."}

    # ---- weather ----
    def t_get_weather(self, location: str = "", days: int = 3) -> dict:
        a = self.app.cfg.assistant
        if location and location.lower() not in (a.city.lower(), "home", "here"):
            g = weather.geocode(location)
            if not g:
                return {"ok": False, "error": f"Couldn't find a place called {location}"}
            lat, lon, place = g
        else:
            lat, lon, place = a.latitude, a.longitude, a.city
        return weather.get_weather(lat, lon, place, days)

    # ---- lists ----
    def t_manage_list(self, action: str, list: str = "shopping", items: list[str] | None = None) -> dict:  # noqa: A002
        lists = self.app.lists
        name = lists.norm_name(list)
        label = f"your {name} list"
        items = [i for i in (items or []) if i and i.strip()]
        if action == "add":
            if not items:
                return {"ok": False, "error": "nothing to add"}
            added, dupes = lists.add(name, items)
            parts = []
            if added:
                parts.append(f"Added {join_and(added)} to {label}.")
            if dupes:
                parts.append(f"{join_and(dupes)} {'is' if len(dupes) == 1 else 'are'} already on it.")
            return {"ok": True, "speak": " ".join(parts)}
        if action == "remove":
            removed, missing = lists.remove(name, items)
            parts = []
            if removed:
                parts.append(f"Removed {join_and(removed)} from {label}.")
            if missing:
                parts.append(f"I couldn't find {join_and(missing)} on it.")
            return {"ok": True, "speak": " ".join(parts) or "Nothing to remove."}
        if action == "read":
            cur = lists.get(name)
            if not cur:
                return {"ok": True, "speak": f"{label[0].upper() + label[1:]} is empty."}
            if len(cur) > 12:
                return {"ok": True, "speak": f"You have {len(cur)} things on {label}. The first few are "
                                             f"{join_and(cur[:10])}."}
            return {"ok": True, "speak": f"You have {join_and(cur)} on {label}."}
        if action == "clear":
            n = lists.clear(name)
            return {"ok": True, "speak": f"Cleared {label}." if n else f"{label[0].upper() + label[1:]} was already empty."}
        return {"ok": False, "error": f"unknown action {action}"}

    # ---- memory ----
    def t_remember(self, fact: str) -> dict:
        self.app.memory.add(fact)
        return {"ok": True, "speak": "Okay, I'll remember that."}

    def t_forget(self, what: str) -> dict:
        gone = self.app.memory.forget(what)
        if not gone:
            return {"ok": True, "speak": "I don't think I knew that."}
        return {"ok": True, "speak": "Okay, I've forgotten that." if len(gone) == 1 else
                f"Okay, I've forgotten {len(gone)} things."}

    # ---- smart home ----
    def t_smart_home(self, action: str, device: str, value: float | None = None) -> dict:
        if not getattr(self.app, "home", None):
            return {"ok": False, "error": "Smart home isn't set up"}
        return self.app.home.control(action, device, value)
