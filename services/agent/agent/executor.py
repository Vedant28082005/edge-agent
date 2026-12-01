"""Executor, separate from the planner. The planner only proposes a list of tool calls; this module validates each one
against the live registry, applies the confirmation policy, runs it through the hub's MCP endpoint under the request's
budgets, and records an action-log entry (trigger, reason, action, result).

Out-of-band fields (confirmation_token, _meta.user_id, _meta.call_id) are attached HERE and nowhere else; they are not
in any schema the model sees, a copy in the model's own arguments is stripped and logged (names only), and the token
never reaches events, logs or the action log. Verification: the hub's `set_state` result carries the read-back
(`status: done|moving`, `verified`); motion is verified asynchronously via the settle events (see settle.py). Nothing
here ever blocks on a moving action."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from .confirmations import ConfirmationManager
from .devices import DeviceRegistry
from .hub_client import HubUnavailable, McpClient
from .notify import Notifier
from .policy import Action, Decision, Trigger, needs_confirmation
from .reqctx import ReqCtx
from .schema import strip_forbidden, validate_call
from .scope import NOTHING, Scope
from .settle import SettleTable, _scalar
from .store import Store
from .util import action_hash, clean_label

log = logging.getLogger("agent.executor")

READ_TOOLS = ("list_devices", "get_state", "read_sensor")
RETRYABLE = ("ack_timeout", "hub_unavailable")


@dataclass
class Metrics:
    """Counters for the S10 ablation (constrained vs unconstrained)."""
    plans: int = 0
    plan_parse_failures: int = 0
    calls_proposed: int = 0
    calls_rejected: dict = field(default_factory=dict)       # error code -> count (invalid calls caught by validation)
    calls_executed: int = 0
    stripped_fields: int = 0
    ambient_clarifications: int = 0   # an ambient complaint (dark/bright/hot/...) was asked about instead of acted on (S8h)
    writes_stripped_for_question: int = 0   # a set_state/run_scene call was stripped from a question/status turn (S8j)
    stale_plans_rejected: int = 0     # (S15 B3) a plan made against an outdated roster named a device that no longer exists

    def reject(self, code: str) -> None:
        self.calls_rejected[code] = self.calls_rejected.get(code, 0) + 1

    def as_dict(self) -> dict:
        return {"plans": self.plans, "plan_parse_failures": self.plan_parse_failures,
                "calls_proposed": self.calls_proposed, "calls_rejected": dict(self.calls_rejected),
                "calls_rejected_total": sum(self.calls_rejected.values()), "calls_executed": self.calls_executed,
                "stripped_fields": self.stripped_fields, "ambient_clarifications": self.ambient_clarifications,
                "writes_stripped_for_question": self.writes_stripped_for_question,
                "stale_plans_rejected": self.stale_plans_rejected}


@dataclass
class CallOutcome:
    call_id: str
    tool: str
    args: dict
    result: dict
    ok: bool
    state: str            # done | moving | rejected | failed | blocked | declined | expired | denied | budget
    verified: bool | None = None
    note: str = ""

    @property
    def is_read(self) -> bool:
        return self.tool in READ_TOOLS


class Executor:
    def __init__(self, hub: McpClient, registry: DeviceRegistry, store: Store, confirmations: ConfirmationManager,
                 settles: SettleTable, notifier: Notifier, metrics: Metrics | None = None) -> None:
        self.hub, self.registry, self.store = hub, registry, store
        self.confirmations, self.settles, self.notifier = confirmations, settles, notifier
        self.metrics = metrics or Metrics()
        # (S15 v23) read-after-write: a state read soon after a write to the same endpoint may still show the old value (the device
        # has not acked, or is moving). Off unless the scheduler turns it on (`deterministic_fixes`).
        self.read_after_write = False
        self.raw_window_s, self.raw_wait_s, self.raw_poll_s = 10.0, 3.0, 0.4
        self._writes: dict[tuple[str, str], tuple[object, float]] = {}
        self._confirming: dict[str, float] = {}

    # ------------------------------------------------------------------------------------------ public
    async def run_calls(self, ctx: ReqCtx, calls: list[dict]) -> list[CallOutcome]:
        """Run a plan. Calls on `risk: confirm` endpoints go last so one pending confirmation never delays the rest."""
        def risky(c: dict) -> bool:
            a = c.get("args") if isinstance(c, dict) else None
            d = self.registry.devices.get(a.get("endpoint_id")) if isinstance(a, dict) and isinstance(a.get("endpoint_id"), str) else None
            return bool(d and d.risk == "confirm" and c.get("tool") == "set_state")

        ordered = [c for c in calls if not risky(c)] + [c for c in calls if risky(c)]
        out: list[CallOutcome] = []
        for c in ordered:
            if ctx.cancelled:                       # (S8o) client gone: skip the remaining calls; executed ones stay
                break
            tool, args = (c.get("tool"), c.get("args")) if isinstance(c, dict) else (None, None)
            out.append(await self.run_call(ctx, tool, args))
        return out

    async def run_call(self, ctx: ReqCtx, tool: Any, raw_args: Any) -> CallOutcome:
        call_id = "c_" + secrets.token_hex(8)
        self.metrics.calls_proposed += 1
        if isinstance(raw_args, dict):
            _, removed = strip_forbidden(raw_args)
            if removed:
                self.metrics.stripped_fields += len(removed)
                log.warning("model supplied out-of-band argument(s) %s for %s; stripped", removed, tool)
        if not _guest_may_not(ctx, tool) and self._scope_error(ctx, tool, raw_args):   # before validation: an out-of-scope id never gets a richer error
            return await self._out_of_scope(ctx, call_id, tool, raw_args)
        err, args = validate_call(self.registry, tool, raw_args)
        shown_args = args if not err else (raw_args if isinstance(raw_args, dict) else {})
        shown_args = strip_forbidden(shown_args)[0] if isinstance(shown_args, dict) else {}
        tool_s = tool if isinstance(tool, str) and tool in ("list_devices", "get_state", "set_state", "run_scene", "read_sensor") else "invalid"
        if err:
            self.metrics.reject(err)
            res = {"ok": False, "error": err, "rejected_by": "agent"}
            await ctx.emit("tool_call", {"call_id": call_id, "tool": tool_s, "args": _safe_args(shown_args)})
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool_s, "result": res, "ok": False})
            self._log(ctx, "rejected", tool_s, shown_args, False, {"error": err})
            return CallOutcome(call_id, tool_s, shown_args, res, False, "rejected", note=err)
        if _guest_may_not(ctx, tool):
            await ctx.emit("tool_call", {"call_id": call_id, "tool": tool, "args": _safe_args(args)})
            return await self._denied(ctx, call_id, tool, args)
        if not ctx.budget.take_call():
            res = {"ok": False, "error": "budget_exceeded"}
            self._log(ctx, "budget_exceeded", tool, args, False, None)
            return CallOutcome(call_id, tool, args, res, False, "budget", note="budget_exceeded")

        risk = "normal"
        if tool == "set_state":
            d = self.registry.devices.get(args["endpoint_id"])
            risk = d.risk if d else "normal"
        decision = needs_confirmation(Action(tool, args, risk), ctx.trigger)
        if decision is Decision.NOTIFY_ONLY:
            return await self._blocked_by_trigger(ctx, call_id, tool, args)
        if decision is Decision.DENY:
            return await self._denied(ctx, call_id, tool, args)
        if decision is Decision.CONFIRM:                       # known risky: nothing is sent to the hub before approval
            return await self._confirm_and_run(ctx, call_id, tool, args, blocked=None, call_emitted=False)

        await ctx.emit("tool_call", {"call_id": call_id, "tool": tool, "args": _safe_args(args)})
        result = await self._hub_call(ctx, call_id, tool, args)
        if self.read_after_write and tool in ("get_state", "read_sensor") and (self._writes or self._confirming):
            result = await self._read_after_write(ctx, call_id, tool, args, result)
        blocked = _is_blocked(tool, result)
        if blocked:
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool, "result": clean_result(tool, result), "ok": False})
            self.settles.cancel(call_id)
            d2 = needs_confirmation(Action(tool, args, "confirm"), ctx.trigger)   # the hub knows a risk we did not
            if d2 is Decision.NOTIFY_ONLY:
                return await self._blocked_by_trigger(ctx, call_id, tool, args, announce=False)
            if d2 is Decision.DENY:
                return await self._denied(ctx, call_id, tool, args, announce=False)
            return await self._confirm_and_run(ctx, call_id, tool, args, blocked=result, call_emitted=True)
        return await self._finish(ctx, call_id, tool, args, result)

    async def run_approved(self, ctx: ReqCtx, action: dict, token: str) -> CallOutcome:
        """Approval hand-off without a waiting turn (a Retry request the agent never saw, or its stream is gone): run the
        exact approved action with the gateway-minted token attached out-of-band. The hub still validates and consumes the
        token; nothing here can widen the action."""
        call_id = "c_" + secrets.token_hex(8)
        if action.get("type") == "set_state":
            tool, raw = "set_state", {k: action[k] for k in ("endpoint_id", "capability", "value")}
        else:
            tool, raw = "run_scene", {"scene": action.get("scene_id")}
        if not _guest_may_not(ctx, tool) and self._scope_error(ctx, tool, raw):
            return await self._out_of_scope(ctx, call_id, tool, raw, announce=False)
        err, args = validate_call(self.registry, tool, raw)
        if err:
            self.metrics.reject(err)
            res = {"ok": False, "error": err, "rejected_by": "agent"}
            self._log(ctx, "rejected", tool, raw, False, {"error": err})
            return CallOutcome(call_id, tool, raw, res, False, "rejected", note=err)
        if _guest_may_not(ctx, tool):
            return await self._denied(ctx, call_id, tool, args, announce=False)
        if not ctx.budget.take_call():
            return CallOutcome(call_id, tool, args, {"ok": False, "error": "budget_exceeded"}, False, "budget")
        self._log(ctx, "confirmation_approved", tool, args, None, None)
        await ctx.emit("tool_call", {"call_id": call_id, "tool": tool, "args": _safe_args(args)})
        result = await self._hub_call(ctx, call_id, tool, args, token=token)
        if _is_blocked(tool, result):
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool, "result": clean_result(tool, result), "ok": False})
            self.settles.cancel(call_id)
            self._log(ctx, "confirmation_expired", tool, args, False, {"reason": "token_expired"})
            return CallOutcome(call_id, tool, args, {"ok": False, "error": "confirmation_expired"}, False, "expired",
                               note="token_expired")
        return await self._finish(ctx, call_id, tool, args, result)

    # ------------------------------------------------------------------------------------------ hub call
    async def _hub_call(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, token: str | None = None) -> dict:
        meta = {"call_id": call_id}
        if ctx.trigger.is_user:
            meta["user_id"] = ctx.user_id
        if token:
            meta["confirmation_token"] = token
        motion = tool in ("set_state", "run_scene")
        if motion:
            self.settles.expect(call_id, ctx)                    # before the call: a fast settle must not be lost
        while True:                                               # armed or cancelled in _finish / on a block
            try:
                result = await self.hub.call_tool(tool, args, meta)
            except HubUnavailable as e:
                log.warning("hub call %s failed: %s", tool, e)
                result = {"ok": False, "error": "hub_unavailable"}
            if (tool == "set_state" and result.get("error") in RETRYABLE
                    and ctx.budget.take_retry()):                # desired-state commands are safe to repeat
                continue
            return result

    # ------------------------------------------------------------------------------------------ read after write (S15 v23)
    @staticmethod
    def _same(a: object, b: object) -> bool:
        if isinstance(a, bool) or isinstance(b, bool):
            return a is b
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return abs(float(a) - float(b)) < 0.5
        return a == b

    def _recent(self) -> dict[tuple[str, str], object]:
        now = time.monotonic()
        for k, (_, t) in list(self._writes.items()):
            if now - t > self.raw_window_s:
                del self._writes[k]
        return {k: v for k, (v, _) in self._writes.items()}

    def _compare(self, tool: str, result: dict, want: dict[tuple[str, str], object]) -> tuple[set, set]:
        """(stale, acknowledged) keys among the pending writes THIS read says something about. A device the read does not cover
        (or reports offline) is in neither: its write stays pending."""
        values: dict[tuple[str, str], object] = {}
        if tool == "get_state":
            for st in result.get("states") or []:
                if isinstance(st, dict) and st.get("online", True):
                    values.update({(st.get("endpoint_id"), cap): v for cap, v in (st.get("values") or {}).items()})
        elif result.get("ok", True) is not False and "value" in result:
            values[(result.get("endpoint_id"), result.get("capability"))] = result["value"]
        seen = [k for k in want if k in values]
        acked = {k for k in seen if self._same(values[k], want[k])}
        return set(seen) - acked, acked

    async def _read_after_write(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, result: dict) -> dict:
        """If this read shows an endpoint with a write of the last few seconds not yet in effect, wait (bounded, `raw_wait_s`) by
        re-reading; whatever is still different at the end is reported as `changing` so the reply says "still changing" instead of
        stating the old value as the answer. A pending write is cleared only by its own device's acknowledgement (here: a read
        showing the value; or a `verified` set result, see `_finish`) or by its timeout, never by a read of something else."""
        want = self._recent()
        waiting = {ep for ep in self._confirming if self._reads_ep(tool, args, result, ep)}
        if not want:
            return {**result, "changing": sorted(waiting)} if waiting else result
        deadline = time.monotonic() + self.raw_wait_s
        while True:
            stale, acked = self._compare(tool, result, want)
            for key in acked:
                if key in self._writes and self._writes[key][0] == want[key]:     # not a newer write made while we waited
                    del self._writes[key]
            if not stale or time.monotonic() >= deadline or ctx.cancelled:
                break
            await asyncio.sleep(self.raw_poll_s)
            result = await self._hub_call(ctx, call_id, tool, args)
            if result.get("ok", True) is False or "error" in result:
                return result
            want = {k: want[k] for k in stale}
        changing = {ep for ep, _ in stale} | waiting
        if changing:
            result = {**result, "changing": sorted(changing)}
        return result

    @staticmethod
    def _reads_ep(tool: str, args: dict, result: dict, ep: str) -> bool:
        if tool == "get_state":
            return any(isinstance(st, dict) and st.get("endpoint_id") == ep for st in result.get("states") or [])
        return result.get("endpoint_id") == ep or args.get("endpoint_id") == ep

    async def _finish(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, result: dict) -> CallOutcome:
        if tool == "list_devices":
            result = self._scoped_listing(ctx, result)
        result = mask_unknown_sensors(tool, result, self.registry)
        ok = result.get("ok", True) is not False and "error" not in result
        status = result.get("status") if isinstance(result.get("status"), str) else None
        moving: set[tuple[str, str]] = set()
        if ok and tool == "set_state" and status == "moving":
            moving.add((args["endpoint_id"], args["capability"]))
        if tool == "run_scene" and isinstance(result.get("results"), list):
            for r in result["results"]:
                if isinstance(r, dict) and r.get("status") == "moving" and isinstance(r.get("endpoint_id"), str):
                    moving.add((r["endpoint_id"], str(r.get("capability"))))
        if tool in ("set_state", "run_scene"):
            await self.settles.arm(call_id, moving)
        verified = result.get("verified") if tool == "set_state" and ok else None
        if ok and tool == "set_state" and self.read_after_write:
            key = (args["endpoint_id"], args["capability"])
            if verified is True:                       # the hub's read-back already matched: the device has acknowledged it
                self._writes.pop(key, None)
            else:
                self._writes[key] = (args["value"], time.monotonic())
        state = "moving" if moving else ("done" if ok else "failed")
        if tool == "run_scene" and ok and any(isinstance(r, dict) and r.get("status") in ("failed",) for r in result.get("results", [])):
            ok = False
        cleaned = clean_result(tool, result)
        await ctx.emit("tool_result", {"call_id": call_id, "tool": tool, "result": cleaned, "ok": ok})
        if tool not in READ_TOOLS:
            self.metrics.calls_executed += 1
        self._log(ctx, state, tool, args, ok, {"result": cleaned, "verified": verified})
        return CallOutcome(call_id, tool, args, cleaned, ok, state, verified,
                           note="" if verified is not False else "unverified")

    # ------------------------------------------------------------------------------------------ confirmation
    async def _confirm_and_run(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, blocked: dict | None,
                               call_emitted: bool) -> CallOutcome:
        ep = args.get("endpoint_id") if tool == "set_state" else None
        if ep and self.read_after_write:
            self._confirming[ep] = time.monotonic()            # an unconfirmed command: a read meanwhile must not call the old state final
        try:
            return await self._confirm_and_run_inner(ctx, call_id, tool, args, blocked, call_emitted)
        finally:
            if ep:
                self._confirming.pop(ep, None)

    async def _confirm_and_run_inner(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, blocked: dict | None,
                                     call_emitted: bool) -> CallOutcome:
        action, summary = self._action_for_confirmation(tool, args, blocked)
        if tool == "set_state":
            h = action_hash(action)
        else:                                     # the hub's scene_id + canonical list + hash; we verify, never invent
            h = blocked.get("action_hash") if isinstance(blocked, dict) else None
            if (not isinstance(action.get("scene_id"), str) or not action["actions"] or not isinstance(h, str)
                    or action_hash(action) != h):
                log.error("run_scene needs_confirmation from the hub is malformed or its hash does not match ours")
                self.settles.cancel(call_id)
                self._log(ctx, "failed", tool, args, False, {"error": "bad_tool_result"})
                return CallOutcome(call_id, tool, args, {"ok": False, "error": "bad_tool_result"}, False, "failed",
                                   note="bad_tool_result")
        self._log(ctx, "confirmation_requested", tool, args, None, {"summary": summary})
        out = await self.confirmations.request(ctx, summary, action, h)
        if out.kind == "declined":
            self._log(ctx, "confirmation_declined", tool, args, False, None)
            return CallOutcome(call_id, tool, args, {"ok": False, "error": "confirmation_declined"}, False, "declined",
                               note="declined")
        if out.kind == "expired" or not out.token:
            self._log(ctx, "confirmation_expired", tool, args, False, {"reason": out.reason or "no_response"})
            return CallOutcome(call_id, tool, args, {"ok": False, "error": "confirmation_expired"}, False, "expired",
                               note="expired")
        self._log(ctx, "confirmation_approved", tool, args, None, None)
        if not call_emitted:
            await ctx.emit("tool_call", {"call_id": call_id, "tool": tool, "args": _safe_args(args)})
        result = await self._hub_call(ctx, call_id, tool, args, token=out.token)
        out.token = None                                           # single use; drop our copy
        if _is_blocked(tool, result):
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool, "result": clean_result(tool, result), "ok": False})
            await self.confirmations.token_expired(ctx, out)
            self.settles.cancel(call_id)
            self._log(ctx, "confirmation_expired", tool, args, False, {"reason": "token_expired"})
            return CallOutcome(call_id, tool, args, {"ok": False, "error": "confirmation_expired"}, False, "expired",
                               note="token_expired")
        return await self._finish(ctx, call_id, tool, args, result)

    # ------------------------------------------------------------------------------------------ scope
    @staticmethod
    def scope_of(ctx: ReqCtx) -> Scope:
        """The scope enforced for this request. A guest (role or trigger) is never unrestricted, whatever the ctx holds."""
        sc = ctx.scope if isinstance(ctx.scope, Scope) else NOTHING
        return sc.for_guest() if (ctx.role == "guest" or ctx.trigger.guest) else sc

    def _scope_error(self, ctx: ReqCtx, tool: Any, raw: Any) -> str | None:
        """`out_of_scope` when the call touches a room or scene the caller may not (agent-internal.yaml 1.3.0), else None.
        Runs on every path (LLM plan, fast path, rules, approved retry) before anything reaches the hub. Unknown ids and
        malformed arguments are left to `validate_call`; only existing things outside the scope are refused here."""
        sc = self.scope_of(ctx)
        if not sc.restricted or not isinstance(raw, dict):
            return None
        a = strip_forbidden(raw)[0]
        reg = self.registry
        if tool in ("set_state", "read_sensor", "get_state") and isinstance(a.get("endpoint_id"), str):
            d = reg.devices.get(a["endpoint_id"])
            if d is not None and not sc.room_ok(d.room):
                return "out_of_scope"
        if tool in ("get_state", "list_devices") and isinstance(a.get("room"), str) and not sc.room_ok(a["room"]):
            return "out_of_scope"
        if tool == "run_scene" and sc.scenes is not None and isinstance(a.get("scene"), str):
            ref = a["scene"]
            hit = reg.find_scene(ref)
            by_name = next((x for x in reg.scenes.values() if x.name == ref), None)
            if hit is not None and by_name is not None and hit.scene_id != by_name.scene_id:
                return "out_of_scope"                            # a name that is also another scene's id: ambiguous, refuse
            if not sc.scene_id_ok(hit.scene_id if hit is not None else ref):
                return "out_of_scope"
        return None

    def _scoped_listing(self, ctx: ReqCtx, result: dict) -> dict:
        sc = self.scope_of(ctx)
        if not sc.restricted or not isinstance(result.get("devices"), list):
            return result
        return {**result, "devices": [d for d in result["devices"] if isinstance(d, dict) and sc.room_ok(d.get("room"))]}

    async def _out_of_scope(self, ctx: ReqCtx, call_id: str, tool: Any, raw: Any, announce: bool = True) -> CallOutcome:
        tool_s = tool if isinstance(tool, str) and tool in READ_TOOLS + ("set_state", "run_scene") else "invalid"
        args = strip_forbidden(raw)[0] if isinstance(raw, dict) else {}
        self.metrics.reject("out_of_scope")
        self.settles.cancel(call_id)
        res = {"ok": False, "error": "out_of_scope"}            # agent-side code, never a hub code; nothing was sent
        if announce:
            await ctx.emit("tool_call", {"call_id": call_id, "tool": tool_s, "args": _safe_args(args)})
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool_s, "result": res, "ok": False})
        self._log(ctx, "out_of_scope", tool_s, args, False, None)
        return CallOutcome(call_id, tool_s, args, res, False, "denied", note="out_of_scope")

    def _action_for_confirmation(self, tool: str, args: dict, blocked: dict | None) -> tuple[dict, str]:
        if tool == "set_state":
            d = self.registry.devices.get(args["endpoint_id"])
            name = d.name if d else args["endpoint_id"]
            v = args["value"]
            if args["capability"] == "lock" and v in ("locked", "unlocked"):
                summary = f"{'Unlock' if v == 'unlocked' else 'Lock'} {name}?"
            else:
                shown = ("on" if v else "off") if isinstance(v, bool) else v
                summary = f"Set {name} {args['capability']} to {shown}?"
            return ({"type": "set_state", "endpoint_id": args["endpoint_id"], "capability": args["capability"],
                     "value": v}, summary)
        need = _canonical_actions((blocked or {}).get("needs_confirmation"))
        names = ", ".join(sorted({self.registry.devices[n["endpoint_id"]].name for n in need if n["endpoint_id"] in self.registry.devices})[:4])
        summary = f"Run scene '{clean_label(args['scene'], 48)}'?" + (f" It affects: {names}." if names else "")
        return ({"type": "run_scene", "scene_id": (blocked or {}).get("scene_id"), "actions": need}, summary)

    async def _blocked_by_trigger(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, announce: bool = True) -> CallOutcome:
        """Proactive/automation trigger on a risk:confirm action: nothing executes, no prompt, only a notification."""
        text = (f"{_trigger_label(ctx)} wanted to run {_describe(tool, args, self.registry)}. "
                "Needs your confirmation; open the app to do it yourself.")
        await self.notifier.notify(ctx.user_id if ctx.trigger.is_user else None, "action_blocked", text)
        self.settles.cancel(call_id)
        self._log(ctx, "blocked_by_trigger", tool, args, False, None)
        res = {"ok": False, "error": "blocked_notify_only"}
        if announce:
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool, "result": res, "ok": False})
        return CallOutcome(call_id, tool, args, res, False, "blocked", note="notify_only")

    async def _denied(self, ctx: ReqCtx, call_id: str, tool: str, args: dict, announce: bool = True) -> CallOutcome:
        self.settles.cancel(call_id)
        self._log(ctx, "denied_guest", tool, args, False, None)
        res = {"ok": False, "error": "not_allowed", "reason": "guest_role"}
        if announce:
            await ctx.emit("tool_result", {"call_id": call_id, "tool": tool, "result": res, "ok": False})
        return CallOutcome(call_id, tool, args, res, False, "denied", note="not_allowed")

    # ------------------------------------------------------------------------------------------ action log
    def _log(self, ctx: ReqCtx, status: str, tool: str | None, args: dict | None, ok: bool | None, detail: dict | None) -> None:
        self.store.log_action(user_id=ctx.user_id if ctx.trigger.is_user else None, req_id=ctx.req_id,
                              trigger_kind=ctx.trigger.kind, trigger_ref=ctx.trigger.ref or None, reason=ctx.reason,
                              tool=tool, args=_safe_args(args) if args else None, status=status, ok=ok, detail=detail)


# ----------------------------------------------------------------------------------------------------- helpers
# S8b rule, kept under agent-internal.yaml 1.3.0: a guest can NEVER set_state or run_scene, even in an assigned room or
# for an assigned scene (the contract gives a guest reads within `allowed_rooms`; control stays admin/member only).
# `allowed_rooms` / `allowed_scenes` scope members and a guest's reads (get_state, read_sensor, list_devices); see
# `Executor._scope_error`. TODO(owner decision): if guests are ever to control assigned rooms/scenes, drop the tool from
# GUEST_DENIED_TOOLS: the per-room / per-scene scope check already runs after this denial and would then apply.
GUEST_DENIED_TOOLS = ("set_state", "run_scene")


def _guest_may_not(ctx: ReqCtx, tool: str) -> bool:
    """Fail closed: any guest role (or guest trigger) is denied motion tools on every path (LLM plan, fast path, retry)."""
    return tool in GUEST_DENIED_TOOLS and (ctx.role == "guest" or ctx.trigger.guest)


def _canonical_actions(raw: Any) -> list[dict]:
    """The hub's canonical risk:confirm list: exactly endpoint_id, capability, value; sorted by endpoint_id then capability."""
    out = []
    for n in raw if isinstance(raw, list) else []:
        if isinstance(n, dict) and isinstance(n.get("endpoint_id"), str) and n.get("capability") in _caps() \
                and isinstance(n.get("value"), (bool, int, float, str)):
            out.append({"endpoint_id": n["endpoint_id"], "capability": n["capability"], "value": n["value"]})
    return sorted(out, key=lambda x: (x["endpoint_id"], x["capability"]))


