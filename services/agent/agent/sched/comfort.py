"""(v26) Comfort phrases ("I'm cold", "it's too dark in here"): a short fixed offer naming devices from the registry,
with no model call. Nothing is written until the user says yes. The only read is a cover's position, so that a cover that
is already closed is not offered (scheduler `_still_to_do`).

Whole-message matches only: "I'm cold, close the window" is a request and goes the normal way."""
from __future__ import annotations

import re

from ..devices import Device, DeviceRegistry
from ..render import ambient_clarifying_text, ambient_proposal_text
from .text import normalise, strip_polite

_KINDS = {
    "cold": ("cold", "chilly", "freezing", "frigid"),
    "hot": ("hot", "warm", "boiling", "sweltering"),
    "dark": ("dark", "dim", "gloomy", "murky"),
    "bright": ("bright", "glaring", "blinding", "dazzling"),
    "stuffy": ("stuffy", "muggy", "suffocating", "airless"),
    "noisy": ("noisy", "loud"),
}
_WORD_KIND = {w: kind for kind, words in _KINDS.items() for w in words}
_PHRASE = re.compile(
    r"(?:(?:ugh|oh|man) )?"
    r"(?:(?:i am|im|i m|i feel|i am feeling|im feeling|feeling|it is|its|it feels|it has become|it is getting|its getting"
    r"|this room is|the room is|(?:the )?(?P<subject>[a-z0-9 ]{2,30}?) is) )?"
    r"(?:(?:so|too|very|really|quite|a bit|a little|bit|kind of|super|getting|pretty) )*"
    r"(?P<word>" + "|".join(_WORD_KIND) + r")"
    r"(?: (?:in here|here|today|tonight|right now|now|in (?:the |this )?(?P<room>[a-z0-9 ]{2,30}?)))?"
    r"(?: please)?")

NOTHING = {
    "cold": "There's no heater I can control, so I can't warm things up.",
    "hot": "There's no fan or cooling I can control.",
    "dark": "There's no light I can control.",
    "bright": "There's no light I can turn down.",
    "stuffy": "There's no fan I can control, so I can't move any air.",
    "noisy": "There's no fan I can turn off, so I can't make it quieter.",
}


def _room_key(label: str) -> str:
    return " ".join(w for w in normalise(label).split() if w != "the")


def comfort_request(text: str, reg: DeviceRegistry) -> tuple[str, str | None] | None:
    """(kind, room key or None) when the whole message is a comfort complaint, else None. A room that does not exist is not
    guessed at: the message is left to the normal path."""
    s = " ".join(strip_polite(normalise(text)).split())
    if not s or len(s) > 70:
        return None
    m = _PHRASE.fullmatch(s)
    if m is None:
        return None
    said = m.group("room") or m.group("subject")
    if said is None:
        return _WORD_KIND[m.group("word")], None
    room = _room_key(said)
    if room not in {_room_key(d.room) for d in reg.devices.values()}:
        return None
    return _WORD_KIND[m.group("word")], room


def _set(d: Device, cap: str, value: object) -> dict:
    return {"tool": "set_state", "args": {"endpoint_id": d.endpoint_id, "capability": cap, "value": value}}


def _switch(d: Device, on: bool) -> dict | None:
    c = d.cap("power")
    return _set(d, "power", on) if c is not None and c.kind == "actuator" and c.type == "bool" else None


def _mode(d: Device, mode: str) -> dict | None:
    c = d.cap("mode")
    return _set(d, "mode", mode) if c is not None and c.kind == "actuator" and c.type == "enum" and mode in (c.values or ()) else None


def _close(d: Device) -> dict | None:
    c = d.cap("position")
    return _set(d, "position", 0) if c is not None and c.kind == "actuator" and c.type == "int" else None


def _candidates(kind: str, devs: list[Device]) -> list[tuple[Device, dict]]:
    def of(typ: str, make) -> list[tuple[Device, dict]]:
        return [(d, call) for d in devs if d.type == typ for call in (make(d),) if call is not None]

    if kind == "cold":
        heat = of("thermostat", lambda d: _mode(d, "heat"))
        heat += of("plug", lambda d: _switch(d, True) if "heater" in normalise(d.name).split() else None)
        return heat or of("cover", _close)                 # no heater: closing the cover is what is left
    if kind == "hot":
        return of("thermostat", lambda d: _mode(d, "cool")) + of("fan", lambda d: _switch(d, True))
    if kind in ("dark", "bright"):
        return of("light", lambda d: _switch(d, kind == "dark"))
    return of("fan", lambda d: _switch(d, kind == "stuffy"))


def comfort_offer(kind: str, room: str | None, reg: DeviceRegistry) -> list[tuple[Device, dict]]:
    """The (device, call) pairs that could answer this complaint, in a stable order; offline devices are not offered."""
    devs = sorted((d for d in reg.devices.values() if d.online and (room is None or _room_key(d.room) == room)),
                  key=lambda d: (d.room.lower(), d.name.lower(), d.endpoint_id))
    return _candidates(kind, devs)


def offer_text(options: list[tuple[Device, dict]], reg: DeviceRegistry) -> str:
    if len(options) > 1:
        return ambient_clarifying_text("comfort", reg, [d for d, _ in options])
    d, call = options[0]
    if call["args"]["capability"] == "position":
        return f"Want me to close {d.name}?"
    return ambient_proposal_text(call, d)
