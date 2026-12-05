"""S15 evaluation harness: runs the phrase list in phrases.json against a LIVE agent through the gateway, from the PC.

    python tools/eval/run_eval.py run     --base-url https://pi-brain.TAILNET.ts.net --user NAME --label baseline|new|compact --out eval-baseline
    python tools/eval/run_eval.py merge   --results eval-baseline.json --traces traces.json --out eval-baseline.csv
    python tools/eval/run_eval.py compare eval-baseline.csv eval-new.csv eval-compact.csv

`run` logs in (password prompt, never stored or printed), reads the live registry (so every phrase uses the REAL device names), puts
the non-risk devices back to a known state before each case, sends each phrase to POST /chat and reads the SSE stream (tool_call /
tool_result / confirmation_request / final), and scores it against the expectation (evalkit.py). Writes <out>.json and <out>.csv.
`merge` adds the server's own per-request numbers (tokens evaluated, cache hits, decision, S15 flags) by req_id from a trace dump
(tools/dump-traces.ps1). `compare` puts the CSVs side by side.

Safety: risk:confirm devices (locks) are never touched by a reset or a setup. A phrase that could raise a confirmation request for
one is listed first and only sent after you type SEND (or pass --confirm-risk send); the harness NEVER approves a confirmation, it
declines every request it sees, so nothing on those devices is executed. Only the gateway's public API is used.

Live automations can change devices in the middle of a run. Before anything is sent, `run` reads the gateway's automation kill
switch and rules (admin only) and stops if an approved, enabled rule could write to a device; --allow-automations overrides.
--pause-automations instead switches automations off for the run and puts the previous state back afterwards, also on an error
or Ctrl+C."""
from __future__ import annotations

import argparse
import contextlib
import csv
import getpass
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evalkit as ek  # noqa: E402


class RateLimited(Exception):
    def __init__(self, wait: float) -> None:
        self.wait = wait


