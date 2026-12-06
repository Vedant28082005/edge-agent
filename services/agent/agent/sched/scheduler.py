"""The scheduler: picks the cheapest sufficient route for a turn and records one trace per turn.

    1. fast path   deterministic resolver (no LLM)      -> executor.run_calls   (flag `fast_path`)
    2. router      perception questions, cost ladder    -> read_sensor via the executor, or a vision backend  (flag `router`)
    3. LLM         the planner loop in `ChatService`    (always the last rung; this module only returns None for it)

Everything that touches a device goes through `Executor.run_calls` / `run_call`: the same validation against the live
registry, the same budgets, `needs_confirmation` policy, gateway-minted `confirmation_token` handling (the agent recomputes
the action hash), verify / settle_s handling and action log as an LLM plan. Nothing here can add a tool: the five tools are
fixed in `hub_client.TOOLS`, and the router's sensor source is `read_sensor`."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from ..devices import DeviceRegistry
from ..events import Event, EventBus
from ..executor import CallOutcome, Executor, UNKNOWN_READING
from ..devices import Device
from ..render import (LIST_MAX, ambient_clarifying_text, ambient_proposal_text, describe_outcomes, describe_question, describe_reads, join_names,
                      which_one_text)
from ..reply import capability_text
from ..util import clean_label
from ..reqctx import ReqCtx
from ..schema import (ambient_default_call, ambient_domain_devices, ambient_request_signal, ensure_power_dependency,
                      is_short_confirmation, validate_call)
from ..scope import UNRESTRICTED, Scope
from ..store import Store
from ..views import ScopedViews
from .comfort import NOTHING, comfort_offer, comfort_request, offer_text
from .config import SchedConfig
from .intents import is_identity_intent, is_list_intent, smalltalk_kind
from .grammar import ConstraintCache, ConstraintSchema, make_backend
from .memory import MemoryWindow
from .prefix import PrefixTracker
from .resolver import DENIED, PLAN, RELATIVE_PENDING, FastPathResolver
from .text import FILLER, PREP, normalise, score_device, stem, strip_polite
from .router import CostRouter, snapshot_question
from .trace import RAW_TRUNC, TRACE_EVENT, TurnTrace

log = logging.getLogger("agent.sched")

GUEST_DENIED_TEXT = "Guests can't control devices."
SMALLTALK_TEXT = {"thanks": "You're welcome!",
                  "joke": "Why did the light bulb go back to school? It wanted to be a little brighter, don't you think?"}
IDENTITY_TEXT = ("I'm your smart-home assistant: I can control your lights, fans, locks and other devices, run scenes, "
                 "and tell you what's on.")


@dataclass
class Routed:
    outs: list = field(default_factory=list)
    say: str = ""
    text: str | None = None            # a complete answer (skips compose_final), e.g. a sensor reading or a denial
    note: str = ""                     # appended to whatever the reply is (what a group action left out)
    sse_route: str = "fast"            # fast | sensor | vlm  (SSE `route` enum fast|llm|sensor|vlm; `vision` is legacy, never emitted)


class Scheduler:
    def __init__(self, cfg: SchedConfig, registry: DeviceRegistry, executor: Executor | None, store: Store, bus: EventBus,
                 views: ScopedViews | None = None) -> None:
        self.cfg, self.registry, self.executor, self.store, self.bus = cfg, registry, executor, store, bus
        self.views = views or ScopedViews(registry)
        self.resolver = FastPathResolver(cfg)
        self.router = CostRouter(cfg)
        self.constraints = ConstraintCache()
        self.memory = MemoryWindow(store, cfg.window_tokens, cfg.summary_tokens, max_messages=cfg.window_messages)
        self.prefix = PrefixTracker()
        self.by_route: dict[str, dict] = {}
        self.guarded: set[str] = set()      # (S15 A3) req_ids of turns that follow an unanswered clarification: the model may not write
        self._sync_executor()
        self.model_name = None             # async () -> str | None: the LLM's name (config, else llama-server /props); set by Agent

    # ------------------------------------------------------------------------------------------ flags
    def set_flags(self, **flags: bool) -> None:
        for k, v in flags.items():
            if k not in SchedConfig.ABLATION + SchedConfig.S15_FLAGS or not isinstance(v, bool):
                raise ValueError(f"not an ablation flag: {k}")
            setattr(self.cfg, k, v)
        self._sync_executor()

    def _sync_executor(self) -> None:
        if self.executor is not None and hasattr(self.executor, "read_after_write"):
            self.executor.read_after_write = bool(self.cfg.deterministic_fixes)      # (S15 v23) reads wait for a pending write

    def schema(self, scope: Scope = UNRESTRICTED) -> ConstraintSchema:
        """Decoding schema for this scope: the full registry for an unrestricted caller, otherwise only its own endpoints,
        rooms and scenes. Keyed on the hub's `registry_version` (content hash when the hub sent none)."""
        return self.constraints.get(self.views.get(scope).registry, None, "" if not scope.restricted else scope.key,
                                    self.cfg.say_max_tokens if self.cfg.allow_say else 0, self.cfg.chat_route,
                                    self.cfg.compact_json)

    def aliases(self, scope: Scope = UNRESTRICTED):
        """(S8i) The same scope's alias map, from the same cache entry as `schema` -- so the planner's decode and the
        prompt's device list always agree on what e.g. "e3" means."""
        return self.schema(scope).aliases

    def new_trace(self, ctx: ReqCtx) -> TurnTrace:
        return TurnTrace(ctx.req_id, flags=self.cfg.flags(), route_mode=self.cfg.route_mode, s15=self.cfg.s15_flags())

    # ------------------------------------------------------------------------------------------ routing
    async def route(self, ctx: ReqCtx, text: str, trace: TurnTrace) -> Routed | None:
        """A finished non-LLM answer, or None when the LLM must take the turn."""
        if is_identity_intent(text) and self.cfg.allows_fast("identity"):   # a fixed capability line: never a device read
            return await self._identity(trace, self.views.get(ctx.scope).registry)
        kind = smalltalk_kind(text) if self.cfg.deterministic_fixes else None
        if kind is not None and not (kind == "capability" and self.cfg.allows_fast("list")):
            return self._smalltalk(ctx, kind, trace)
        offered = await self._comfort(ctx, text, trace)
        if offered is not None:
            return offered
        if self.cfg.deterministic_fixes and ctx.role != "guest":
            asked = self._ask_which(ctx, text, trace)
            if asked is not None:
                return asked
        if self.executor is None:
            return None
        if self.cfg.fast_path and self.cfg.route_mode != "llm_first":
            r = await self._fast(ctx, text, trace)
            if r is not None:
                return r
        if self.cfg.router:
            return await self._perception(ctx, text, trace)
        return None

    def _view(self, ctx: ReqCtx) -> DeviceRegistry:
        """What the resolver may see: the caller's scope, and only the device "it" stands for when that is all the text refers to."""
        reg = self.views.get(ctx.scope).registry          # scoped: the resolver cannot even name an out-of-scope device or scene
        ep = getattr(ctx, "it_ep", None)
        if ep in reg.devices:
            return DeviceRegistry({ep: reg.devices[ep]}, reg.version, reg.generation, reg.list_version, {}, reg.scenes_known)
        return reg

    def _smalltalk(self, ctx: ReqCtx, kind: str, trace: TurnTrace) -> Routed:
        reg = self.views.get(ctx.scope).registry
        trace.fast_reason, trace.confidence = "smalltalk_" + kind, 1.0
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        if kind == "greet":
            return Routed(text=f"Hello! {capability_text(reg)} What would you like?")
        return Routed(text=SMALLTALK_TEXT.get(kind) or capability_text(reg))

    async def _comfort(self, ctx: ReqCtx, text: str, trace: TurnTrace) -> Routed | None:
        """(v26) "I'm cold" / "it's too dark": a fixed offer, no model and no write; `answer_comfort` acts on the reply.
        The only device I/O is one `get_state` per cover that "close" would be offered for, so that a cover that is already
        closed is not offered."""
        cfg = self.cfg
        if not (cfg.deterministic_fixes and cfg.fast_path and cfg.route_mode != "llm_first") or self.executor is None:
            return None
        reg = self.views.get(ctx.scope).registry
        found = comfort_request(text, reg)
        if found is None or not reg.devices:
            return None
        kind, room = found
        trace.fast_reason, trace.confidence = "comfort_" + kind, 1.0
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        if ctx.role == "guest":
            trace.route, trace.outcome = "denied", "denied"
            return Routed(text=GUEST_DENIED_TEXT)
        options = comfort_offer(kind, room, reg)
        offered_first = options
        options = await self._still_to_do(ctx, options)
        if not options:
            done = [d.name for d, _ in offered_first]
            if done:                                         # everything it could do is already done
                return Routed(text=f"{', '.join(done)} {'is' if len(done) == 1 else 'are'} already closed. {NOTHING[kind]}")
            return Routed(text=NOTHING[kind])
        eps = [d.endpoint_id for d, _ in options]
        self.store.set_pending(ctx.user_id, ctx.session_id, {"kind": "comfort", "eps": eps,
                                                             "calls": {d.endpoint_id: call for d, call in options}})
        trace.candidates = [[e, 1.0] for e in eps[:5]]
        if len(options) > 1:
            self.executor.metrics.ambient_clarifications += 1
            trace.outcome = "clarify"
        return Routed(text=offer_text(options, reg))

    async def _still_to_do(self, ctx: ReqCtx, options: list) -> list:
        """Drop an offer to close a cover that already holds that position. A cover that cannot be read stays offered."""
        keep = []
        for d, call in options:
            a = call["args"]
            if a["capability"] == "position":
                out = await self.executor.run_call(ctx, "get_state", {"endpoint_id": d.endpoint_id})
                states = out.result.get("states") if out.ok and isinstance(out.result, dict) else None
                cur = states[0].get("values", {}).get("position") if states and isinstance(states[0], dict) else None
                if isinstance(cur, (int, float)) and not isinstance(cur, bool) and cur == a["value"]:
                    continue
            keep.append((d, call))
        return keep

    async def answer_comfort(self, ctx: ReqCtx, text: str, pending: dict, trace: TurnTrace | None) -> Routed | None:
        """(v26) The reply to a comfort offer. Only the offered call(s) can run: "yes" to a single offer, or the name of one of
        several. "no" drops it; any other message is a new one (None)."""
        reg = self.views.get(ctx.scope).registry
        devs = [reg.devices[e] for e in pending.get("eps", []) if e in reg.devices]
        if not devs or self.executor is None or ctx.role == "guest":
            return None
        toks = [t for t in strip_polite(normalise(text)).split() if t not in FILLER]
        yes = bool(toks) and len(toks) <= 3 and is_short_confirmation(" ".join(toks))
        if toks and set(toks) <= self._CANCEL:
            return Routed(text="OK, cancelled. Nothing was changed.")
        chosen = devs if yes and len(devs) == 1 else self.pick_candidates(text, devs)
        if len(chosen) != 1:
            if len(devs) == 1:
                return None
            question = ambient_clarifying_text("comfort", reg, devs)
            if yes:
                self.store.set_pending(ctx.user_id, ctx.session_id, pending)
                return Routed(text=question)
            if comfort_request(text, reg) is not None:
                return None                                     # a different complaint replaces this one
            return self.unanswered(ctx, text, pending, reg, devs, question)
        calls = ensure_power_dependency([pending["calls"][chosen[0].endpoint_id]], reg)
        ctx.reason = f"user accepted a comfort offer: {text[:80]}"
        if trace is not None:
            trace.route, trace.sse_route, trace.source, trace.fast_reason = "fast", "fast", "fast_path", "comfort_accept"
            trace.note_calls(calls)
        outs = await self.executor.run_calls(ctx, calls)
        return Routed(outs=outs, say=describe_outcomes(outs, reg))

    async def _fast(self, ctx: ReqCtx, text: str, trace: TurnTrace) -> Routed | None:
        reg = self._view(ctx)
        allow = self.cfg.allows_fast                       # route_mode / fast_intents: an intent not allowed goes to the LLM
        if getattr(ctx, "it_resolved", False):             # (S15 v23) "it" was resolved from the last turn: "make it brighter" is deterministic
            base = allow
            allow = lambda intent: intent == "relative" or base(intent)       # noqa: E731
        if is_list_intent(text):
            return await self._list(ctx, trace, reg) if allow("list") else None
        status = self.resolver.resolve_status(text, reg)
        if status is not None:
            return await self._status(ctx, status, trace, reg) if allow("status") else None
        question = self.resolver.resolve_question(text, reg)
        if question is not None:
            return await self._question(ctx, question, trace, reg) if allow("status") else None
        res = self.resolver.resolve(text, reg, ctx.role, reg.scene_names())
        if res.status in (PLAN, DENIED, RELATIVE_PENDING) and not allow(self._intent_of(res)):
            trace.fast_reason = f"intent_{self._intent_of(res)}_to_llm"
            return None
        trace.fast_reason, trace.confidence = res.reason, round(res.confidence, 3)
        trace.candidates = [list(c) for c in res.candidates]
        if res.status == DENIED:
            self.store.log_action(user_id=ctx.user_id, req_id=ctx.req_id, trigger_kind=ctx.trigger.kind, trigger_ref=None,
                                  reason="fast path: guest may not control devices", tool="set_state", args=None,
                                  status="denied_guest", ok=False, detail={"candidates": trace.candidates})
            trace.route, trace.sse_route, trace.source, trace.outcome = "denied", "fast", "fast_path", "denied"
            return Routed(text=GUEST_DENIED_TEXT)
        if res.status == RELATIVE_PENDING:
            r = await self._relative(ctx, res, trace)
            if r is not None:
                return r
            trace.fast_reason = "relative_state_unavailable"
            return None                                     # cannot compute a target safely: let the LLM take it
        if res.status != PLAN:
            if res.unknown and ctx.role != "guest" and allow("command"):
                trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
                return Routed(text=self._unknown_text(res.unknown, reg))
            if res.reason == "relative":
                return None      # an explicit relative command word (e.g. "brighter") overlapping an ambient word
                                 # ("too bright") is a real command the resolver already recognised, never a complaint
            return await self._ambient(ctx, text, trace, reg) if allow("ambient") else None
        ctx.reason = f"user request (fast path): {text[:80]}"
        trace.note_calls(res.calls)
        outs = await self.executor.run_calls(ctx, res.calls)
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        return Routed(outs=outs, say=res.say, note=" ".join(res.skipped))

    # ------------------------------------------------------------------------------------------ ambiguity (S15 A3)
    def _ask_which(self, ctx: ReqCtx, text: str, trace: TurnTrace) -> Routed | None:
        """A singular reference ("the light") that matches more than one device in scope: ask which one, in every path
        (this runs before the fast path AND before the LLM), and remember the question so the answer ("light2") is
        resolved deterministically against exactly these candidates. "All the lights" never gets here (that is a group)."""
        reg = self._view(ctx)
        if is_list_intent(text) or is_identity_intent(text) or not reg.devices:
            return None
        res = self.resolver.resolve(text, reg, ctx.role, reg.scene_names())
        eps = [e for e in res.ambiguous if e in reg.devices]
        if len(eps) < 2:
            return None
        devs = [reg.devices[e] for e in eps]
        self.store.set_pending(ctx.user_id, ctx.session_id, {"kind": "disambig", "text": text, "eps": eps})
        trace.fast_reason, trace.confidence = "ambiguous_ask", round(res.confidence, 3)
        trace.candidates = [[e, 1.0] for e in eps[:5]]
        trace.route, trace.sse_route, trace.source, trace.outcome = "fast", "fast", "fast_path", "clarify"
        return Routed(text=which_one_text(devs))

    _ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3}
    _ALL_WORDS = frozenset({"both", "all", "every", "each", "everything", "either"})

    def pick_candidates(self, text: str, devs: list[Device]) -> list[Device]:
        """Which of the devices we just asked about the user's answer names: one (by exact name, name words, room, or
        ordinal) or all of them ("both"). [] when the answer is not an answer to that question."""
        toks = strip_polite(normalise(text)).split()
        if not toks or len(toks) > 6:
            return []
        if toks[-1] in ("one", "ones"):
            toks = toks[:-1]
        if set(toks) & self._ALL_WORDS and len([t for t in toks if t not in FILLER | PREP | self._ALL_WORDS | {"of", "them"}]) == 0:
            return list(devs)
        ordinal = [self._ORDINALS[t] for t in toks if t in self._ORDINALS]
        if len(ordinal) == 1 and ordinal[0] < len(devs) and len(toks) <= 3:
            return [devs[ordinal[0]]]
        words = [t for t in toks if t not in FILLER and t not in PREP]
        if not words:
            return []
        exact = [d for d in devs if [stem(t) for t in normalise(d.name).split()] == [stem(t) for t in words]]
        if len(exact) == 1:
            return exact
        xs = [stem(t) for t in words]
        scored = sorted(((sc, d) for d in devs for sc, ident in (score_device(xs, d),) if sc > 0), key=lambda t: (-t[0], t[1].endpoint_id))
        if not scored or scored[0][0] < self.cfg.fast_threshold:
            return []
        top = scored[0][0]
        tied = [d for sc, d in scored if sc >= top - 1e-9]
        runner = max((sc for sc, d in scored if sc < top - 1e-9), default=0.0)
        return tied if len(tied) == 1 and top - runner >= 0.05 else []

    async def answer_which(self, ctx: ReqCtx, text: str, pending: dict, trace: TurnTrace | None) -> Routed | None:
        """The user's reply to `_ask_which`: re-run the ORIGINAL request against just the chosen device(s), through the same
        resolver, validation and executor as any command. The reply is composed from what was really commanded. None when
        the reply names none of the candidates (it is a new message; the caller carries on as usual)."""
        reg = self.views.get(ctx.scope).registry
        devs = [reg.devices[e] for e in pending.get("eps", []) if e in reg.devices]
        chosen = self.pick_candidates(text, devs)
        if not chosen:
            return self.unanswered(ctx, text, pending, reg, devs, which_one_text(devs) if devs else "Which device do you mean?")
        if self.executor is None:
            return None
        calls: list[dict] = []
        says: list[str] = []
        for d in chosen:
            sub = DeviceRegistry({d.endpoint_id: d}, reg.version, reg.generation, reg.list_version, {}, reg.scenes_known)
            res = self.resolver.resolve(str(pending.get("text") or ""), sub, ctx.role, ())
            if res.status == DENIED:
                return Routed(text=GUEST_DENIED_TEXT)
            if res.status == PLAN and not res.calls and res.say:
                return Routed(text=res.say)                      # e.g. the value is out of range for the chosen device
            if res.status != PLAN or not res.calls:
                return None
            calls += res.calls
            says.append(res.say)
        ctx.reason = f"user request (clarified): {str(pending.get('text'))[:80]}"
        if trace is not None:
            trace.route, trace.sse_route, trace.source, trace.fast_reason = "fast", "fast", "fast_path", "disambiguated"
            trace.candidates = [[d.endpoint_id, 1.0] for d in chosen]
            trace.note_calls(calls)
        outs = await self.executor.run_calls(ctx, calls)
        return Routed(outs=outs, say=" ".join(says))

    _CANCEL = frozenset({"cancel", "nevermind", "never", "mind", "no", "nope", "nah", "stop", "forget", "skip", "nothing"})
    MAX_REASKS = 2

    def unanswered(self, ctx: ReqCtx, text: str, pending: dict, reg: DeviceRegistry, devs: list[Device], question: str) -> Routed | None:
        """(S15 A3) The reply to a clarification did not pick any of its options. "cancel"/"no": drop it. A new, recognisable request
        (or a long message): let it through, but this turn is `guarded` -- the model may not execute a write on it. Anything else (a
        name that is not an option, "light2" for Light / Test light): ask again with the same options, at most `MAX_REASKS` times."""
        toks = strip_polite(normalise(text)).split()
        if toks and set(toks) <= self._CANCEL:
            return Routed(text="OK, cancelled. Nothing was changed.")
        if len(toks) > 6 or not toks:
            self.guarded.add(ctx.req_id)
            return None
        res = self.resolver.resolve(text, reg, ctx.role, reg.scene_names())
        if res.status in (PLAN, DENIED, RELATIVE_PENDING) or res.ambiguous:
            self.guarded.add(ctx.req_id)
            return None
        tries = int(pending.get("tries", 0)) + 1
        if tries > self.MAX_REASKS:
            return Routed(text="OK, I'll leave that. Tell me again with the device name.")
        self.store.set_pending(ctx.user_id, ctx.session_id, {**pending, "tries": tries})
        return Routed(text=f"I don't see \"{clean_label(text, 24)}\" among those. {question}")

    async def answer_ambient_choice(self, ctx: ReqCtx, text: str, pending: dict, trace: TurnTrace | None) -> Routed | None:
        """(S15 C4) The reply to a comfort question that named several devices ("Which one do you mean: Thermostat or Fan?"): the
        named one gets the comfort action (the user chose; nothing is guessed). A bare yes cannot choose, so it asks again."""
        reg = self.views.get(ctx.scope).registry
        devs = [reg.devices[e] for e in pending.get("eps", []) if e in reg.devices]
        question = ambient_clarifying_text(pending.get("domain", ""), reg, devs)
        if len(devs) < 2 or self.executor is None:
            return None
        chosen = self.pick_candidates(text, devs)
        if len(chosen) != 1:
            if not chosen and set(strip_polite(normalise(text)).split()) <= {"yes", "yeah", "yep", "ok", "okay", "sure"}:
                self.store.set_pending(ctx.user_id, ctx.session_id, pending)
                return Routed(text=question)
            return self.unanswered(ctx, text, pending, reg, devs, question)
        call = ambient_default_call(pending["domain"], pending["direction"], chosen[0])
        if call is None:
            return None
        calls = ensure_power_dependency([call], reg)
        if trace is not None:
            trace.route, trace.sse_route, trace.source, trace.fast_reason = "fast", "fast", "fast_path", "ambient_choice"
            trace.note_calls(calls)
        outs = await self.executor.run_calls(ctx, calls)
        return Routed(outs=outs, say=describe_outcomes(outs, reg))

    async def filter_reads_reply(self, ctx: ReqCtx, text: str, outs: list, reg: DeviceRegistry, say: str) -> str:
        """"which devices are on right now?" answered by the LLM path: whatever reads the model made, the reply lists only the
        devices that are on (fetching the rooms' states itself when the model did not)."""
        flt = self.resolver.on_off_filter(text, reg)
        if flt is None or self.executor is None:
            return say
        expect, eps = flt
        seen = {st.get("endpoint_id") for o in outs if o.ok and o.tool == "get_state" for st in (o.result.get("states") or [])
                if isinstance(st, dict)}
        rooms = sorted({reg.devices[e].room for e in eps if e in reg.devices and e not in seen})
        if rooms:                                              # the model read only part of what the question covers
            outs = outs + await self.executor.run_calls(ctx, [{"tool": "get_state", "args": {"room": r}} for r in rooms])
        return describe_question(outs, reg, ("list", "power", expect, eps)) or say

    @staticmethod
    def _intent_of(res) -> str:
        """The `fast_intents` name of a resolver result: compound | set_value | relative | command."""
        if res.reason == "compound_power_value":
            return "compound"
        if res.status == RELATIVE_PENDING or res.intent == "relative":
            return "relative"
        return "set_value" if res.intent in ("value", "mode") else "command"

    @staticmethod
    def _unknown_text(name: str, reg: DeviceRegistry) -> str:
        """"I don't see a kitchen fan. I can control: Test light." -- real device names only, never acts on a guess."""
        names = sorted({d.name for d in reg.devices.values() if any(c.kind == "actuator" for c in d.caps)})
        art = "an" if name[:1] in "aeiou" else "a"
        if not names:
            return f"I don't see {art} {name}."
        return f"I don't see {art} {name}. I can control: {join_names(names, 8)}."

    async def _identity(self, trace: TurnTrace, reg: DeviceRegistry | None = None) -> Routed:
        """"who are you" / "what is the llm name": the fixed capability line plus the model's name when it is known."""
        name = ""
        if self.model_name is not None:
            try:
                name = clean_label(await self.model_name(), 48)
            except Exception:                                  # a failed /props lookup only drops the name
                log.warning("model name lookup failed", exc_info=True)
        trace.fast_reason, trace.confidence = "identity", 1.0
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        base = capability_text(reg) if reg is not None else IDENTITY_TEXT
        return Routed(text=f"{base} I run on {name}." if name else base)

    async def _list(self, ctx: ReqCtx, trace: TurnTrace, reg: DeviceRegistry) -> Routed:
        """"devices" / "list devices" / "what can you control": `list_devices`, then one `get_state` per room of the (at most
        `LIST_MAX`) devices shown so the reply can say on/off and the level. No LLM."""
        trace.fast_reason, trace.confidence = "list_devices", 1.0
        calls: list[dict] = [{"tool": "list_devices", "args": {}}]
        shown = sorted(reg.devices.values(), key=lambda d: (d.room.lower(), d.name.lower(), d.endpoint_id))[:LIST_MAX]
        for room in dict.fromkeys(d.room for d in shown):
            calls.append({"tool": "get_state", "args": {"room": room}})
        trace.note_calls(calls)
        outs = await self.executor.run_calls(ctx, calls)
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        return Routed(outs=outs, text=describe_reads(outs, reg) or "I don't have a device list yet.")

    async def _status(self, ctx: ReqCtx, status, trace: TurnTrace, reg: DeviceRegistry) -> Routed:
        """(S8j) "what is the device status?" -- a question, answered with get_state and no LLM, never a write."""
        trace.fast_reason, trace.confidence = status.reason, round(status.confidence, 3)
        trace.candidates = [list(c) for c in status.candidates]
        trace.note_calls(status.calls)
        outs = await self.executor.run_calls(ctx, status.calls)
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        return Routed(outs=outs, text=describe_reads(outs, reg) or "I don't have a reading for that yet.")

    async def _question(self, ctx: ReqCtx, res, trace: TurnTrace, reg: DeviceRegistry) -> Routed:
        """(S8l) "is the ceiling light on?" / "how bright is the lamp?" / "is anything on?" -- a yes/no or
        single-capability question, answered with get_state and no LLM, never a write."""
        trace.fast_reason, trace.confidence = res.reason, round(res.confidence, 3)
        trace.candidates = [list(c) for c in res.candidates]
        trace.note_calls(res.calls)
        outs = await self.executor.run_calls(ctx, res.calls)
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        text = describe_question(outs, reg, res.question) if res.question else ""
        return Routed(outs=outs, text=text or "I don't have a reading for that yet.")

    async def _ambient(self, ctx: ReqCtx, text: str, trace: TurnTrace, reg: DeviceRegistry) -> Routed | None:
        """(S8j) "it's dark/bright/hot/cold/stuffy in here", no device named: act without the LLM when exactly one
        device in that domain can answer and has the capability the direction needs; ask (naming real devices) when
        more than one could; None (fall through to the router/LLM) for anything else, including a domain no device
        in scope can answer at all."""
        sig = ambient_request_signal(text, reg)
        if sig is None:
            return None
        domain, direction = sig
        wide = self.cfg.chat_route
        devs = ambient_domain_devices(reg, domain, direction, wide)
        if not devs:
            return None
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        if len(devs) > 1:
            self.executor.metrics.ambient_clarifications += 1
            self.store.set_pending(ctx.user_id, ctx.session_id, {"domain": domain, "direction": direction, "wide": wide,
                                                                 "eps": [d.endpoint_id for d in devs]})
            return Routed(text=ambient_clarifying_text(domain, reg, devs if wide else None))
        call = ambient_default_call(domain, direction, devs[0])
        if call is None:
            return None
        if self.cfg.chat_route:                       # (S15 C4) never a silent action on a guess: propose, act on a "yes"
            self.store.set_pending(ctx.user_id, ctx.session_id, {"domain": domain, "direction": direction, "wide": wide})
            return Routed(text=ambient_proposal_text(call, devs[0]))
        calls = ensure_power_dependency([call], reg)
        trace.note_calls(calls)
        outs = await self.executor.run_calls(ctx, calls)
        return Routed(outs=outs, say=describe_outcomes(outs, reg))

    async def _relative(self, ctx: ReqCtx, res, trace: TurnTrace) -> Routed | None:
        """"raise the fan speed by 2": the resolver named the endpoint and capability but never reads live state
        (no I/O there), so this fetches the current value with the same `get_state` tool the executor always uses,
        computes and clamps the new value against the capability's own announced range, then runs it through the
        ordinary `set_state` path (including the generic power-dependency rule). Returns None (fall through to the
        LLM) only when the current value genuinely cannot be read or the capability has no usable range -- never a
        guess."""
        ep, cap_id, direction, amount, pct = res.relative
        trace.route, trace.sse_route, trace.source = "fast", "fast", "fast_path"
        out_get = await self.executor.run_call(ctx, "get_state", {"endpoint_id": ep})
        if not out_get.ok:
            return Routed(outs=[out_get], say="")
        states = out_get.result.get("states") or []
        cur = states[0].get("values", {}).get(cap_id) if states else None
        d = self.registry.devices.get(ep)
        c = d.cap(cap_id) if d else None
        if not isinstance(cur, (int, float)) or isinstance(cur, bool) or c is None or c.min is None or c.max is None:
            return None
        if amount is None:
            step = max(1, round((c.max - c.min) * 0.1))
        else:
            step = amount * (c.max - c.min) / 100 if pct else amount
        target = max(c.min, min(c.max, cur + direction * step))
        if c.type == "int":
            target = int(round(target))
        err, clean = validate_call(self.registry, "set_state", {"endpoint_id": ep, "capability": cap_id, "value": target})
        if err:
            return None
        calls = ensure_power_dependency([{"tool": "set_state", "args": clean}], self.registry)
        outs = await self.executor.run_calls(ctx, calls)
        verb = "raised" if direction > 0 else "lowered"
        pct = "%" if c.min == 0 and c.max == 100 else ""
        shown = int(target) if c.type == "int" else target
        return Routed(outs=outs, say=f"{d.name} {verb} to {shown}{pct}.")

    async def _perception(self, ctx: ReqCtx, text: str, trace: TurnTrace) -> Routed | None:
        snaps = self._snapshot_refs(ctx, text)
        rooms = tuple(r for b in self.router.avail.backends for r in getattr(b, "camera_rooms", lambda: ())())
        dec = self.router.route(text, self.views.get(ctx.scope).registry, has_image=ctx.images > 0, role=ctx.role,
                                can_snapshot=frozenset(snaps), camera_rooms=rooms)
        if dec.kind == "other":
            return None
        trace.candidates = [c.__dict__ for c in dec.candidates]
        for src in dec.ladder:
            if src == "llm":
                break
            t0 = time.monotonic()
            if src == "sensor":
                if not self.cfg.allows_fast("status"):            # a sensor reading is a read-only question: the LLM's
                    continue
                ep, cap = dec.sensor
                out = await self.executor.run_call(ctx, "read_sensor", {"endpoint_id": ep, "capability": cap})
                ms = (time.monotonic() - t0) * 1000
                ok = out.ok and out.result.get("value") is not None
                self.router.observe(src, ms, ok)
                if ok:
                    trace.route, trace.sse_route, trace.source = "sensor", "sensor", "sensor"
                    return Routed(outs=[out], text=self._sensor_text(out), sse_route="sensor")
                trace.fallbacks.append(src)
                continue
            backend = next((b for b in self.router.avail.backends if b.supports(src)), None)
            if backend is None:
                continue
            # the caller's own images (RAM only, released when the turn ends); else, for the sources a backend serves from a camera, the snapshot
            # that `_snapshot_refs` authorised for this role and scope (each ref bound to the backend that built it). Never both.
            imgs = list(ctx.image_data) or ([snaps[src]] if src in snaps else [])
            ask = snapshot_question(dec.kind, src, text) if src in snaps and not ctx.image_data else text
            ans = await backend.answer(src, ask, imgs)
            if ans.busy:                                         # queue_full / camera unusable: not a failure, try the next rung
                trace.fallbacks.append(f"{src}:busy")
                continue
            self.router.observe(src, ans.latency_ms or (time.monotonic() - t0) * 1000, ans.ok)
            if ans.ok and ans.text:
                kind = src.split("_")[0]                                  # vlm
                trace.route, trace.sse_route, trace.source = kind, kind, src
                return Routed(text=ans.text, sse_route=kind)
            trace.fallbacks.append(src)
        return None

    def _snapshot_refs(self, ctx: ReqCtx, text: str) -> dict:
        """{router source: SnapshotRef} for the camera snapshots the backends allow THIS caller to take (role and room
        checked in each backend's `snapshot_source`), only when no image is attached. Each ref is bound to the backend that
        built it (its `SNAPSHOT_SOURCES`): one node's source id is never handed to another.
        Guests never; a backend without the check, or any doubt, adds nothing (fail closed)."""
        if ctx.image_data or ctx.images > 0 or ctx.role == "guest" or ctx.trigger.guest:
            return {}
        out: dict = {}
        for b in self.router.avail.backends:
            check, serves = getattr(b, "snapshot_source", None), getattr(b, "SNAPSHOT_SOURCES", ())
            if check is None or not serves:
                continue
            ref = check(ctx.role, ctx.scope, text)
            if ref is not None:
                out.update({src: ref for src in serves if src not in out})
        return out

    def _sensor_text(self, out: CallOutcome) -> str:
        r = out.result
        d = self.registry.devices.get(r.get("endpoint_id"))
        val = r.get("value")
        if val == UNKNOWN_READING:
            who = f"{d.name} in {d.room}" if d else "That sensor"
            return f"{who}: {r.get('capability')} is unknown (no current reading)."
        shown = ("yes" if val else "no") if isinstance(val, bool) else val
        unit = f" {r['unit']}" if r.get("unit") and not isinstance(val, bool) else ""
        who = f"{d.name} in {d.room}" if d else "That sensor"
        stale = " (the reading may be out of date)" if r.get("stale") else ""
        return f"{who}: {r.get('capability')} is {shown}{unit}{stale}."

    # ------------------------------------------------------------------------------------------ LLM bookkeeping
    def note_llm(self, trace: TurnTrace, prefix_hash: str, timings: dict, constrained: bool, raw: str = "",
                 roster_hash: str = "", step: str = "plan", ms: float | None = None) -> None:
        obs = self.prefix.observe(prefix_hash, timings)
        trace.llm_calls += 1
        trace.prefix_hash = prefix_hash
        trace.roster_hash = roster_hash
        trace.prompt_tokens += int(timings.get("prompt_n") or 0)
        trace.cached_tokens += int(timings.get("cache_n") or 0)
        trace.generated_tokens += int(timings.get("predicted_n") or 0)
        trace.prompt_eval_tokens += int(timings.get("prompt_n") or 0)
        trace.cache_hit_tokens += int(timings.get("cache_n") or 0)
        trace.steps.append({"step": step, "prompt_n": int(timings.get("prompt_n") or 0), "cache_n": int(timings.get("cache_n") or 0),
                            "predicted_n": int(timings.get("predicted_n") or 0),
                            "ms": round(ms if ms is not None else float(timings.get("prompt_ms") or 0) + float(timings.get("predicted_ms") or 0), 1)})
        if trace.cache_hit is None:                      # the first request of the turn decides; totals are in cached_tokens
            trace.cache_hit = obs.cache_hit
        if step == "plan":
            trace.constrained = constrained
            trace.llm_raw = (raw or "")[:RAW_TRUNC]

    # ------------------------------------------------------------------------------------------ trace out
    def emit(self, ctx: ReqCtx, trace: TurnTrace) -> None:
        if trace._emitted:
            return
        trace._emitted = True
        trace.finish()
        d = trace.as_dict()
        agg = self.by_route.setdefault(trace.route, {"n": 0, "total_ms": 0})
        agg["n"] += 1
        agg["total_ms"] += trace.latency_ms
        self.store.log_trace(user_id=ctx.user_id if ctx.trigger.is_user else None, req_id=ctx.req_id,
                             route=trace.route, detail=d)
        try:
            self.bus.publish(Event(TRACE_EVENT, d, source="sched", user_id=ctx.user_id if ctx.trigger.is_user else None))
        except RuntimeError:                                         # no running loop (sync tests)
            pass

    def stats(self) -> dict:
        return {"flags": self.cfg.flags(), "constraint_backend": self.cfg.constraint_backend,
                "routes": {k: {"n": v["n"], "avg_ms": round(v["total_ms"] / v["n"], 1)} for k, v in self.by_route.items()},
                "costs": self.router.costs.snapshot(),
                "constraint_cache": {"builds": self.constraints.builds, "hits": self.constraints.hits,
                                     "key": (self.constraints.current.key if self.constraints.current else "")},
                "prefix": self.prefix.stats()}
