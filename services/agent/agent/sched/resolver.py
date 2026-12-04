"""Fast path: a deterministic resolver for plain device commands. No LLM, no I/O.

    utterance -> intent (verb + value) -> target tokens -> score every registry device -> plan or fall through

A plan is returned only when (1) the intent is a plain imperative (no question, negation, condition, time, compound or
relative phrasing), (2) the target tokens are explained by exactly one device (or one explicit group such as "all lights
in the bedroom"), with coverage * intent confidence >= threshold and a clear margin over the runner-up, and (3) the call
passes the same `validate_call` the executor applies. Anything else is a `fallthrough` with a reason and the LLM gets the
turn. An unexplained word ("kitchen" when there is no kitchen device) lowers coverage instead of being ignored, so the
resolver never silently picks a different device than the one named.

The result is a list of `{"tool", "args"}` calls, executed through `Executor.run_calls` exactly like an LLM plan, so
budgets, the confirmation policy, hub validation, verify/settle and the action log are shared, not re-implemented.

Scope: the caller passes the registry view of the request's `allowed_rooms` / `allowed_scenes` and the scene names of that
view, so an out-of-scope device or scene cannot be matched at all (the executor enforces the scope again regardless).
Guests (S8b rule): they can never set_state or run_scene, so `set_state` utterances are answered with `denied` and
nothing is executed; scene utterances fall through to the LLM path, where the executor denies the call."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..devices import Device, DeviceRegistry
from ..render import join_names
from ..schema import _ACTION_VERBS, _is_off_like, ensure_power_dependency, validate_call
from .config import SchedConfig
from .targets import exact_name, says_name
from .text import (FILLER, NEGATION, PREP, QUANT, QUESTION, RELATIVE, TEMPORAL, TYPE_SYN, is_type_word, normalise,
                   score_device, stem, strip_polite)

PLAN, FALLTHROUGH, DENIED, RELATIVE_PENDING = "plan", "fallthrough", "denied", "relative_pending"

_ON_PARTICLE_VERBS = {"turn", "switch", "power", "shut", "flip"}
_ON_VERBS = {"start", "enable", "activate", "resume"}
_OFF_VERBS = {"stop", "disable", "deactivate", "kill"}
_SET_VERBS = {"set", "change", "make", "dim", "adjust", "put", "turn", "brighten"}
_TIME_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:min|mins|minutes?|hours?|hrs?|seconds?|secs?|am|pm)\b|\bevery\s+\w+|\bo clock\b")
_VALUE_RES = (re.compile(r"\b(?:to|at)\s+(\d+(?:\.\d+)?)\s*(%|percent)?"),   # "by N" is relative (_relative_cmd), not absolute
              re.compile(r"(?<![\w.])(?<!\bby )(\d+(?:\.\d+)?)\s*(%|percent)"),
              re.compile(r"\b(?:speed|brightness|position|level|setting)\s+(\d+(?:\.\d+)?)\s*(%|percent)?\s*$"))
_CAP_WORDS = {"brightness": "brightness", "bright": "brightness", "dim": "brightness", "speed": "speed",
              "position": "position", "temperature": "target_temp", "temp": "target_temp", "setpoint": "target_temp",
              "level": None, "setting": None}
_DEFAULT_CAP = {"light": "brightness", "fan": "speed", "cover": "position"}
# Direction (+1 / -1) each relative word means; words in RELATIVE (text.py) without an entry here (e.g. "bit",
# "little", "slightly") are magnitude hints only and never decide the sign on their own.
_RELATIVE_DIR = {"brighter": 1, "dimmer": -1, "higher": 1, "lower": -1, "more": 1, "less": -1, "increase": 1,
                 "decrease": -1, "raise": 1, "warmer": 1, "cooler": -1, "faster": 1, "slower": -1, "louder": 1,
                 "quieter": -1, "up": 1, "down": -1, "reduce": -1, "lessen": -1, "drop": -1, "boost": 1, "brighten": 1,
                 "dim": -1}
_BY_AMOUNT_RE = re.compile(r"\bby\s+(\d+(?:\.\d+)?)\s*(%|percent)?")
_PRONOUN = {"it", "them", "this", "that"}
_SCENE_WORDS = {"scene", "mode", "routine", "preset"}
_SCENE_VERBS = {"run", "play", "start", "activate", "launch", "trigger", "set", "enable", "execute"}
_STATUS_WORDS = {"status", "state"}
# (S8l) yes/no and attribute status questions ("is X on/off/open/locked?", "what is X's brightness/temperature?",
# "how bright is X?", "is anything on?") -- distinct from `_STATUS_WORDS` ("what is the device status"), which
# dumps every capability; these name one capability and compose a one-line answer for it.
_ON_OFF_WORDS = {"on": True, "off": False}
_LOCK_STATE_WORDS = {"locked": "locked", "unlocked": "unlocked"}
_OPEN_CLOSED_WORDS = {"open": True, "opened": True, "closed": False, "shut": False}
_ATTR_CAP_WORDS = {"brightness": "brightness", "bright": "brightness", "speed": "speed",
                   "temperature": "temperature", "temp": "temperature", "position": "position"}
_ANY_WORDS = {"anything", "anyone", "any"}


@dataclass
class Resolution:
    status: str                                  # plan | fallthrough | denied | relative
    calls: list = field(default_factory=list)
    say: str = ""
    confidence: float = 0.0
    reason: str = ""                             # why it fell through / what matched
    intent: str = ""
    candidates: list = field(default_factory=list)   # [(endpoint_id | scene name, score)] best first, at most 5
    relative: tuple | None = None                # (endpoint_id, capability, direction, amount|None, pct) for RELATIVE:
                                                  # the current value is unknown here (no live state, no I/O in the
                                                  # resolver), so the scheduler fetches it and computes the target
    unknown: str = ""                            # sanitised name the user gave for a device that is not in the registry
    ambiguous: list = field(default_factory=list)   # (S15 A3) endpoint ids a singular reference matched equally: the scheduler asks
    skipped: list = field(default_factory=list)     # (S15 A2) plain-text notes on what a group action deliberately left out
    question: tuple | None = None                # (mode, capability, expect) for `resolve_question`: how the
                                                  # scheduler should compose the answer from the get_state result(s)
                                                  # it still has to fetch (no live state here either)

    @property
    def is_plan(self) -> bool:
        return self.status == PLAN


def fmt_num(v: object) -> str:
    return str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v)


def _fall(reason: str, intent: str = "", candidates: list | None = None, conf: float = 0.0) -> Resolution:
    return Resolution(FALLTHROUGH, reason=reason, intent=intent, candidates=candidates or [], confidence=conf)


@dataclass
class _Cmd:
    kind: str                                    # power | lock | cover | value | mode | relative | scene
    value: object = None
    cap: str | None = None                       # explicit capability word, if any
    conf: float = 1.0
    rest: list = field(default_factory=list)     # target tokens left after removing intent words
    on_verb: bool = False                        # (S8f) the utterance itself said "on" (vs. a bare "set/dim ... to N")


class FastPathResolver:
    def __init__(self, cfg: SchedConfig | None = None) -> None:
        self.cfg = cfg or SchedConfig()

    # ------------------------------------------------------------------------------------------ entry
    def resolve(self, text: str, reg: DeviceRegistry, role: str = "member", scenes: tuple[str, ...] = ()) -> Resolution:
        s = strip_polite(normalise(text))
        toks = s.split()
        if not toks:
            return _fall("empty")
        if toks[0] in QUESTION or text.strip().endswith("?") and toks[0] not in ("turn", "switch", "set", "lock", "unlock"):
            return _fall("question")
        if NEGATION & set(toks):
            return _fall("negation")
        if TEMPORAL & set(toks) or _TIME_RE.search(s):
            return _fall("temporal_or_conditional")
        if "and" in toks or "," in text and len(toks) > 3:
            sc = self._scene(s, toks, scenes, role)
            if sc is not None:
                return sc
            cp = self._compound_power_value(s, reg, role)
            if cp is not None:
                return cp
            if self.cfg.deterministic_fixes:
                mt = self._compound_targets(s, reg, role)          # (S15 v23) "turn on the fan and the toaster"
                if mt is not None:
                    return mt
            return _fall("compound")
        if not reg.devices and not scenes:
            return _fall("empty_registry")

        sc = self._scene(s, toks, scenes, role)
        if sc is not None:
            return sc
        if self.cfg.deterministic_fixes:
            grp = self._scope_group(s, toks, reg, role)
            if grp is not None:
                return grp
        cmd = self._parse(s, toks, reg)
        if isinstance(cmd, str):
            return _fall(cmd)
        if cmd.kind == "relative":
            return self._relative_plan(cmd, reg, role)
        if self.cfg.deterministic_fixes and cmd.kind == "value":
            num, pct = cmd.value
            if re.search(r"(?<![\w.])-\s*\d", text):             # normalise() drops the sign: "-5%" must not become 5%
                num = -num
            if pct and not 0 <= num <= 100:                     # (S15 v23) "150%" is not a level: ask, never act, never another device
                return Resolution(PLAN, [], "That's outside 0 to 100%. Tell me a percentage between 0 and 100. Nothing was changed.",
                                  1.0, "value_out_of_range", "value")
        return self._device_plan(cmd, reg, role, text)

    def _ranked(self, xs: list[str], reg: DeviceRegistry, singular: bool = True) -> list:
        """(score, device) for every device the target words hit, best first. For a singular reference that IS a device's
        full name ("bedroom light"), only that device: another one explained by its room and type is not a match."""
        scored = [(sc, d) for d in reg.devices.values() for sc, ident in (score_device(xs, d),) if sc > 0 and ident]
        scored.sort(key=lambda t: (-t[0], t[1].endpoint_id))
        if singular and self.cfg.deterministic_fixes:
            named = [t for t in scored if exact_name(xs, t[1])]
            if named:
                return named
        return scored

    def _no_setting(self, cmd: "_Cmd", d: Device, conf: float, cands: list) -> "Resolution | None":
        """The user named `d` and it has no such setting: say so. Never hand the turn on to pick some other device."""
        cap = cmd.cap or self._auto_cap(d) or _DEFAULT_CAP.get(d.type)
        c = d.cap(cap) if cap else None
        if cmd.kind != "value" or (c is not None and c.kind == "actuator"):
            return None
        label = (cap or "level").replace("_", " ")
        return Resolution(PLAN, [], f"{d.name} has no {label} setting, so I changed nothing.", conf, "value_unsupported",
                          "value", cands)

    # ------------------------------------------------------------------------------------------ status questions (S8j)
    def resolve_status(self, text: str, reg: DeviceRegistry) -> Resolution | None:
        """"what is the device status?" / "how is the ceiling light?" / "what's the status of all the devices?" --
        a pure status/state question, answered with get_state and no LLM: exactly one named device, or an explicit
        "all"/"every" (or no device named at all -- "what is THE device status" names none) means every device in
        scope, up to `fast_max_group`. None (fall through to the router/LLM) when there is no "status"/"state" word,
        the target is ambiguous between devices, or there are too many devices to list without a room/name filter."""
        if not reg.devices:
            return None
        s = strip_polite(normalise(text))
        toks = s.split()
        if not toks or not (toks[0] in QUESTION or text.strip().endswith("?")):
            return None
        if not (set(toks) & _STATUS_WORDS):
            return None
        xs = self._clean([t for t in toks if t not in QUESTION and t not in _STATUS_WORDS
                          and t not in ("device", "devices")])
        if not xs or set(toks) & QUANT:
            eps = sorted(reg.devices)
            if len(eps) > self.cfg.fast_max_group:
                return None
        else:
            scored = self._ranked(xs, reg)
            if not scored:
                return None
            top = scored[0][0]
            if top < self.cfg.fast_threshold:
                return None
            winners = [d for sc, d in scored if sc >= top - 1e-9]
            runner = max((sc for sc, d in scored if sc < top - 1e-9), default=0.0)
            if len(winners) > 1 or top - runner < self.cfg.fast_margin:
                return None
            eps = [winners[0].endpoint_id]
        calls = [{"tool": "get_state", "args": {"endpoint_id": ep}} for ep in eps]
        return Resolution(PLAN, calls, "", 1.0, "status_question", "status", [(ep, 1.0) for ep in eps[:5]])

    # ------------------------------------------------------------------------------------------ yes/no & attribute questions (S8l)
    def resolve_question(self, text: str, reg: DeviceRegistry) -> Resolution | None:
        """"is the ceiling light on?" / "is the front door locked?" / "is the blinds open?" / "what is the fan
        speed?" / "how bright is the lamp?" / "is anything on?" -- a yes/no or single-capability question, answered
        with get_state and no LLM (and never a write: these calls are always reads). None (fall through to
        `resolve_status` / the router / the LLM) when the text is not a question, names no recognised capability
        word, carries an imperative verb too (a mixed question+command must still reach the LLM so the command
        half is not silently dropped), or the target device is unmatched/ambiguous."""
        if not reg.devices:
            return None
        s = strip_polite(normalise(text))
        toks = s.split()
        if not toks or not (toks[0] in QUESTION or text.strip().endswith("?")):
            return None
        tset = set(toks)
        bool_word = next((w for w in _ON_OFF_WORDS if w in tset), None)
        lock_word = next((w for w in _LOCK_STATE_WORDS if w in tset), None)
        open_word = next((w for w in _OPEN_CLOSED_WORDS if w in tset), None)
        attr_word = next((w for w in _ATTR_CAP_WORDS if w in tset), None)
        # "open"/"closed" double as both the question adjective asked here and an imperative verb ("open the
        # blinds"); the question word itself never disqualifies its own question, only some OTHER action verb
        # ("is the blinds open, lock the door too") does.
        if tset & _ACTION_VERBS - {bool_word, lock_word, open_word}:
            return None
        if bool_word is not None and tset & _ANY_WORDS:
            eps = sorted(d.endpoint_id for d in reg.devices.values() if d.cap("power") and d.cap("power").kind == "actuator")
            if not eps or len(eps) > self.cfg.fast_max_group:
                return None
            calls = [{"tool": "get_state", "args": {"endpoint_id": ep}} for ep in eps]
            return Resolution(PLAN, calls, "", 1.0, "any_bool_question", "question", [(ep, 1.0) for ep in eps[:5]],
                              question=("any", "power", _ON_OFF_WORDS[bool_word]))
        if bool_word is not None and self.cfg.deterministic_fixes:
            listed = self._on_off_list(toks, reg, _ON_OFF_WORDS[bool_word])
            if listed is not None:
                return listed
        if not (bool_word or lock_word or open_word or attr_word):
            return None
        drop = set(_ON_OFF_WORDS) | set(_LOCK_STATE_WORDS) | set(_OPEN_CLOSED_WORDS) | set(_ATTR_CAP_WORDS)
        xs = self._clean([t for t in toks if t not in QUESTION and t not in drop])
        if not xs:
            return None
        scored = self._ranked(xs, reg)
        if not scored:
            return None
        top = scored[0][0]
        if top < self.cfg.fast_threshold:
            return None
        winners = [d for sc, d in scored if sc >= top - 1e-9]
        runner = max((sc for sc, d in scored if sc < top - 1e-9), default=0.0)
        if len(winners) > 1 or top - runner < self.cfg.fast_margin:
            return None
        d = winners[0]
        if bool_word is not None:
            c = d.cap("power")
            if c is None or c.kind != "actuator" or c.type != "bool":
                return None
            mode, cap, expect = "bool", "power", _ON_OFF_WORDS[bool_word]
        elif lock_word is not None:
            c = d.cap("lock")
            if c is None:
                return None
            mode, cap, expect = "lock", "lock", _LOCK_STATE_WORDS[lock_word]
        elif open_word is not None:
            c = d.cap("position")
            if c is None:
                return None
            mode, cap, expect = "position_bool", "position", _OPEN_CLOSED_WORDS[open_word]
        else:
            cap = _ATTR_CAP_WORDS[attr_word]
            c = d.cap(cap)
            if c is None and cap == "temperature":
                cap, c = "target_temp", d.cap("target_temp")
            if c is None:
                return None
            mode, expect = "value", None
        reason = "attribute_question" if mode == "value" else "bool_question"
        return Resolution(PLAN, [{"tool": "get_state", "args": {"endpoint_id": d.endpoint_id}}], "", top, reason,
                          "question", [(d.endpoint_id, top)], question=(mode, cap, expect))

    _LIST_FILLER = frozenset({"device", "thing", "right", "now", "currently", "at", "the", "moment", "is", "are", "there",
                              "show", "me", "tell", "which", "what", "whats", "that", "turned", "switched", "running",
                              "powered", "still", "on", "off", "list"})

    def on_off_filter(self, text: str, reg: DeviceRegistry) -> tuple[bool, frozenset] | None:
        """(expect, endpoint ids) when `text` asks WHICH devices are on/off ("which devices are on right now?", "what lights
        are off in the bedroom?"): the answer lists only those. None for any other text."""
        s = strip_polite(normalise(text))
        toks = s.split()
        if not toks or toks[0] not in ("which", "what", "whats", "show", "list"):
            return None
        if set(toks) & (_ACTION_VERBS - {"show"}):
            return None
        bool_word = next((w for w in _ON_OFF_WORDS if w in set(toks)), None)
        if bool_word is None:
            return None
        res = self._on_off_list(toks, reg, _ON_OFF_WORDS[bool_word])
        return (res.question[2], res.question[3]) if res is not None else None

    def _on_off_list(self, toks: list[str], reg: DeviceRegistry, expect: bool) -> "Resolution | None":
        """"which devices are on" / "what is on" / "which lights are on in the bedroom": get_state for the rooms involved,
        answered by `render.describe_question` in "list" mode (only the devices that are on / off)."""
        if toks[0] not in ("which", "what", "whats", "show", "list"):
            return None
        rest = [stem(t) for t in toks if t not in self._LIST_FILLER and stem(t) not in self._LIST_FILLER]
        rooms = {r: [stem(t) for t in normalise(r).split()] for r in reg.rooms()}
        fit = [r for r, rt in rooms.items() if rt and all(t in rest for t in rt)]
        room = max(fit, key=lambda r: len(rooms[r])) if fit else None
        if room is not None:
            rest = [t for t in rest if t not in rooms[room]]
        types = {typ for t in rest for typ in (is_type_word(t),) if typ}
        rest = [t for t in rest if not is_type_word(t)]
        if rest:
            return None                                   # a word we cannot place: let the normal path decide
        devs = [d for d in reg.devices.values() if d.cap("power") and d.cap("power").kind == "actuator"
                and (room is None or d.room == room) and (not types or d.type in types)]
        if not devs:
            return None
        calls = [{"tool": "get_state", "args": {"room": r}} for r in sorted({d.room for d in devs})]
        if len(calls) > self.cfg.fast_max_group:
            return None
        return Resolution(PLAN, calls, "", 1.0, "on_off_list_question", "question", [],
                          question=("list", "power", expect, frozenset(d.endpoint_id for d in devs)))

    # ------------------------------------------------------------------------------------------ intent
    def _parse(self, s: str, toks: list[str], reg: DeviceRegistry) -> _Cmd | str:
        tset = set(toks)
        # value commands: "set X to 40%", "dim X to 20", "fan speed 3"
        value: tuple[float, bool] | None = None
        rest_s = s
        for rx in _VALUE_RES:
            m = rx.search(s)
            if m:
                value = (float(m.group(1)), bool(m.group(2)) if m.lastindex and m.lastindex >= 2 else False)
                rest_s = (s[:m.start()] + " " + s[m.end():]).strip()
                break
        if value is not None:
            verbs = tset & (_SET_VERBS | _ON_PARTICLE_VERBS | {"open", "close"})
            if not verbs:
                return "no_verb"
            rest = [t for t in rest_s.split() if t not in _SET_VERBS | _ON_PARTICLE_VERBS | {"open", "close", "up", "down", "on", "off"}]
            cap = next((_CAP_WORDS[t] for t in rest if t in _CAP_WORDS and _CAP_WORDS[t]), None)
            rest = [t for t in rest if t not in _CAP_WORDS and t != "percent" and t != "%"]
            return _Cmd("value", value=value, cap=cap, conf=1.0, rest=self._clean(rest), on_verb="on" in tset)
        if "half" in tset or tset & {"full", "max", "maximum", "min", "minimum", "lowest", "highest"}:
            return "symbolic_value"                                       # needs the device's range: leave to the LLM
        # "dim" alone is also an ambient word ("too dim in here"), so it is a relative verb only with an amount
        if tset & RELATIVE or ("dim" in tset and _BY_AMOUNT_RE.search(s)):
            rel_cmd = self._relative_cmd(s, toks, tset)
            if rel_cmd is not None:
                return rel_cmd
            return "relative"                     # pronoun-only ("make it brighter") or an ambiguous direction
        # lock / unlock
        for v, val in (("unlock", "unlocked"), ("lock", "locked")):
            if v in tset:
                return _Cmd("lock", value=val, conf=1.0, rest=self._clean([t for t in toks if t != v]))
        # open / close covers
        for v, val in (("open", 100), ("close", 0)):
            if v in tset:
                return _Cmd("cover", value=val, conf=0.95, rest=self._clean([t for t in toks if t != v]))
        # power
        on, off = "on" in tset, "off" in tset
        if on and off:
            return "on_and_off"
        if (on or off) and tset & _ON_PARTICLE_VERBS:
            drop = _ON_PARTICLE_VERBS | {"on", "off"}
            return _Cmd("power", value=on, conf=1.0, rest=self._clean([t for t in toks if t not in drop]))
        for verbs, val in ((_ON_VERBS, True), (_OFF_VERBS, False)):
            if tset & verbs:
                return _Cmd("power", value=val, conf=0.95, rest=self._clean([t for t in toks if t not in verbs]))
        # generic enum ("mode") commands: "set the thermostat to cool", "switch the thermostat to eco mode" --
        # matched against the capability VALUES the live registry itself announced, never a fixed word list, so a
        # brand new enum value on a brand new device works with no agent change.
        mode_cmd = self._mode_cmd(toks, tset, reg)
        if mode_cmd is not None:
            return mode_cmd
        return "no_intent"

    @staticmethod
    def _relative_cmd(s: str, toks: list[str], tset: set) -> "_Cmd | None":
        """"raise the bedroom fan speed by 2", "turn up the bedroom fan" -> a `relative` command (direction, an
        optional named magnitude, and the target device tokens). The current value is read from the live registry
        by the scheduler, not here (the resolver does no I/O), so this only ever identifies intent + target; None
        when the direction is missing/ambiguous or nothing but a pronoun is left, so the caller falls through to
        the LLM exactly as before."""
        dirs = {_RELATIVE_DIR[t] for t in tset if t in _RELATIVE_DIR}
        if len(dirs) != 1:
            return None
        direction = next(iter(dirs))
        m = _BY_AMOUNT_RE.search(s)
        amount = float(m.group(1)) if m else None
        pct = bool(m and m.group(2))
        rest_s = (s[:m.start()] + " " + s[m.end():]) if m else s
        drop = RELATIVE | _SET_VERBS | _ON_PARTICLE_VERBS | {"by"} | _PRONOUN
        rest = [t for t in rest_s.split() if t not in drop and not t.replace(".", "", 1).isdigit()
                and t not in ("percent", "%")]
        cap = next((_CAP_WORDS[t] for t in rest if t in _CAP_WORDS and _CAP_WORDS[t]), None)
        rest = [t for t in rest if t not in _CAP_WORDS]
        if not rest:
            return None
        return _Cmd("relative", value=(direction, amount, pct), cap=cap, conf=1.0, rest=FastPathResolver._clean(rest))

    @staticmethod
    def _mode_cmd(toks: list[str], tset: set, reg: DeviceRegistry) -> "_Cmd | None":
        """"set the thermostat to cool" -> a `mode` (or other enum) capability command, matched against the VALUES
        the live registry itself announced for that capability, never a fixed word list. Needs an explicit set/
        switch verb (so "cool" alone never fires); the literal word "mode" is deliberately not a trigger here, since
        `_scene` (checked before `_parse` runs) already treats it as naming a scene ("morning mode")."""
        verbs = tset & (_SET_VERBS | {"switch"})
        if not verbs:
            return None
        enum_vals: dict[str, set[str]] = {}
        for d in reg.devices.values():
            for c in d.caps:
                if c.kind == "actuator" and c.type == "enum" and c.id != "lock" and c.values:
                    enum_vals.setdefault(c.id, set()).update(c.values)
        hit = next(((cap_id, v) for cap_id, vals in enum_vals.items() for v in vals if v in tset), None)
        if hit is None:
            return None
        cap_id, value = hit
        rest = [t for t in toks if t not in (value, "mode", "to") and t not in verbs]
        return _Cmd("mode", value=value, cap=cap_id, conf=1.0, rest=FastPathResolver._clean(rest))

    @staticmethod
    def _clean(tokens: list[str]) -> list[str]:
        return [stem(t) for t in tokens if t not in FILLER and t not in PREP and t not in QUANT and t != "up" and t != "down"]

    # ------------------------------------------------------------------------------------------ scenes
    def _scene(self, s: str, toks: list[str], scenes: tuple[str, ...], role: str) -> Resolution | None:
        """A scene is named only with an explicit scene word ("run movie scene") or when the whole utterance is a scene name
        ("good night"). Returns None when the text is not a scene request at all."""
        if not scenes:
            return None
        sset = set(toks)
        words = [t for t in toks if t not in FILLER and t not in PREP]
        explicit = bool(sset & _SCENE_WORDS)
        target = [stem(t) for t in words if t not in _SCENE_WORDS and t not in _SCENE_VERBS]
        norm_names = {n: [stem(t) for t in normalise(n).split()] for n in scenes}
        exact = [n for n, nt in norm_names.items() if nt == [stem(t) for t in words]]
        if not explicit and len(exact) == 1 and not (sset & _SCENE_VERBS):
            cands, conf = exact, 1.0                                      # bare "good night"
        elif explicit or (sset & _SCENE_VERBS and target and any(set(target) <= set(nt) for nt in norm_names.values())
                          and not self._names_device_word(target)):
            if not target:
                return _fall("scene_unnamed", "scene")
            cands = [n for n, nt in norm_names.items() if set(target) <= set(nt)]
            if not explicit and not cands:
                return None
            exactm = [n for n in cands if norm_names[n] == target]
            conf = 1.0 if exactm else 0.9
            cands = exactm or cands
        else:
            return None
        if role == "guest":
            return _fall("guest_scene_denied", "scene", [(c, conf) for c in cands])
        if len(cands) != 1:
            return _fall("scene_ambiguous" if cands else "scene_unknown", "scene", [(c, conf) for c in cands][:5])
        if conf < self.cfg.fast_threshold:
            return _fall("low_confidence", "scene", [(cands[0], conf)], conf)
        return Resolution(PLAN, [{"tool": "run_scene", "args": {"scene": cands[0]}}], f"Running {cands[0]}.", conf,
                          "scene_match", "scene", [(cands[0], conf)])

    @staticmethod
    def _names_device_word(target: list[str]) -> bool:
        return any(is_type_word(t) for t in target)

    # ------------------------------------------------------------------------------------------ room / house scope (S15 A2)
    _SCOPE_SKIP = frozenset({"device", "devices", "thing", "things", "stuff", "all", "everything", "every", "here", "there",
                             "around", "up"})
    _WHOLE_HOME = frozenset({"house", "home", "place", "apartment", "flat"})

    def _scope_group(self, s: str, toks: list[str], reg: DeviceRegistry, role: str) -> Resolution | None:
        """"turn off everything in the bedroom" / "turn off everything" / "switch on all the devices in the hall": one
        `set_state power` per device of that room (or of the whole scope) that has a power switch. `risk: confirm`
        endpoints are NOT part of a group action (they need the confirmation flow, by name) and are reported as skipped.
        None when the text is not this shape. A guest is denied (never set_state); a scoped registry already holds only
        the caller's rooms, so "everything" can never reach beyond them."""
        tset = set(toks)
        if not tset & {"everything", "all"} or tset & {"on", "off"} not in ({"on"}, {"off"}):
            return None
        if "everything" not in tset and not tset & {"device", "devices", "thing", "things"}:
            return None                                              # "all the lights": the type-group path knows that one
        if not (tset & _ON_PARTICLE_VERBS or "everything" in tset):
            return None
        on = "on" in tset
        drop = _ON_PARTICLE_VERBS | {"on", "off"} | FILLER | PREP | self._SCOPE_SKIP
        rest = [stem(t) for t in toks if t not in drop]
        rooms = {r: [stem(t) for t in normalise(r).split()] for r in reg.rooms()}
        fit = [r for r, rt in rooms.items() if rt and all(t in rest for t in rt)]
        room = max(fit, key=lambda r: len(rooms[r])) if fit else None
        if room is not None:
            rest = [t for t in rest if t not in rooms[room]]
        rest = [t for t in rest if t not in self._WHOLE_HOME]
        if rest:
            named = [t for t in rest if re.fullmatch(r"[a-z]{3,20}", t)]
            if room is None and len(named) == len(rest) and len(named) <= 2:
                rn = ", ".join(reg.rooms())
                return Resolution(PLAN, [], f"I don't see a room called {' '.join(named)}." + (f" Rooms: {rn}." if rn else ""),
                                  1.0, "scope_unknown_room", "power")
            return None
        if role == "guest":
            return Resolution(DENIED, reason="guest_cannot_control", intent="power", confidence=1.0)
        where = f" in the {room}" if room else ""
        switchable = [d for d in reg.devices.values() if (room is None or d.room == room)
                      and d.cap("power") is not None and d.cap("power").kind == "actuator" and d.cap("power").type == "bool"]
        members = sorted((d for d in switchable if d.risk != "confirm"), key=lambda d: (d.room.lower(), d.name.lower(), d.endpoint_id))
        skipped = self._held_note([d for d in switchable if d.risk == "confirm"])
        verb = "on" if on else "off"
        if not members:
            return Resolution(PLAN, [], f"There's nothing to turn {verb}{where}." + (" " + skipped[0] if skipped else ""),
                              1.0, "scope_empty", "power")
        if len(members) > self.cfg.fast_max_group:
            return Resolution(PLAN, [], f"That's {len(members)} devices{where}, more than I switch in one go. Name a room or a "
                                        f"type, for example: turn {verb} all the lights.", 1.0, "scope_too_large", "power")
        calls = []
        for d in members:
            err, clean = validate_call(reg, "set_state", {"endpoint_id": d.endpoint_id, "capability": "power", "value": on})
            if err:
                return _fall(err, "power")
            calls.append({"tool": "set_state", "args": clean})
        say = f"Turning {verb} {join_names([d.name for d in members])}{where}."
        return Resolution(PLAN, calls, say, 1.0, "scope_group", "power", [(d.endpoint_id, 1.0) for d in members[:5]], skipped=skipped)

    @staticmethod
    def _held_note(held: list[Device]) -> list[str]:
        if not held:
            return []
        one = len(held) == 1
        return [f"I left out {join_names([d.name for d in held])}: {'it needs' if one else 'they need'} your confirmation, "
                f"so ask for {'it' if one else 'them'} by name."]

    # ------------------------------------------------------------------------------------------ relative (S8g)
    def _relative_plan(self, cmd: _Cmd, reg: DeviceRegistry, role: str) -> Resolution:
        """Resolve the device (and, failing an explicit capability word, its one numeric actuator capability) for a
        `relative` command. No I/O here: the actual target value needs the live state, so this only returns a
        `RELATIVE` resolution carrying what the scheduler needs to fetch it and compute the new value; the resolver
        itself never guesses or caches a current value."""
        xs = list(cmd.rest)
        if not xs:
            return _fall("no_target", "relative")
        scored = self._ranked(xs, reg)
        cands = [(d.endpoint_id, round(sc, 3)) for sc, d in scored[:5]]
        if not scored:
            return self._unknown_fall("no_match", "relative", xs, cands)
        top = scored[0][0]
        if top < self.cfg.fast_threshold:
            return self._unknown_fall("low_confidence", "relative", xs, cands, top)
        winners = [d for sc, d in scored if sc >= top - 1e-9]
        runner = max((sc for sc, d in scored if sc < top - 1e-9), default=0.0)
        if len(winners) > 1 or top - runner < self.cfg.fast_margin:
            res = _fall("ambiguous", "relative", cands, top)
            res.ambiguous = self._tied(scored, top)
            return res
        d = winners[0]
        cap_id = cmd.cap or self._auto_cap(d)
        c = d.cap(cap_id) if cap_id else None
        if c is None or c.kind != "actuator" or c.type not in ("int", "float") or c.min is None or c.max is None:
            return _fall("capability_missing", "relative", cands, top)
        if role == "guest":
            return Resolution(DENIED, reason="guest_cannot_control", intent="relative", candidates=cands, confidence=top)
        direction, amount, pct = cmd.value
        return Resolution(RELATIVE_PENDING, confidence=top, reason="relative_match", intent="relative", candidates=cands,
                          relative=(d.endpoint_id, cap_id, direction, amount, pct))

    @staticmethod
    def _unknown_fall(reason: str, intent: str, xs: list[str], cands: list, conf: float = 0.0) -> Resolution:
        """A fallthrough for a target that no device explains. When the user used a recognised device word ("fan",
        "light") the target is named back (`unknown`) so the scheduler can say what it does not see instead of
        guessing; the name is the user's own text, reduced to a few short alphanumeric tokens (never trusted)."""
        res = _fall(reason, intent, cands, conf)
        toks = [t for t in xs if re.fullmatch(r"[a-z0-9]{1,20}", t)]
        if toks and len(toks) == len(xs) and len(toks) <= 4 and any(is_type_word(t) for t in toks):
            res.unknown = " ".join(toks)
        return res

    # ------------------------------------------------------------------------------------------ devices
    def _device_plan(self, cmd: _Cmd, reg: DeviceRegistry, role: str, raw_text: str) -> Resolution:
        intent = cmd.kind
        plural_types = {t for t in re.findall(r"[a-z]+", normalise(raw_text)) if t.endswith("s") and is_type_word(stem(t))}
        group = bool(QUANT & set(normalise(raw_text).split())) or bool(plural_types)
        xs = list(cmd.rest)
        if not xs:
            return _fall("no_target", intent)
        scored = self._ranked(xs, reg, singular=not group)
        cands = [(d.endpoint_id, round(sc, 3)) for sc, d in scored[:5]]
        if not scored:
            return self._unknown_fall("no_match", intent, xs, cands)
        top = scored[0][0]

        def capable(d: Device) -> tuple[str, object] | None:
            return self._call_for(cmd, d)

        winners = [d for sc, d in scored if sc >= top - 1e-9]
        runner = max((sc for sc, d in scored if sc < top - 1e-9), default=0.0)
        conf = top * cmd.conf
        if conf < self.cfg.fast_threshold and self.cfg.deterministic_fixes and self._only_synonym(xs, top, runner):
            conf = self.cfg.fast_threshold                     # S15 A1: "close the curtain" for a device of type cover
        if conf < self.cfg.fast_threshold:
            return self._unknown_fall("low_confidence", intent, xs, cands, conf)
        skipped: list[str] = []
        if group:
            members = [d for d in winners if capable(d)]
            if self.cfg.deterministic_fixes:                   # S15 A2: risk:confirm endpoints never ride along in a group
                held = [d for d in members if d.risk == "confirm"]
                if held:
                    members = [d for d in members if d.risk != "confirm"]
                    skipped = self._held_note(held)
            # winners that cannot do it (a sensor named like the lights) are skipped silently in a group
            if not members:
                return _fall("capability_missing", intent, cands, conf)
            if len(members) > self.cfg.fast_max_group:
                return _fall("group_too_large", intent, cands, conf)
        else:
            if len(winners) > 1 or top - runner < self.cfg.fast_margin:
                res = _fall("ambiguous", intent, cands, conf)
                tied = [d for d in self._tied(scored, top, objs=True) if capable(d)]
                if len(tied) > 1:
                    res.ambiguous = [d.endpoint_id for d in tied]
                return res
            if not capable(winners[0]):
                if self.cfg.deterministic_fixes and cmd.kind == "value":
                    bad = self._range_text(cmd, winners[0])
                    if bad:
                        return Resolution(PLAN, [], bad, conf, "value_out_of_range", "value", cands)
                    if role != "guest" and says_name(xs, winners[0]):
                        none = self._no_setting(cmd, winners[0], conf, cands)
                        if none is not None:
                            return none
                return _fall("capability_missing", intent, cands, conf)
            members = winners
        if role == "guest":
            return Resolution(DENIED, reason="guest_cannot_control", intent=intent, candidates=cands, confidence=conf)
        calls = []
        value_cap: str | None = None
        for d in members:
            if self.cfg.deterministic_fixes and cmd.kind == "value":
                bad = self._range_text(cmd, d)
                if bad:                                              # (S15 v23) the device's own range excludes it: ask, never act
                    return Resolution(PLAN, [], bad, conf, "value_out_of_range", "value", cands)
            cap, val = capable(d)
            value_cap = cap if cmd.kind == "value" else value_cap
            args = {"endpoint_id": d.endpoint_id, "capability": cap, "value": val}
            err, clean = validate_call(reg, "set_state", args)
            if err:
                return _fall(err, intent, cands, conf)
            calls.append({"tool": "set_state", "args": clean})
        # (S8g) generic power-dependency rule, shared with the LLM path: never per-capability logic here.
        calls = ensure_power_dependency(calls, reg)
        turned_on_eps = {c["args"]["endpoint_id"] for c in calls
                         if c["args"].get("capability") == "power" and c["args"].get("value") is True}
        turned_on = [d for d in members if d.endpoint_id in turned_on_eps]
        res = Resolution(PLAN, calls, self._say(cmd, members, turned_on, value_cap), conf, "device_match", intent, cands)
        res.skipped = skipped
        return res

    def _range_text(self, cmd: _Cmd, d: Device) -> str:
        """"" unless `cmd` is a numeric value the named device's own range excludes; then the question that replaces the action."""
        num, _ = cmd.value
        cap = cmd.cap or self._auto_cap(d)
        c = d.cap(cap) if cap else None
        if c is None or c.kind != "actuator" or c.type not in ("int", "float") or c.min is None or c.max is None:
            return ""
        if c.min <= num <= c.max:
            return ""
        label = cap.replace("_", " ")
        return (f"{d.name} {label} goes from {fmt_num(c.min)} to {fmt_num(c.max)}, so {fmt_num(num)} is out of range. "
                f"Nothing was changed. Which value do you want?")

    # ------------------------------------------------------------------------------------------ "X and the Y" (S15 v23)
    def _compound_targets(self, s: str, reg: DeviceRegistry, role: str) -> Resolution | None:
        """"turn on the fan and the toaster": one verb, several targets. Each target is resolved on its own through the normal device
        path; the ones found are done, the ones NOT found are named back ("I don't see a toaster") and never mapped to another
        device. None (the LLM decides) when a later clause carries its own verb, a target is ambiguous or unsafe to guess, or
        nothing at all was found."""
        parts = [p.strip() for p in re.split(r"\band\b|,", s) if p.strip()]
        if len(parts) < 2 or len(parts) > 4:
            return None
        first = self._parse(parts[0], parts[0].split(), reg)
        if isinstance(first, str) or first.kind not in ("power", "lock", "cover"):
            return None
        calls, found, missing, shown = [], [], [], []
        targets = [(first.rest, parts[0])]
        for p in parts[1:]:
            if not isinstance(self._parse(p, p.split(), reg), str):      # it has a verb of its own: not this shape
                return None
            targets.append((self._clean(p.split()), p))
        for rest, raw in targets:
            if not rest:
                return None
            sub = _Cmd(first.kind, value=first.value, cap=first.cap, conf=first.conf, rest=rest)
            res = self._device_plan(sub, reg, role, raw)
            if res.status == DENIED:
                return res
            if res.status == PLAN and res.calls:
                calls += res.calls
                found += [d for d in res.candidates[:1]]
                shown.append(res.say.rstrip("."))
            elif res.status == FALLTHROUGH and res.reason in ("no_match", "low_confidence") and not res.ambiguous:
                words = [t for t in rest if re.fullmatch(r"[a-z0-9]{1,20}", t)]
                if len(words) != len(rest) or len(words) > 3:
                    return None
                missing.append(" ".join(words))
            else:
                return None
        if not calls or not missing:
            return None
        art = [("an " if m[:1] in "aeiou" else "a ") + m for m in missing]
        say = " and ".join(shown) + f". I don't see {join_names(art)}."
        return Resolution(PLAN, calls, say, 1.0, "compound_targets", first.kind, found)

    def _tied(self, scored: list, top: float, objs: bool = False) -> list:
        """The devices within the fast-path margin of the best score (what a singular reference could mean), best first."""
        out = [d for sc, d in scored if sc >= top - self.cfg.fast_margin - 1e-9]
        return out if objs else [d.endpoint_id for d in out]

    @staticmethod
    def _only_synonym(xs: list[str], top: float, runner: float) -> bool:
        """Every target word is a type word (a synonym like curtain/blind/shade) and exactly one device explains it."""
        return bool(xs) and top >= 0.8 and runner < 0.5 and all(is_type_word(t) for t in xs)

    @staticmethod
    def _auto_cap(d: Device) -> str | None:
        """The capability a bare value command means on `d` with no explicit capability word: the common per-type
        hint when the type has one (light->brightness, fan->speed, cover->position), else -- so a brand new device
        type works with no agent change -- the device's own single non-power numeric actuator capability, if there
        is exactly one (ambiguous when there is more than one, so `_call_for` returns None and the caller falls
        through to the LLM rather than guessing)."""
        hint = _DEFAULT_CAP.get(d.type)
        if hint:
            return hint
        numeric = [c.id for c in d.caps if c.kind == "actuator" and c.type in ("int", "float") and c.id != "power"]
        return numeric[0] if len(numeric) == 1 else None

    def _call_for(self, cmd: _Cmd, d: Device) -> tuple[str, object] | None:
        """(capability, value) this command means on device `d`, or None if `d` cannot do it. Driven entirely by
        `d`'s own announced capabilities (ids, kinds, ranges) -- never by `d.type` alone, except as a tie-break hint
        in `_auto_cap` for the common device shapes."""
        if cmd.kind == "power":
            return ("power", cmd.value) if d.cap("power") and d.cap("power").kind == "actuator" else None
        if cmd.kind == "lock":
            c = d.cap("lock")
            return ("lock", cmd.value) if c and cmd.value in c.values else None
        if cmd.kind == "cover":
            c = d.cap("position")
            return ("position", cmd.value) if c else None
        if cmd.kind == "value":
            num, pct = cmd.value
            cap = cmd.cap or self._auto_cap(d)
            c = d.cap(cap) if cap else None
            if c is None or c.kind != "actuator" or c.type not in ("int", "float") or c.min is None or c.max is None:
                return None
            if pct and not (c.min == 0 and c.max == 100):
                return None                                           # "50%" only means something on a 0..100 scale
            if c.type == "int":
                if num != int(num):
                    return None
                return (cap, int(num))
            return (cap, float(num))
        if cmd.kind == "mode":
            c = d.cap(cmd.cap) if cmd.cap else None
            return (cmd.cap, cmd.value) if c and c.kind == "actuator" and c.type == "enum" and cmd.value in c.values else None
        return None

    @staticmethod
    def _say(cmd: _Cmd, devs: list[Device], turned_on: list[Device] | None = None, value_cap: str | None = None) -> str:
        names = join_names([d.name for d in devs])
        if cmd.kind == "power":
            return f"Turning {'on' if cmd.value else 'off'} {names}."
        if cmd.kind == "lock":
            return f"{'Locking' if cmd.value == 'locked' else 'Unlocking'} {names}."
        if cmd.kind == "cover":
            return f"{'Opening' if cmd.value else 'Closing'} {names}."
        if cmd.kind == "value" and value_cap == "brightness":
            num = int(cmd.value[0])
            return f"{names} turned on at {num}%." if turned_on else f"{names} brightness set to {num}."
        if cmd.kind == "value" and value_cap:
            num = int(cmd.value[0]) if float(cmd.value[0]).is_integer() else cmd.value[0]
            unit = "%" if cmd.value[1] and value_cap in ("brightness", "position") else ""
            return f"{names} {value_cap.replace('_', ' ')} set to {num}{unit}."
        if cmd.kind == "mode" and cmd.cap:
            return f"{names} {cmd.cap} set to {cmd.value}."
        return f"Setting {names}."

    # ------------------------------------------------------------------------------------------ compound (S8f/S8g)
    def _compound_power_value(self, s: str, reg: DeviceRegistry, role: str) -> Resolution | None:
        """"turn on X and set Y to N" (either order, "and" means one device, one turn), for any non-off-like
        actuator value -- brightness, speed, position, a mode name, ... (never hard-coded to one capability): run
        both calls without the LLM, power first. Anything that is not exactly this shape (device unresolved,
        ambiguous, or the two clauses are not a power-on + a value/mode command) returns None and the generic
        compound fallthrough applies."""
        if "," in s or s.count(" and ") != 1:
            return None
        halves = [h.split() for h in s.split(" and ", 1)]
        if not all(halves):
            return None
        cmds = [self._parse(" ".join(h), h, reg) for h in halves]
        if any(isinstance(c, str) for c in cmds):
            return None
        for power_cmd, value_cmd in ((cmds[0], cmds[1]), (cmds[1], cmds[0])):
            if power_cmd.kind != "power" or power_cmd.value is not True or value_cmd.kind not in ("value", "mode"):
                continue
            powered = [t for t in power_cmd.rest if t not in _PRONOUN]
            valued = [t for t in value_cmd.rest if t not in _PRONOUN]
            if powered and valued and powered != valued:
                return None                        # two targets ("turn on the fan and set the light to 40%"): not this shape
            xs = valued or powered
            if not xs:
                return None
            scored = self._ranked(xs, reg)
            if not scored:
                return None
            top = scored[0][0]
            runner = max((sc for sc, d in scored if sc < top - 1e-9), default=0.0)
            n_top = sum(1 for sc, _ in scored if sc >= top - 1e-9)     # a tie at the top is ambiguity, whatever the runner-up
            if top >= self.cfg.fast_threshold and (n_top > 1 or top - runner < self.cfg.fast_margin) and self.cfg.deterministic_fixes:
                tied = [d for d in self._tied(scored, top, objs=True) if self._call_for(value_cmd, d)]
                if len(tied) > 1:
                    res = _fall("ambiguous", "value", [(d.endpoint_id, round(sc, 3)) for sc, d in scored[:5]], top)
                    res.ambiguous = [d.endpoint_id for d in tied]
                    return res
            if top < self.cfg.fast_threshold or top - runner < self.cfg.fast_margin:
                return None
            d = scored[0][1]
            tool_args = self._call_for(value_cmd, d)
            if tool_args is None and self.cfg.deterministic_fixes and role != "guest" and says_name(xs, d):
                return self._no_setting(value_cmd, d, top, [(d.endpoint_id, top)])
            if tool_args is None or _is_off_like(tool_args[1]):
                return None
            if d.cap("power") is None or d.cap("power").kind != "actuator" or d.cap("power").type != "bool":
                return None
            if role == "guest":
                return Resolution(DENIED, reason="guest_cannot_control", intent="value", candidates=[(d.endpoint_id, top)], confidence=top)
            pow_args = {"endpoint_id": d.endpoint_id, "capability": "power", "value": True}
            val_args = {"endpoint_id": d.endpoint_id, "capability": tool_args[0], "value": tool_args[1]}
            perr, pclean = validate_call(reg, "set_state", pow_args)
            verr, vclean = validate_call(reg, "set_state", val_args)
            if perr or verr:
                return None
            calls = [{"tool": "set_state", "args": pclean}, {"tool": "set_state", "args": vclean}]
            shown = f"{tool_args[1]}%" if tool_args[0] == "brightness" else f"{tool_args[0]} {tool_args[1]}"
            return Resolution(PLAN, calls, f"{d.name} on, {shown}.", top, "compound_power_value", "value",
                              [(d.endpoint_id, top)])
        return None