def _caps() -> set[str]:
    from .devices import VOCAB
    return set(VOCAB)


def _trigger_label(ctx: ReqCtx) -> str:
    return f"Rule '{clean_label(ctx.label or ctx.trigger.ref, 32)}'" if ctx.trigger.kind == "rule" else f"A {ctx.trigger.kind} trigger"


def _describe(tool: str, args: dict, reg: DeviceRegistry) -> str:
    if tool == "set_state":
        d = reg.devices.get(args.get("endpoint_id"))
        return f"set {d.name if d else 'a device'} {clean_label(args.get('capability'), 24)} to {_scalar(args.get('value'))}"
    if tool == "run_scene":
        return f"run scene '{clean_label(args.get('scene'), 48)}'"
    return tool


def _is_blocked(tool: str, result: dict) -> bool:
    return ((tool == "set_state" and result.get("error") == "confirmation_required")
            or (tool == "run_scene" and result.get("status") == "needs_confirmation"))


def _safe_args(args: dict | None) -> dict:
    return {k: v for k, v in (args or {}).items() if k not in ("confirmation_token", "user_id", "call_id", "_meta", "token")}


UNKNOWN_READING = "unknown"
_PRESENCE_CAPS = frozenset({"motion"})       # presence-like: an old value is as good as none


