"""Wires the agent together: hub client + event stream, registry cache, prompt builder, schema cache, planner, executor,
chat service, event bus, stub rules engine, store."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict

import httpx

from .chat import ChatService
from .confirmations import ConfirmationManager
from .config import AgentConfig
from .devices import DeviceRegistry, RegistryLoader
from .events import (HUB_NODE_STATUS, HUB_REGISTRY_CHANGED, HUB_SETTLE_TIMEOUT, HUB_SETTLED, HUB_STATE, USER_MESSAGE,
                     Event, EventBus, RulesEngine)
from .executor import Executor, Metrics
from . import homebench
from .hub_client import HubEventStream, HubUnavailable, McpClient
from .llm import Llm, LlmError
from .evring import EventRing, RingNotifier
from .notify import Notifier
from .planner import Planner
from .policy import Trigger
from .prompt import PromptBuilder
from .reqctx import Budget, ReqCtx
from .retention import retention_settings
from .scope import NOTHING, UNRESTRICTED, Scope
from .sched.config import SchedConfig
from .sched.grammar import make_backend
from .sched.nodes import build_backends, health_poll_loop
from .sched.scheduler import Scheduler
from .util import action_hash
from .settle import SettleTable
from .store import Store
from .util import read_secret_file
from .views import ScopedViews

log = logging.getLogger("agent")

RETRY_BASE_S, RETRY_MAX_S = 1.0, 30.0      # backoff for the hub registry and the prefix warm-up (neither ever gives up)
PRUNE_FIRST_DELAY_S = 300.0                # after start: lets the clock sync (a Pi has no battery clock by default)
PRUNE_PAUSE_S, PRUNE_BUSY_WAIT_S = 0.1, 2.0     # between batches; while a chat turn is running
LLM_CHECK_S = 15.0                         # how old /v1/health `llm_check` may get
SCOPE_MEMORY_S = 1800.0      # how long a user's last chat scope may serve an approved Retry the agent never saw


class Agent:
    def __init__(self, cfg: AgentConfig, llm: Llm, hub: McpClient | None = None, stream: HubEventStream | None = None,
                 store: Store | None = None, notifier: Notifier | None = None) -> None:
        self.cfg = cfg
        self.metrics = Metrics()
        self.ring = EventRing()
        self.notifier = notifier or RingNotifier(self.ring)
        self.retention = retention_settings(cfg.retention)
        self.store = store or Store(cfg.db_path, trace_cap=self.retention["max_traces"])
        self._prune_task: asyncio.Task | None = None
        self.llm_check: dict = {"ok": False, "latency_ms": None, "checked_at": None}
        self.llm_check_interval_s = LLM_CHECK_S
        self._llm_check_task: asyncio.Task | None = None
        self.prune_first_delay_s, self.prune_pause_s, self.prune_busy_wait_s = PRUNE_FIRST_DELAY_S, PRUNE_PAUSE_S, PRUNE_BUSY_WAIT_S
        self._bg: set[asyncio.Task] = set()
        self.mock = False
        self.node_clients: list = []
        self._health_task: asyncio.Task | None = None
        self._connect_task: asyncio.Task | None = None
        self._warm_task: asyncio.Task | None = None
        self._registry_loaded = False
        self.retry_base_s, self.retry_max_s = RETRY_BASE_S, RETRY_MAX_S
        self.registry = DeviceRegistry()
        self.bus = EventBus()
        self.llm = llm
        self.sched_cfg = SchedConfig.from_dict(cfg.sched)
        self.sched_cfg.constrained_decoding = self.sched_cfg.constrained_decoding and cfg.constrained
        self.llm.constrained = self.sched_cfg.constrained_decoding
        self.llm.constraint = make_backend(self.sched_cfg.constraint_backend)
        self.llm.prefix_cache, self.llm.id_slot = self.sched_cfg.prefix_cache, self.sched_cfg.id_slot
        self.hub = hub
        self.builder = PromptBuilder(self.registry, format=cfg.llm_format, say=self.sched_cfg.allow_say,
                                     assistant_name=cfg.assistant_name, generated=self.sched_cfg.generated_prompt, chat=self.sched_cfg.chat_route)
        self.views = ScopedViews(self.registry, self.builder)
        self._last_scope: OrderedDict[str, tuple[str, Scope, float]] = OrderedDict()    # user -> (role, scope, monotonic ts)
        self.loader = RegistryLoader(hub, self.registry, self._on_registry_changed) if hub else None
        self.confirmations = ConfirmationManager(cfg.confirmation_ttl_s)
        self.settles = SettleTable(self.notifier, cfg.settle_wait_s)
        self.executor = Executor(hub, self.registry, self.store, self.confirmations, self.settles, self.notifier,
                                 self.metrics) if hub else None
        schema_provider = self.hb_table if cfg.llm_format == "homebench" else self.plan_schema
        self.planner = Planner(llm, schema_provider, self.metrics, format=cfg.llm_format)
        self.sched = Scheduler(self.sched_cfg, self.registry, self.executor, self.store, self.bus, self.views)
        self.sched.model_name = self._model_name
        hb_table_provider = self.hb_table if cfg.llm_format == "homebench" else None
        self.chat = ChatService(self.registry, self.builder, self.planner, self.executor, self.store, self.metrics,
                                cfg.settle_wait_s, cfg.max_queued_turns, self.sched, self.views,
                                hb_table_provider) if self.executor else None
        self.rules = RulesEngine(self.store, self._run_rule_action)
        self.stream = stream
        self._wire_bus()

    # ------------------------------------------------------------------------------------------ construction
    @classmethod
    def from_config(cls, cfg: AgentConfig, llm: Llm, http: httpx.AsyncClient | None = None) -> "Agent":
        secret = read_secret_file(cfg.hub_secret_file)
        hub = McpClient(cfg.hub_url, secret, http)
        agent = cls(cfg, llm, hub)
        agent.node_clients = build_backends(agent.sched_cfg.nodes)          # none unless a node is enabled in sched.nodes
        for b in agent.node_clients:
            agent.sched.router.avail.register(b)
        agent.stream = HubEventStream(cfg.hub_url, secret, agent._on_hub_event, agent._on_hello,
                                      include_state=cfg.include_state_events)
        return agent

    def _wire_bus(self) -> None:
        self.rules.attach(self.bus)
        if self.chat:
            self.bus.subscribe(USER_MESSAGE, self.chat.on_user_message, "chat")
        self.bus.subscribe(HUB_REGISTRY_CHANGED, self._h_registry, "registry")
        self.bus.subscribe(HUB_NODE_STATUS, self._h_node_status, "node_status")
        self.bus.subscribe(HUB_SETTLED, self._h_settle, "settle")
        self.bus.subscribe(HUB_SETTLE_TIMEOUT, self._h_settle, "settle")

    async def _model_name(self) -> str:
        """The LLM's name for "what model are you": `llm_model` from config when set to something real, else llama-server's /props."""
        if self.cfg.llm_model and self.cfg.llm_model != "local":
            return self.cfg.llm_model
        props = getattr(self.llm, "props_model", None)
        return await props() if props else ""

    # ------------------------------------------------------------------------------------------ schema / prefix
    def plan_schema(self, scope: Scope = UNRESTRICTED) -> dict:
        """Constrained-decoding schema (+ GBNF) for a scope, rebuilt only when the hub's registry_version (else the registry's
        decoding-relevant content) changed."""
        return self.sched.schema(scope)

    def hb_table(self, scope: Scope = UNRESTRICTED) -> homebench.HomebenchTable:
        """homebench format's table, for the same scope the prompt was built for (`views.get(scope)`'s registry)."""
        return homebench.build_table(self.views.get(scope).registry)

    def set_flags(self, **flags: bool) -> None:
        """Runtime ablation switches (S10): fast_path, router, constrained_decoding, prefix_cache."""
        if "constrained" in flags:                       # v1 name of constrained_decoding
            flags["constrained_decoding"] = flags.pop("constrained")
        self.sched.set_flags(**flags)
        self.llm.constrained = self.sched_cfg.constrained_decoding
        self.llm.prefix_cache = self.sched_cfg.prefix_cache

    def _on_registry_changed(self) -> None:
        self._registry_loaded = True
        if self.builder.rebuild_prefix() and self.cfg.warm_prefix:
            if self._warm_task is not None:
                self._warm_task.cancel()          # it was warming bytes that no longer exist
            # (S8i) new prefix bytes: warm slot 0's KV cache before the first real turn
            self._warm_task = self._spawn(self._warm_until_done())
        self.plan_schema()

    async def _warm_until_done(self) -> None:
        """llama-server is often still loading the model when we start (power cycle): retry with backoff until it answers."""
        delay = self.retry_base_s
        while not await self._warm_prefix():
            await asyncio.sleep(delay)
            delay = min(self.retry_max_s, delay * 2)
            if self.builder.say and not self.builder.model_name:        # the lookup at start failed for the same reason
                try:
                    name = await self._model_name()
                    if name:
                        self.builder.model_name = name
                        self.builder.rebuild_prefix()
                except Exception:
                    log.warning("model name lookup failed; the fact line omits it", exc_info=True)

    async def _warm_prefix(self) -> bool:
        """One throwaway request on `id_slot` 0 -- the only slot the LLM client ever uses -- with the CURRENT prefix
        bytes and a one-word user turn, so llama-server's prefix (KV) cache for it is populated by the time a real
        user message arrives, instead of paying that cost on the first real turn. Fire-and-forget: a slow or
        unreachable llama-server must never delay startup or a registry reload, and losing the race with a real
        turn (same id_slot) is harmless -- cache_prompt just makes that turn the one that populates the cache."""
        try:
            await self.llm.complete([{"role": "system", "content": self.builder.prefix},
                                     {"role": "user", "content": "User: hello"}], None)
            return True
        except LlmError:
            log.warning("prefix warmup request failed (llama-server unavailable?)")
        except Exception:
            log.exception("prefix warmup failed")
        return False

    # ------------------------------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self.builder.say:                            # (S14) the model answers "which model are you" from a fact line
            try:
                self.builder.model_name = await self._model_name()
                self.builder.rebuild_prefix()
            except Exception:
                log.warning("model name lookup failed; the fact line omits it", exc_info=True)
        if self.hub:
            try:
                await self._load_registry()
            except HubUnavailable as e:           # after a power cycle the hub may come up after us: serve, and keep trying
                log.warning("device hub not ready, retrying: %s", e)
                self._retry_registry()
        if self.stream:
            self.stream.start()
        self._start_pruning()
        self._start_llm_check()
        if self.node_clients and self._health_task is None:
            self._health_task = asyncio.get_running_loop().create_task(
                health_poll_loop(self.node_clients, self.sched.router.avail))

    # ------------------------------------------------------------------------------------------ retention
    def _start_pruning(self) -> None:
        if self.retention["enabled"]:
            self._prune_task = asyncio.get_running_loop().create_task(self._prune_loop())   # not in _bg: it never ends

    async def _prune_loop(self) -> None:
        await asyncio.sleep(self.prune_first_delay_s)
        while True:
            try:
                done = await self.prune_once()
                if any(done.values()):
                    log.info("retention: deleted %s", ", ".join(f"{n} {t}" for t, n in done.items() if n))
            except Exception:
                log.exception("retention prune failed")
            await asyncio.sleep(self.retention["interval_s"])

    async def prune_once(self) -> dict[str, int]:
        """Batches until nothing is left to prune, never while a chat turn is running."""
        r, total = self.retention, {}
        while True:
            while self.chat is not None and not self.chat.idle():
                await asyncio.sleep(self.prune_busy_wait_s)
            done = self.store.prune_batch(cutoff=time.time() - r["days"] * 86400, max_messages=r["max_messages"],
                                          max_traces=r["max_traces"], batch=r["batch"])
            total = {t: total.get(t, 0) + n for t, n in done.items()}
            if not any(done.values()):
                return total
            await asyncio.sleep(self.prune_pause_s)

    async def _load_registry(self) -> None:
        """Read the registry from the hub; HubUnavailable unless this process really holds it afterwards."""
        if not self._registry_loaded:
            await self.hub.verify_tools()
        before = self.registry.generation
        await self.loader.reload()
        if self.registry.generation == before:
            raise HubUnavailable("the registry could not be read")

    async def _reload(self, version: int | None = None) -> None:
        try:
            await self.loader.reload(version)
        except HubUnavailable as e:
            log.warning("registry reload failed, retrying: %s", e)
            self._retry_registry()

    def _retry_registry(self) -> None:
        if self._connect_task is None or self._connect_task.done():
            self._connect_task = self._spawn(self._reconnect())

    async def _reconnect(self) -> None:
        delay = self.retry_base_s
        while True:
            await asyncio.sleep(delay)
            try:
                await self._load_registry()
                log.info("device registry loaded (%d devices)", len(self.registry.devices))
                return
            except HubUnavailable as e:
                log.warning("device hub still not ready: %s", e)
            except Exception:
                log.exception("registry load failed")
            delay = min(self.retry_max_s, delay * 2)

    async def stop(self) -> None:
        for t in (self._connect_task, self._warm_task, self._prune_task, self._llm_check_task):
            if t is not None and not t.done():
                t.cancel()
                await asyncio.wait({t}, timeout=1.0)
        if self._health_task:
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass
            self._health_task = None
        if self.stream:
            await self.stream.stop()
        await self.bus.close()
        if self.hub:
            await self.hub.aclose()
        for b in self.node_clients:
            await b.aclose()

    # ------------------------------------------------------------------------------------------ hub events -> bus
    async def _on_hub_event(self, etype: str, seq: int, data: dict) -> None:
        self.bus.publish(Event("hub." + etype, data, source="device-hub"))

    async def _on_hello(self, version: int | None, resync: bool) -> None:
        if resync or not self._registry_loaded or (version is not None and version != self.registry.version):
            await self._reload(version)

    async def _h_registry(self, ev: Event) -> None:
        v = ev.data.get("version")
        await self._reload(v if isinstance(v, int) else None)

    async def _h_node_status(self, ev: Event) -> None:
        await self._reload()                # list_devices carries no node id, so refresh `online` by reloading

    async def _h_settle(self, ev: Event) -> None:
        await self.settles.on_hub_event(ev.type.removeprefix("hub."), ev.data)

    # ------------------------------------------------------------------------------------------ chat entry
    def new_request(self, user_id: str, session_id: str, text: str, role: str = "member", images: int = 0,
                    scope: Scope | None = None, image_data: list | None = None) -> ReqCtx:
        """`role` and `scope` come only from the authenticated gateway call (app.py, which parses them fail-closed with
        `scope.make_scope`); neither is ever derived from the user id or from text. `scope=None` is for in-process callers
        (tests) and means unrestricted, except that a guest is never unrestricted."""
        c = self.cfg
        trig = Trigger("user", user_id=user_id, guest=(role == "guest"))
        sc = UNRESTRICTED if scope is None else scope
        if role == "guest":
            sc = sc.for_guest()
        self._remember_scope(user_id, role, sc)
        ctx = ReqCtx(user_id, session_id, text, trig, Budget(c.max_steps, c.max_calls, c.deadline_s, c.max_retries),
                     role=role, images=images, sink=self._to_ring, scope=sc, image_data=image_data)
        self.bus.publish(Event(USER_MESSAGE, {"ctx": ctx}, source="chat", user_id=user_id))
        return ctx

    def _remember_scope(self, user_id: str, role: str, scope: Scope) -> None:
        self._last_scope[user_id] = (role, scope, time.monotonic())
        self._last_scope.move_to_end(user_id)
        while len(self._last_scope) > 512:
            self._last_scope.popitem(last=False)

    def _retry_scope(self, user_id: str, role: str) -> Scope:
        """Scope for an approved Retry the agent never saw. The decision body carries no scope, so use what the same user's
        latest chat request carried (same role, recent). Anything else is NOTHING: fail closed, the user asks again in chat."""
        rec = self._last_scope.get(user_id)
        if rec is None or rec[0] != role or time.monotonic() - rec[2] > SCOPE_MEMORY_S:
            return NOTHING
        return rec[1]

    def _to_ring(self, name: str, data: dict, user_id: str | None) -> None:
        self.ring.publish(name, data, user_id)

    # ------------------------------------------------------------------------------------------ confirmation hand-off
    async def handle_decision(self, request_id: str, body: dict) -> tuple[int, dict]:
        """POST /v1/confirmations/{request_id} (body already schema-validated by app.py). The token is used for one call
        and dropped; it is never logged, stored or put in an event. Returns (http status, json body)."""
        user_id, decision, role = body["user_id"], body["decision"], body["role"]
        action, claimed = body["action"], body["action_hash"]
        token = body.get("confirmation_token")
        cm = self.confirmations
        if role == "guest":
            return 400, {"error": "bad_request", "message": "guests have no confirmations"}
        try:
            computed = action_hash(action)
        except (TypeError, ValueError):
            return 400, {"error": "bad_request", "message": "action cannot be canonicalised"}
        if cm.owner_of(request_id) not in (None, user_id):
            return 404, {"error": "unknown_request"}                 # another user's request: same answer as unknown
        if decision == "approved":
            if computed != claimed:
                log.warning("confirmation %s refused: action_hash mismatch", request_id)
                return 409, {"error": "action_hash_mismatch", "message": "nothing executed"}
            pend = cm.pending_hash(request_id, user_id)
            if cm.knows(request_id, user_id):
                if pend is not None and pend != claimed:
                    return 409, {"error": "action_hash_mismatch", "message": "does not match the pending request"}
                cm.resolve(request_id, user_id, True, token)
                return 202, {"accepted": True}
            if cm.is_handled(request_id):
                return 202, {"accepted": True, "note": "already handled"}
            # unknown here: a Retry request only the gateway created. The body carries the full action; run exactly that.
            self._spawn(self._run_standalone(user_id, request_id, action, token, role))
            return 202, {"accepted": True}
        # declined / expired: no token; clear pending state
        if cm.knows(request_id, user_id):
            cm.resolve(request_id, user_id, False) if decision == "declined" else cm.expire(request_id, user_id)
            return 202, {"accepted": True}
        if cm.is_handled(request_id):
            return 202, {"accepted": True, "note": "already handled"}
        return 404, {"error": "unknown_request"}

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    async def _run_standalone(self, user_id: str, request_id: str, action: dict, token: str, role: str = "member") -> None:
        c = self.cfg
        ctx = ReqCtx(user_id, "confirmation", "confirmed action", Trigger("user", user_id=user_id),
                     Budget(1, 1, 60.0, c.max_retries), role=role, sink=self._to_ring, scope=self._retry_scope(user_id, role))
        ctx.reason = f"user confirmed request {request_id}"
        ctx.detached = True                                         # no chat stream: late events go to the ring
        try:
            out = await self.executor.run_approved(ctx, action, token)
            token = None
            from .chat import compose_final
            text = compose_final("Done.", [out], self.registry)
            await self.notifier.notify(user_id, "action_result", text)
        except Exception:
            log.exception("approved action failed")

    # ------------------------------------------------------------------------------------------ health
    def _start_llm_check(self) -> None:
        self._llm_check_task = asyncio.get_running_loop().create_task(self._llm_check_loop())   # not in _bg: it never ends

    async def _llm_check_loop(self) -> None:
        while True:
            await self.check_llm_once()
            await asyncio.sleep(self.llm_check_interval_s)

    async def check_llm_once(self) -> None:
        """llama-server's own GET /health (no generation, 2 s timeout). The result is what `llm_check` reports until the next one."""
        mock = getattr(self.llm, "mock", False)
        t0 = time.perf_counter()      # monotonic() steps by 15 ms on Windows
        try:
            ok = True if mock else bool(await self.llm.health())
        except Exception:
            log.warning("llm health check failed", exc_info=True)
            ok = False
        latency = int((time.perf_counter() - t0) * 1000) if ok and not mock else None
        self.llm_check = {"ok": ok, "latency_ms": latency, "checked_at": int(time.time())}

    async def health(self) -> dict:
        llm = "mock" if getattr(self.llm, "mock", False) else ("up" if await self.llm.health() else "down")
        if self.mock:
            hub = "mock"
        else:
            try:
                await self.hub.list_tools()
                hub = "up" if self._registry_loaded else "down"      # reachable is not enough: we must hold its devices
            except Exception:
                hub = "down"
        return {"ok": llm in ("up", "mock") and hub in ("up", "mock"), "llm": llm, "hub": hub,
                "llm_check": dict(self.llm_check), "db": self.store.facts()}

    async def _run_rule_action(self, action: dict, trigger_ref: str, reason: str, name: str = ""):
        """Rules engine hook: a rule's action runs through the same executor, with a non-user trigger."""
        c = self.cfg
        ctx = ReqCtx("rule", "rule", reason, Trigger("rule", ref=trigger_ref),
                     Budget(1, 1, 30.0, c.max_retries), sink=self._to_ring)
        ctx.reason, ctx.label = reason[:200], name
        out = await self.executor.run_call(ctx, action.get("tool"), action.get("args"))
        ctx.close()
        return out

    def stats(self) -> dict:
        return {"constrained": self.llm.constrained, "sched": self.sched.stats(), "prefix_hash": self.builder.prefix_hash,
                "prefix_version": self.builder.prefix_version, "devices": len(self.registry.devices),
                "registry_version": self.registry.version, "metrics": self.metrics.as_dict(),
                "pending_settles": len(self.settles),
                "event_stream": {"connected": bool(self.stream and self.stream.connected),
                                 "last_id": self.stream.last_id if self.stream else None,
                                 "reconnects": self.stream.reconnects if self.stream else 0}}