class Gateway:
    def __init__(self, base: str, user: str, password: str, verify: bool = True) -> None:
        self.base = base.rstrip("/")
        self.http = httpx.Client(timeout=httpx.Timeout(30, connect=10), verify=verify)
        self._login = {"username": user, "password": password}        # in memory only; never printed or written
        r = self.login()
        if r.status_code != 200:
            raise SystemExit(f"login failed for {user!r}: HTTP {r.status_code}")

    def login(self) -> httpx.Response:
        r = self.http.post(f"{self.base}/auth/login", json=self._login)
        if r.status_code == 200:
            j = r.json()
            self.access, self.refresh, self.role = j["access_token"], j["refresh_token"], j.get("role", "")
        return r

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.access}"}

    def _call(self, method: str, path: str, **kw) -> httpx.Response:
        r = self.http.request(method, f"{self.base}{path}", headers=self._h(), **kw)
        if r.status_code == 401 and self.refresh:
            rr = self.http.post(f"{self.base}/auth/refresh", json={"refresh_token": self.refresh})
            if rr.status_code == 200:
                self.access, self.refresh = rr.json()["access_token"], rr.json().get("refresh_token", self.refresh)
                r = self.http.request(method, f"{self.base}{path}", headers=self._h(), **kw)
        return r

    def devices(self) -> list[dict]:
        r = self._call("GET", "/devices")
        r.raise_for_status()
        return r.json()

    def get_json(self, path: str) -> tuple[object, str]:
        """(body, "") or (None, why it could not be read). Never includes the response body or a header in the reason."""
        try:
            r = self._call("GET", path)
            if r.status_code != 200:
                return None, f"GET {path} answered HTTP {r.status_code}"
            return r.json(), ""
        except (httpx.HTTPError, ValueError) as e:
            return None, f"GET {path} failed ({type(e).__name__})"

    def set_switch(self, enabled: bool) -> str:
        """"" when the gateway confirms the new kill switch state, else why not. A lost session is logged in again."""
        path = "/admin/automations/kill-switch"
        try:
            r = self._call("PUT", path, json={"automations_enabled": enabled})
            if r.status_code == 401 and self.login().status_code == 200:
                r = self._call("PUT", path, json={"automations_enabled": enabled})
            if r.status_code != 200:
                return f"PUT {path} answered HTTP {r.status_code}"
            return "" if r.json().get("automations_enabled") is enabled else f"PUT {path} did not confirm the new state"
        except (httpx.HTTPError, ValueError, AttributeError, KeyError) as e:
            return f"PUT {path} failed ({type(e).__name__})"

    def set(self, ep: str, cap: str, value) -> bool:
        r = self._call("POST", f"/devices/{ep}/set", json={"capability": cap, "value": value})
        return r.status_code == 200

    def decline(self, request_id: str) -> bool:
        return self._call("POST", f"/confirmations/{request_id}/decline").status_code in (200, 204)

    def chat(self, session: str, text: str, timeout: float = 240.0) -> ek.Outcome:
        out, calls, declines = ek.Outcome(), {}, []
        t0 = time.perf_counter()
        try:
            with self.http.stream("POST", f"{self.base}/chat", json={"session_id": session, "text": text}, headers=self._h(),
                                  timeout=httpx.Timeout(timeout, connect=10)) as r:
                if r.status_code == 429:
                    raise RateLimited(float(r.headers.get("retry-after") or 5))
                if r.status_code >= 400:
                    out.error = f"http {r.status_code}"
                    return out
                ev = ""
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                        continue
                    if not line.startswith("data:"):
                        continue
                    try:
                        d = json.loads(line[5:])
                    except ValueError:
                        continue
                    out.req_id = out.req_id or str(d.get("req_id") or "")
                    if ev == "tool_call":
                        row = {"tool": d.get("tool"), "args": d.get("args") or {}, "ok": None}
                        calls[d.get("call_id")] = row
                        out.tools.append(row)
                    elif ev == "tool_result" and d.get("call_id") in calls:
                        calls[d["call_id"]]["ok"] = bool(d.get("ok"))
                    elif ev == "confirmation_request":
                        out.confirmation_requested = True
                        declines.append(d.get("request_id"))
                    elif ev == "error":
                        out.error = str(d.get("code") or "error")
                        break
                    elif ev == "final":
                        out.reply, out.route, out.server_ms = str(d.get("text") or ""), str(d.get("route") or ""), int(d.get("latency_ms") or 0)
                        out.wall_ms = int((time.perf_counter() - t0) * 1000)
                        break
        except httpx.HTTPError as e:
            out.error = type(e).__name__
        for rid in declines:                      # NEVER approve: declining a request executes nothing
            if rid:
                self.decline(rid)
        if not out.wall_ms:
            out.wall_ms = int((time.perf_counter() - t0) * 1000)
        return out


def password_for(who: str, env: str) -> str:
    return os.environ.get(env) or getpass.getpass(f"Password for {who}: ")


# --------------------------------------------------------------------------------------------- reset / setup
def reset_devices(gw: Gateway, roles: ek.Roles, eps, settle: float) -> list[tuple[str, str, object]]:
    """Switch off / close whatever is on NOW among `eps`; returns what was asked for (checked by `prepare`)."""
    writes = ek.reset_writes(roles, eps, ek.states_of(gw.devices()))
    sent = sum([gw.set(*w) for w in writes])
    if sent and settle:
        time.sleep(settle)
    return writes


def apply_setup(gw: Gateway, roles: ek.Roles, setup: list, settle: float) -> list[tuple[str, str, object]]:
    writes = [(s["ep"], s["cap"], s["value"]) for s in setup
              if s["ep"] in roles.devices and roles.devices[s["ep"]].get("risk") != "confirm"]
    for w in writes:
        gw.set(*w)
    if any(cap == "position" for _, cap, _ in writes):
        time.sleep(settle)
    return writes


def prepare(gw: Gateway, roles: ek.Roles, eps, setup: list, settle: float) -> list[str]:
    """Reset, set up, then read the hub back, with one retry. Returns what still differs: a failed write (offline, rate
    limit) must not be scored against the agent."""
    problems: list[str] = []
    for attempt in range(2):
        wanted = reset_devices(gw, roles, eps, settle) + apply_setup(gw, roles, setup, settle)
        problems = ek.unmet(roles, wanted, ek.states_of(gw.devices())) if wanted else []
        if not problems or attempt:
            break
        time.sleep(settle)
    return problems


