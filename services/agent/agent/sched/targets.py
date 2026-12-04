"""Which devices did the user actually refer to? One answer, used by the fast path (a spoken full name beats a partial
match), by "it" resolution, and by the write guard that no model plan can get around: a `set_state` / `run_scene` whose
target the user neither named nor clearly referred to is never executed.

Pure functions over the utterance and the (already scoped) registry. The text is only compared with labels."""
from __future__ import annotations

from ..devices import Device, DeviceRegistry
from ..schema import ambient_domain_devices, ambient_request_signal
from .text import FILLER, PREP, QUANT, RELATIVE, explain, is_type_word, normalise, score_device, stem

PRONOUNS = frozenset({"it", "them", "this", "that", "those", "these"})
_ALL = frozenset({"all", "every", "each", "both"})
_THINGS = frozenset({"device", "thing", "stuff"})
# words that may surround an elliptical follow-up ("a bit brighter", "50 percent", "again") without naming anything new
_ELLIPSIS = frozenset({"a", "bit", "little", "much", "slightly", "make", "set", "turn", "switch", "now", "too", "again", "back",
                       "and", "percent", "%", "brightness", "speed", "level", "position", "temperature", "on", "off", "to"}) | RELATIVE


def name_tokens(label: str) -> list[str]:
    return [stem(t) for t in normalise(label).split() if t not in FILLER and t not in PREP and t not in QUANT]


def says_name(xs: list[str], d: Device) -> bool:
    """The target tokens are exactly this device's name."""
    return bool(xs) and name_tokens(d.name) == xs


def exact_name(xs: list[str], d: Device) -> bool:
    """... and the name is not just a type word: "Light" / "Lamp" / "Fan" stay as ambiguous as the word itself."""
    return says_name(xs, d) and not (len(xs) == 1 and is_type_word(xs[0]))


def _words(text: str) -> list[tuple[str, str]]:
    return [(t, stem(t)) for t in normalise(text).split() if t not in FILLER and t not in PREP]


def _full_names(words: list[tuple[str, str]], reg: DeviceRegistry, used: list[bool]) -> set[str]:
    """Devices whose whole name appears in the text (longest names first, each word used once). A plural or a quantifier in
    front ("all bedroom lights") is a group reference, not that one name."""
    by_name: dict[tuple[str, ...], list[Device]] = {}
    for d in reg.devices.values():
        nt = tuple(name_tokens(d.name))
        if nt:
            by_name.setdefault(nt, []).append(d)
    out: set[str] = set()
    for nt in sorted(by_name, key=len, reverse=True):
        n = len(nt)
        for i in range(len(words) - n + 1):
            if any(used[i:i + n]) or tuple(w[1] for w in words[i:i + n]) != nt:
                continue
            last_raw = words[i + n - 1][0]
            plural = last_raw != nt[-1] and last_raw not in normalise(by_name[nt][0].name).split()
            if plural or (i and words[i - 1][0] in _ALL):
                continue
            devs = by_name[nt]
            rest = {w[1] for j, w in enumerate(words) if not i <= j < i + n}
            in_room = [d for d in devs if set(name_tokens(d.room)) & rest]
            out |= {d.endpoint_id for d in (in_room or devs)}
            used[i:i + n] = [True] * n
    return out


def named_devices(text: str, reg: DeviceRegistry) -> set[str]:
    words = _words(text)
    return _full_names(words, reg, [False] * len(words))


def mentions_device(text: str, reg: DeviceRegistry) -> bool:
    """Any word that names a kind of device, or part of a device's name or tags (a room alone does not count)."""
    for _, t in _words(text):
        if is_type_word(t):
            return True
        for d in reg.devices.values():
            s, ident = explain(t, d)
            if s > 0 and ident:
                return True
    return False


def referred(text: str, reg: DeviceRegistry, last: tuple | list = ()) -> set[str]:
    """Endpoint ids the user named, or referred to clearly: full names; otherwise-unused type/name words ("the fan", "the
    bedroom lights"); "everything" / "all devices"; a room on its own; "it" or a bare follow-up meaning `last` (the device
    last acted on); and, for a comfort complaint ("it's hot"), the devices that can answer it."""
    words = _words(text)
    used = [False] * len(words)
    out = _full_names(words, reg, used)
    raws = [w[0] for w in words]
    quant = bool(set(raws) & _ALL)

    segments: list[list[tuple[str, str]]] = [[]]
    for i, (raw, t) in enumerate(words):
        if used[i] or raw in PRONOUNS or raw in _ALL or not any(explain(t, d)[0] > 0 for d in reg.devices.values()):
            segments.append([])
        else:
            segments[-1].append((raw, t))
    rooms_only: list[list[str]] = []
    room_words = {t for d in reg.devices.values() for t in name_tokens(d.room)}
    for seg in segments:
        if not seg:
            continue
        xs = [t for _, t in seg]
        scored = [(sc, ident, d) for d in reg.devices.values() for sc, ident in (score_device(xs, d),) if sc > 0]
        # a room word on its own means the room, even when a device name happens to contain it ("Bedroom light")
        if all(t in room_words for t in xs) or not any(ident for _, ident, _ in scored):
            rooms_only.append(xs)
            continue
        if quant or any(raw != t for raw, t in seg):                    # "the bedroom lights": every device that fits all words
            out |= {d.endpoint_id for _, ident, d in scored if ident and all(explain(t, d)[0] > 0 for t in xs)}
        else:
            top = max(sc for sc, ident, _ in scored if ident)
            out |= {d.endpoint_id for sc, ident, d in scored if ident and sc >= top - 1e-9}

    def in_rooms() -> set[str]:
        return {d.endpoint_id for d in reg.devices.values()
                if not rooms_only or any(all(explain(t, d)[0] > 0 for t in xs) for xs in rooms_only)}

    stems = {t for _, t in words}
    if "everything" in raws or "everywhere" in raws or (quant and stems & _THINGS):
        out |= in_rooms()
    if not out and rooms_only:
        out |= in_rooms()
    if not out and set(raws) & PRONOUNS:
        out |= set(last)
    if not out and words and all(r in _ELLIPSIS or r.replace(".", "", 1).rstrip("%").isdigit() for r in raws):
        if any(r in RELATIVE or r in ("again", "back") or r[0].isdigit() for r in raws):
            out |= set(last)
    sig = ambient_request_signal(text, reg)
    if sig is not None:
        out |= {d.endpoint_id for d in ambient_domain_devices(reg, sig[0], sig[1], True)}
    return out & set(reg.devices)


def _scene_named(text: str, name: str) -> bool:
    said = {stem(t) for t in normalise(text).split() if t not in FILLER and t not in PREP}
    words = {t for t in name_tokens(name)}
    return bool(words & said) or normalise(name).replace(" ", "") in normalise(text).replace(" ", "")


def unnamed_writes(calls: list, text: str, reg: DeviceRegistry, last: tuple | list = ()) -> list:
    """The write calls whose target the user did not name. Calls naming an unknown endpoint or scene are left to the
    executor's validation, which rejects them anyway."""
    allowed: set[str] | None = None
    bad = []
    for c in calls:
        args = c.get("args") if isinstance(c.get("args"), dict) else {}
        if c.get("tool") == "set_state":
            ep = args.get("endpoint_id")
            if not isinstance(ep, str) or ep not in reg.devices:
                continue
            if allowed is None:
                allowed = referred(text, reg, last)
            if ep not in allowed:
                bad.append(c)
        elif c.get("tool") == "run_scene":
            scene = reg.find_scene(args.get("scene"))
            if scene is not None and not _scene_named(text, scene.name):
                bad.append(c)
    return bad