def mask_unknown_sensors(tool: str, r: dict, reg: DeviceRegistry) -> dict:
    """A sensor on an offline endpoint is unknown: the hub keeps its last value, and "no motion" must never be read from it.
    Applied once, before the result reaches SSE, the log, the fast path or the model. read_sensor: offline endpoint (or a
    stale motion reading, in case the registry lags) -> value "unknown". get_state: offline entries lose their sensor values."""
    if not isinstance(r, dict) or "error" in r:
        return r
    if tool == "read_sensor":
        d = reg.devices.get(r.get("endpoint_id"))
        if (d is not None and not d.online) or (r.get("stale") and r.get("capability") in _PRESENCE_CAPS):
            return {**r, "value": UNKNOWN_READING, "stale": True}
        return r
    if tool == "get_state" and isinstance(r.get("states"), list):
        states = []
        for s in r["states"]:
            if isinstance(s, dict) and not s.get("online") and isinstance(s.get("values"), dict):
                d = reg.devices.get(s.get("endpoint_id"))
                sensors = {c for c in s["values"] if d is not None and (cap := d.cap(c)) is not None and cap.kind == "sensor"}
                s = {**s, "values": {k: (UNKNOWN_READING if k in sensors else v) for k, v in s["values"].items()}}
            states.append(s)
        return {**r, "states": states}
    return r


