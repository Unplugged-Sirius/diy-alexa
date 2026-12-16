"""Weather from Open-Meteo (free, no API key). Faster and cheaper than a web search."""
from __future__ import annotations

import copy
import functools
import time

import requests

CODES = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "foggy", 48: "foggy",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
    65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow",
    75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers", 82: "heavy showers",
    85: "snow showers", 86: "snow showers", 95: "thunderstorms", 96: "thunderstorms with hail",
    99: "thunderstorms with hail",
}


_CACHE: dict = {}
CACHE_S = 600  # forecasts don't change minute to minute; repeat questions answer instantly


@functools.lru_cache(maxsize=64)
def geocode(name: str) -> tuple[float, float, str] | None:
    r = requests.get("https://geocoding-api.open-meteo.com/v1/search",
                     params={"name": name, "count": 1, "language": "en"}, timeout=8)
    r.raise_for_status()
    res = (r.json().get("results") or [])
    if not res:
        return None
    g = res[0]
    return g["latitude"], g["longitude"], ", ".join(x for x in (g.get("name"), g.get("admin1"), g.get("country")) if x)


def get_weather(lat: float, lon: float, place: str, days: int = 3) -> dict:
    days = max(1, min(int(days or 3), 7))
    key = (round(lat, 2), round(lon, 2))
    hit = _CACHE.get(key)
    if not hit or time.time() - hit[0] > CACHE_S:
        hit = (time.time(), _fetch(lat, lon, place, 7))
        _CACHE[key] = hit
    out = copy.deepcopy(hit[1])
    out["place"] = place
    out["forecast"] = out["forecast"][:days]
    return out


def _fetch(lat: float, lon: float, place: str, days: int = 7) -> dict:
    r = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": max(1, min(days, 7)),
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,precipitation",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        },
        timeout=8,
    )
    r.raise_for_status()
    j = r.json()
    cur, daily = j.get("current", {}), j.get("daily", {})
    out = {
        "place": place,
        "now": {
            "condition": CODES.get(cur.get("weather_code"), "unknown"),
            "temp_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
        },
        "forecast": [],
    }
    for i, day in enumerate(daily.get("time", [])):
        out["forecast"].append({
            "date": day,
            "condition": CODES.get(daily["weather_code"][i], "unknown"),
            "max_c": daily["temperature_2m_max"][i],
            "min_c": daily["temperature_2m_min"][i],
            "rain_chance_pct": daily["precipitation_probability_max"][i],
        })
    return out