# --------------------------------------------------------------------------------------------- live automations
def rule_label(rule: dict) -> str:
    """A rule's name is typed by a person (or proposed by the model): printable characters only, length-limited."""
    name = "".join(c if c.isprintable() else " " for c in str(rule.get("name") or "?"))[:48]
    return f"{name} ({str(rule.get('rule_id') or '?')[:16]})"


def switch_commands(base: str, user: str, enabled: bool = False) -> str:
    """PowerShell that sets the kill switch (no token or password in it: it asks)."""
    value = "$true" if enabled else "$false"
    base, user = base.rstrip("/").replace("'", "''"), user.replace("'", "''")
    return "\n".join([
        f'Turn the switch {"on" if enabled else "off"} (admin): PUT /admin/automations/kill-switch '
        f'{{"automations_enabled": {"true" if enabled else "false"}}}',
        "In PowerShell:",
        f"  $c = Get-Credential -UserName '{user}' -Message 'Gateway admin password'",
        "  $login = @{ username = $c.UserName; password = $c.GetNetworkCredential().Password } | ConvertTo-Json",
        f"  $t = (Invoke-RestMethod -Method Post -Uri '{base}/auth/login' -ContentType 'application/json' -Body $login).access_token",
        f"  Invoke-RestMethod -Method Put -Uri '{base}/admin/automations/kill-switch' -Headers @{{ Authorization = ('Bearer ' + $t) }} "
        f"-ContentType 'application/json' -Body (@{{ automations_enabled = {value} }} | ConvertTo-Json)",
    ] + ([] if enabled else
         ["Afterwards run the last line again with $true instead of $false: the switch stays off across restarts until you do."]))


def read_switch(gw: Gateway) -> tuple[bool | None, str]:
    body, why = gw.get_json("/admin/automations/kill-switch")
    enabled = body.get("automations_enabled") if isinstance(body, dict) else None
    if isinstance(enabled, bool):
        return enabled, ""
    return None, why or "the kill switch answer had no automations_enabled"


def check_automations(gw: Gateway, base: str, user: str, allow: bool, pause: bool = False) -> bool | None:
    """Prints the kill switch state; exits 2 when a rule could write to a device during the run (or that cannot be ruled out)
    unless `allow`. Returns the switch state (None = unknown)."""
    enabled, why = read_switch(gw)
    print("\nAutomations kill switch: automations_enabled = " + ("unknown" if enabled is None else str(enabled).lower()))
    if pause:
        if enabled is None:
            print(f"STOPPED: nothing was sent or changed. The current state cannot be recorded: {why}. This needs an admin login.")
            raise SystemExit(2)
        print("-PauseAutomations: " + ("automations will be OFF for the run and switched back ON afterwards." if enabled
                                       else "automations are already off; they will be left off."))
        return enabled
    if enabled is False:
        return enabled
    problem, acting = why, []
    if not problem:
        rules, problem = gw.get_json("/automations")
        if not problem and not isinstance(rules, list):
            problem = "GET /automations did not return a list"
        if not problem:
            acting = [r for r in rules if isinstance(r, dict) and r.get("status") == "approved" and r.get("enabled") is True
                      and isinstance(r.get("action"), dict) and r["action"].get("type") == "set_state"]
    if not problem and not acting:
        print("No approved, enabled rule writes to a device.")
        return enabled
    if acting:
        print(f"{len(acting)} approved, enabled rule(s) can change devices during the run:")
        for r in acting:
            print("   - " + rule_label(r))
    else:
        print(f"Cannot tell whether a rule could change devices: {problem}. These routes need an admin login.")
    if allow:
        print("WARNING: continuing because -AllowAutomations was given; results may include changes the eval did not make.")
        return enabled
    print("STOPPED: nothing was sent.\n" + switch_commands(base, user))
    print("Or add -PauseAutomations to switch them off for this run only (run_eval.py: --pause-automations).")
    print("To run with automations on anyway, add -AllowAutomations (run_eval.py: --allow-automations).")
    raise SystemExit(2)


