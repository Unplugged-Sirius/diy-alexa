"""Optional smart-home control through Home Assistant's REST API.

Enable it in config.toml ([home_assistant] url = ...) and put a long-lived access token in .env
(HOME_ASSISTANT_TOKEN). Home Assistant -> your profile -> Security -> Long-lived access tokens.
"""
from __future__ import annotations

import logging
import time
from difflib import SequenceMatcher

import requests

log = logging.getLogger("homeassistant")

DOMAINS = ("light", "switch", "fan", "climate", "cover", "lock", "media_player", "scene", "script",
           "input_boolean", "vacuum", "sensor", "binary_sensor", "humidifier", "water_heater")
ACTIONS = ("turn_on", "turn_off", "toggle", "set_brightness", "set_temperature", "set_fan_speed",
           "open", "close", "lock", "unlock", "activate", "status")


class HomeAssistant:
    def __init__(self, url: str, token: str, timeout: float = 6.0):
        self.url = url.rstrip("/")
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self.timeout = timeout
        self._states: list[dict] = []
        self._states_t = 0.0

    def states(self, max_age: float = 30) -> list[dict]:
        if time.time() - self._states_t > max_age:
            r = self.s.get(f"{self.url}/api/states", timeout=self.timeout)
            r.raise_for_status()
            self._states = [e for e in r.json() if e["entity_id"].split(".")[0] in DOMAINS]
            self._states_t = time.time()
        return self._states

    @staticmethod
    def name(e: dict) -> str:
        return e.get("attributes", {}).get("friendly_name") or e["entity_id"].split(".", 1)[1].replace("_", " ")

    def device_names(self, limit: int = 80) -> list[str]:
        """Controllable things, for Claude's tool description (sensors left out to keep it short)."""
        out = []
        for e in self.states():
            if e["entity_id"].split(".")[0] in ("sensor", "binary_sensor"):
                continue
            out.append(self.name(e))
        return out[:limit]

    def find(self, query: str, domains: tuple[str, ...] | None = None) -> dict | None:
        q = query.lower().strip()
        best, best_s = None, 0.0
        for e in self.states():
            if domains and e["entity_id"].split(".")[0] not in domains:
                continue
            n = self.name(e).lower()
            s = 1.0 if n == q else 0.92 if (q in n or n in q) else SequenceMatcher(None, q, n).ratio()
            if e["entity_id"].lower() == q:
                s = 1.0
            if s > best_s:
                best, best_s = e, s
        return best if best_s >= 0.6 else None

    def call(self, domain: str, service: str, data: dict):
        r = self.s.post(f"{self.url}/api/services/{domain}/{service}", json=data, timeout=self.timeout)
        r.raise_for_status()
        self._states_t = 0  # refresh next time
        return r.json()

    def control(self, action: str, device: str, value: float | str | None = None) -> dict:
        domains = {
            "set_brightness": ("light",), "set_temperature": ("climate", "water_heater"),
            "set_fan_speed": ("fan",), "open": ("cover", "lock"), "close": ("cover",),
            "lock": ("lock",), "unlock": ("lock",), "activate": ("scene", "script"),
        }.get(action)
        e = self.find(device, domains)
        if e is None:
            return {"ok": False, "error": f"I couldn't find a device called {device}"}
        eid = e["entity_id"]
        domain = eid.split(".")[0]
        name = self.name(e)
        data = {"entity_id": eid}
        if action == "status":
            unit = e.get("attributes", {}).get("unit_of_measurement", "")
            return {"ok": True, "device": name, "state": e["state"], "unit": unit,
                    "attributes": {k: v for k, v in e.get("attributes", {}).items()
                                   if k in ("temperature", "current_temperature", "brightness", "hvac_mode")}}
        if action in ("turn_on", "turn_off", "toggle"):
            svc_domain = "homeassistant" if domain not in ("scene", "script") else domain
            if domain in ("scene", "script") and action != "turn_off":
                action = "turn_on"
            self.call(svc_domain, action, data)
            speak = {"turn_on": f"Turning on the {name}.", "turn_off": f"Turning off the {name}.",
                     "toggle": f"Toggling the {name}."}[action]
            return {"ok": True, "speak": speak}
        if action == "set_brightness":
            pct = max(0, min(100, int(float(value or 100))))
            self.call("light", "turn_on", {**data, "brightness_pct": pct})
            return {"ok": True, "speak": f"{name} at {pct} percent."}
        if action == "set_temperature":
            self.call(domain, "set_temperature", {**data, "temperature": float(value)})
            return {"ok": True, "speak": f"Setting the {name} to {float(value):g} degrees."}
        if action == "set_fan_speed":
            self.call("fan", "set_percentage", {**data, "percentage": max(0, min(100, int(float(value or 50))))})
            return {"ok": True, "speak": f"Okay, {name} speed changed."}
        if action in ("open", "close"):
            if domain == "lock":
                self.call("lock", "unlock" if action == "open" else "lock", data)
            else:
                self.call("cover", f"{action}_cover", data)
            return {"ok": True, "speak": f"{'Opening' if action == 'open' else 'Closing'} the {name}."}
        if action in ("lock", "unlock"):
            self.call("lock", action, data)
            return {"ok": True, "speak": f"{'Locking' if action == 'lock' else 'Unlocking'} the {name}."}
        if action == "activate":
            self.call(domain, "turn_on", data)
            return {"ok": True, "speak": f"Okay, {name}."}
        return {"ok": False, "error": f"unknown action {action}"}
