"""Optional physical "action button" for the Raspberry Pi (like the dot button on an Echo):
press = start listening (no wake word); press while it's talking or an alarm rings = stop.

Wire a momentary push button between a GPIO pin and GND, set [button] gpio = <BCM pin number>.
Needs gpiozero (sudo apt install python3-gpiozero, or pip install gpiozero lgpio in the venv).
"""
from __future__ import annotations

import logging
from typing import Callable

log = logging.getLogger("button")


def start_button(pin: int, on_press: Callable[[], None]):
    try:
        from gpiozero import Button
    except ImportError:
        log.warning("[button] gpio=%s set but gpiozero isn't installed - button disabled", pin)
        return None
    try:
        b = Button(int(pin), pull_up=True, bounce_time=0.05)
        b.when_pressed = lambda: on_press()
        log.info("Action button on GPIO %s", pin)
        return b
    except Exception as e:
        log.warning("Couldn't set up the button on GPIO %s: %s", pin, e)
        return None