RESTORE_TRIES, RESTORE_RETRY_S = 3, 2.0
_STOP_SIGNALS = tuple(getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, n))


def _interrupt(*_):
    raise KeyboardInterrupt


@contextlib.contextmanager
def _signals(handler):
    """`handler` for Ctrl+C / Ctrl+Break / terminate inside the block (only the main thread may set signal handlers)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = {s: signal.signal(s, handler) for s in _STOP_SIGNALS}
    try:
        yield
    finally:
        for s, old in before.items():
            signal.signal(s, old)


def restore_switch(gw: Gateway, base: str, user: str) -> None:
    """Switch automations back on. A second Ctrl+C is ignored meanwhile. Exit code 3 when it cannot be done."""
    with _signals(signal.SIG_IGN):
        why = ""
        for attempt in range(RESTORE_TRIES):
            if attempt:
                time.sleep(RESTORE_RETRY_S)
            why = gw.set_switch(True)
            if not why:
                print("automations restored to ON")
                return
    print(f"\n!!! automations NOT restored, they may still be OFF: {why}\n" + switch_commands(base, user, True))
    raise SystemExit(3)


@contextlib.contextmanager
def automations_paused(gw: Gateway, base: str, user: str):
    """Automations off inside the block; the state found on entry is back when it ends, however it ends."""
    previous, why = read_switch(gw)
    if previous is None:
        print(f"STOPPED: nothing was sent or changed. {why}")
        raise SystemExit(2)
    if not previous:
        print("Automations are already off; leaving them off.")
        try:
            yield
        finally:
            print("automations restored to OFF")
        return
    with _signals(_interrupt):
        try:                                        # from here on, even a failed or half-done switch-off is restored
            why = gw.set_switch(False)
            if why:
                print(f"STOPPED: automations could not be switched off, no phrase was sent. {why}")
                raise SystemExit(2)
            print("Automations switched OFF for this run.")
            yield
        finally:
            restore_switch(gw, base, user)


# --------------------------------------------------------------------------------------------- run
def cmd_run(a) -> None:
    raw = json.loads(Path(a.phrases).read_text(encoding="utf-8"))
    if a.only:
        wanted = set(a.only.split(","))
        raw = [c for c in raw if c["id"] in wanted or c["cat"] in wanted]
    gw = Gateway(a.base_url, a.user, password_for(a.user, "EDGE_EVAL_PASSWORD"), not a.insecure)
    if a.pause_automations and a.allow_automations:
        raise SystemExit("--pause-automations and --allow-automations contradict each other: give one")
    automations_enabled = check_automations(gw, a.base_url, a.user, a.allow_automations, a.pause_automations)   # before anything is sent
    guest = Gateway(a.base_url, a.guest_user, password_for(a.guest_user, "EDGE_EVAL_GUEST_PASSWORD"), not a.insecure) if a.guest_user else None
    registry = gw.devices()
    roles = ek.resolve_roles(registry)
    cases = ek.expand(raw, roles, have_guest=guest is not None)
    print(f"\nRegistry: {len(roles.devices)} online devices. Roles: " + ", ".join(f"{k}={roles.vars[k]}" for k in sorted(roles.vars)
                                                                                 if k in ("fan", "light_unique", "light_pair", "cover", "outlet", "lock", "temp_sensor", "room", "other_room")))
    runnable = [c for c in cases if not c.skip]
    risky = [s for c in runnable for s in c.steps if s.risk_confirm]
    send_risky = False
    if risky:
        names = ", ".join(sorted({roles.name(e) for e, d in roles.devices.items() if d.get("risk") == "confirm"})) or "(none found)"
        print(f"\n{len(risky)} phrase(s) could make the agent raise a confirmation request for a risk:confirm device ({names}):")
        for s in risky:
            print(f"   - [{s.case}] {s.say!r}")
        print("This tool never approves a confirmation - it DECLINES every request, so nothing on those devices is executed.")
        if a.confirm_risk == "send":
            send_risky = True
        elif a.confirm_risk == "ask":
            send_risky = input("Type SEND to include them, anything else to skip them: ").strip() == "SEND"
    skipped = [c for c in cases if c.skip]
    print(f"\n{sum(len(c.steps) for c in runnable)} steps in {len(runnable)} cases will run; {len(skipped)} case(s) skipped: "
          + "; ".join(f"{c.id} ({c.skip})" for c in skipped))
    if not a.yes and input("Start? [Y/n] ").strip().lower() in ("n", "no"):
        return
    pause = automations_paused(gw, a.base_url, a.user) if a.pause_automations else contextlib.nullcontext()
    with pause:                                          # everything that sends something happens in here
        stamp = time.strftime("%Y%m%d-%H%M%S")
        rows: list[dict] = []
        touched: set[str] = set(roles.devices)
        print("Resetting devices to a known state ...")
        reset_devices(gw, roles, touched, a.settle)
        touched.clear()
        print("Warm-up turn (not recorded) ...")
        gw.chat(f"eval-{stamp}-warmup", "hello")
        for case in cases:
            if case.skip:
                rows.append({"config": a.label, "id": case.id, "step": 0, "category": case.cat, "role": case.role, "phrase": "", "correct": "skip", "notes": case.skip})
                continue
            who = guest if case.role == "guest" else gw
            setup_eps = {s["ep"] for s in case.setup}
            problems = prepare(gw, roles, touched, case.setup, a.settle)
            touched.clear()
            touched.update(setup_eps)
            if problems:
                note = "setup failed: " + "; ".join(problems)
                print(f"  -- {case.id}: {note}")
                rows.append({"config": a.label, "id": case.id, "step": 0, "category": case.cat, "role": case.role, "phrase": "",
                             "correct": "skip", "notes": note})
                continue
            session = f"eval-{stamp}-{case.id}"
            for st in case.steps:
                if st.risk_confirm and not send_risky:
                    rows.append({"config": a.label, "id": case.id, "step": st.index, "category": case.cat, "role": case.role, "phrase": st.say,
                                 "correct": "skip", "notes": "risk:confirm phrase not approved"})
                    continue
                for attempt in range(3):
                    try:
                        out = who.chat(session, st.say)
                        break
                    except RateLimited as rl:
                        time.sleep(min(60, rl.wait))
                else:
                    out = ek.Outcome(error="rate_limited")
                ok, wrong, notes = ek.score(st.expect, out, roles)
                touched.update((t.get("args") or {}).get("endpoint_id") for t in out.tools if (t.get("args") or {}).get("endpoint_id"))
                rows.append({"config": a.label, "id": case.id, "step": st.index, "category": case.cat, "role": case.role, "phrase": st.say,
                             "route": out.route, "tools_called": ek.tools_string(out, roles), "correct": "yes" if ok else "no",
                             "wrong_device": "yes" if wrong else "no", "latency_ms": out.wall_ms, "server_latency_ms": out.server_ms,
                             "reply": out.reply[:160], "notes": "; ".join(notes), "req_id": out.req_id})
                print(f"  {'ok ' if ok else 'BAD'} {case.id}.{st.index:<2} {out.wall_ms:>6} ms  {st.say[:48]!r} -> {out.reply[:60]!r}" + ("" if ok else f"   [{'; '.join(notes)}]"))
                time.sleep(a.pause)
        reset_devices(gw, roles, touched | set(roles.devices), a.settle)
        result = {"label": a.label, "started": stamp, "automations_enabled": automations_enabled,
                  "automations_paused": a.pause_automations, "rows": rows}
        Path(a.out + ".json").write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
        write_csv(Path(a.out + ".csv"), rows)
        scored = [r for r in rows if r["correct"] in ("yes", "no")]
        print(f"\n{sum(r['correct'] == 'yes' for r in scored)}/{len(scored)} correct, {sum(r.get('wrong_device') == 'yes' for r in scored)} wrong-device. "
              f"Wrote {a.out}.json and {a.out}.csv (run `merge` with a trace dump for the token columns).")


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=ek.COLUMNS, extrasaction="ignore", restval="")
        w.writeheader()
        w.writerows(rows)


def cmd_merge(a) -> None:
    res = json.loads(Path(a.results).read_text(encoding="utf-8"))
    traces = {t.get("req_id"): t for t in json.loads(Path(a.traces).read_text(encoding="utf-8")) if t.get("req_id")}
    rows = [ek.merge_trace(r, traces.get(r.get("req_id"))) for r in res["rows"]]
    missing = sum(1 for r in rows if r.get("req_id") and r["req_id"] not in traces)
    write_csv(Path(a.out), rows)
    Path(a.results).write_text(json.dumps({**res, "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    warn = ek.flag_warning(res["label"], rows)
    print(f"merged {len(rows) - missing}/{len(rows)} rows with traces -> {a.out}" + (f" ({missing} had no trace: dump more rows)" if missing else ""))
    if warn:
        print(warn)


def cmd_compare(a) -> None:
    sets = []
    for p in a.csvs:
        with open(p, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        sets.append((rows[0]["config"] if rows else Path(p).stem, rows))
    print(f"{'config':<10} {'phrases':>7} {'correct':>8} {'wrong-dev':>9} {'mean ms':>8} {'LLM turns':>9} {'eval tok/LLM turn':>18} {'cache tok/LLM turn':>19}")
    for name, rows in sets:
        s = ek.summarize(rows)
        print(f"{name:<10} {s['phrases']:>7} {s['correct']:>8} {s['wrong_device']:>9} {s['mean_latency_ms'] or '-':>8} {s['llm_turns']:>9} "
              f"{s['mean_eval_tokens_per_llm_turn'] or '-':>18} {s['mean_cache_hit_tokens_per_llm_turn'] or '-':>19}")
    by_id = [{(r["id"], r["step"]): r for r in rows} for _, rows in sets]
    keys = sorted({k for d in by_id for k in d})
    diff = [k for k in keys if len({d.get(k, {}).get("correct") for d in by_id}) > 1]
    if diff:
        print("\nPhrases whose result differs between configs:")
        for k in diff:
            print(f"  {k[0]}.{k[1]:<2} " + "  ".join(f"{n}:{d.get(k, {}).get('correct', '-')}" for (n, _), d in zip(sets, by_id))
                  + f"   {next((d[k]['phrase'] for d in by_id if k in d), '')!r}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--base-url", required=True, help="the gateway, e.g. https://pi-brain.tailnet.ts.net")
    r.add_argument("--user", required=True)
    r.add_argument("--guest-user", default="", help="a guest account; without it the guest cases are skipped")
    r.add_argument("--label", required=True, choices=sorted(ek.EXPECTED_FLAGS), help="baseline = flags off, new = S15 flags on, compact = new + compact_json")
    r.add_argument("--out", required=True, help="output base name (writes .json and .csv)")
    r.add_argument("--phrases", default=str(Path(__file__).with_name("phrases.json")))
    r.add_argument("--only", default="", help="comma list of case ids or categories")
    r.add_argument("--confirm-risk", choices=["ask", "send", "skip"], default="ask")
    r.add_argument("--settle", type=float, default=3.0, help="seconds to wait after a cover reset/setup")
    r.add_argument("--pause", type=float, default=0.5)
    r.add_argument("--yes", action="store_true", help="do not ask 'Start?' (the risk:confirm question is separate: --confirm-risk)")
    r.add_argument("--allow-automations", action="store_true", help="run even if a live automation could change devices")
    r.add_argument("--pause-automations", action="store_true", help="switch automations off for the run, then restore them")
    r.add_argument("--insecure", action="store_true", help="do not verify the TLS certificate")
    m = sub.add_parser("merge")
    m.add_argument("--results", required=True)
    m.add_argument("--traces", required=True)
    m.add_argument("--out", required=True)
    c = sub.add_parser("compare")
    c.add_argument("csvs", nargs="+")
    a = ap.parse_args()
    try:
        {"run": cmd_run, "merge": cmd_merge, "compare": cmd_compare}[a.cmd](a)
    except KeyboardInterrupt:
        print("Interrupted.")
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