def clean_result(tool: str, r: dict) -> dict:
    """Whitelist + sanitise a hub result for SSE, the log and the model. Device-supplied free text cannot pass."""
    def s(v: object, n: int = 32) -> str | None:
        return clean_label(v, n) if isinstance(v, str) else None

    out: dict[str, Any] = {}
    if "ok" in r:
        out["ok"] = bool(r["ok"])
    if "error" in r:
        out["error"] = s(r["error"]) or "error"
    if tool == "set_state":
        for k in ("status", "endpoint_id", "capability"):
            if k in r:
                out[k] = s(r[k])
        if "verified" in r:
            out["verified"] = bool(r["verified"])
        if "value" in r:
            out["value"] = _scalar(r["value"])
    elif tool == "get_state":
        if isinstance(r.get("changing"), list):
            out["changing"] = [s(x) for x in r["changing"][:40] if isinstance(x, str)]
        out["states"] = [{"endpoint_id": s(x.get("endpoint_id")), "online": bool(x.get("online")),
                          "values": {s(k, 24): _scalar(v) for k, v in list((x.get("values") or {}).items())[:16]},
                          "ts": x.get("ts") if isinstance(x.get("ts"), (int, float)) else None}
                         for x in (r.get("states") or [])[:40] if isinstance(x, dict)]
    elif tool == "read_sensor":
        if isinstance(r.get("changing"), list):
            out["changing"] = [s(x) for x in r["changing"][:4] if isinstance(x, str)]
        for k in ("endpoint_id", "capability", "unit"):
            if k in r:
                out[k] = s(r[k], 24)
        out["value"] = _scalar(r.get("value"))
        out["stale"] = bool(r.get("stale"))
        out["ts"] = r.get("ts") if isinstance(r.get("ts"), (int, float)) else None
    elif tool == "list_devices":
        out["count"] = len(r.get("devices") or []) if isinstance(r.get("devices"), list) else 0
    elif tool == "run_scene":
        for k in ("status", "scene", "scene_name", "scene_id"):
            if k in r:
                out[k] = s(r[k], 48)
        out["executed"] = bool(r.get("executed"))
        out["results"] = [{"endpoint_id": s(x.get("endpoint_id")), "capability": s(x.get("capability"), 24),
                           "status": s(x.get("status"), 24), **({"detail": s(x.get("detail"), 64)} if x.get("detail") else {})}
                          for x in (r.get("results") or [])[:50] if isinstance(x, dict)]
        out["needs_confirmation"] = [{"endpoint_id": s(x.get("endpoint_id")), "capability": s(x.get("capability"), 24),
                                      "value": _scalar(x.get("value"))}
                                     for x in (r.get("needs_confirmation") or [])[:50] if isinstance(x, dict)]
    return out
