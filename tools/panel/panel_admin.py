"""The panel's PIN-locked Admin tab. All of it runs on the Pi: the Uno sends key presses and draws the rows it is given.

The PIN is checked here against a salted scrypt hash. Neither the digits nor the PIN, the `panel-admin` password or a
token is ever logged, and nothing here is sent to the Uno except labels. The gateway login exists only while unlocked
and its tokens are only in memory. No name, room or password is ever typed on the panel.
"""
import collections
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import urllib.parse

log = logging.getLogger("panel")

PIN_MIN, PIN_MAX, PIN_WARN = 4, 8, 6
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
LOCK_TRIES, LOCK_BASE_S, LOCK_CAP_S = 5, 300.0, 86400.0
IDLE_LOCK_S = 60.0
ADMIN_USER, PANEL_USER = "panel-admin", "panel"
PAGE = 5                         # rows on the screen
BIG_W, SMALL_W, TITLE_W = 25, 38, 16
# Health colours, the same as the dashboard's System page. Disk: amber from WARN_PCT, red from CRITICAL_PCT (the names
# and values of gateway/ops.py). Last backup: amber above BACKUP_WARN_H hours, red above BACKUP_CRITICAL_H.
# These are copies: the gateway should eventually send the level (ok / warning / critical) with each value, so that
# the panel and the dashboard stop keeping their own limits.
WARN_PCT, CRITICAL_PCT = 80, 90
BACKUP_WARN_H, BACKUP_CRITICAL_H = 26, 50
ACTIVITY_N = 10


def clean(s, n):
    s = "".join(ch for ch in str(s) if 32 <= ord(ch) < 127)
    return s[:n].strip() or "?"


# ---------------------------------------------------------------- PIN and lockout
def valid_pin(pin):
    return isinstance(pin, str) and PIN_MIN <= len(pin) <= PIN_MAX and all(c in "0123456789" for c in pin)


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pin.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${h.hex()}"


def check_pin(pin, stored):
    try:
        kind, n, r, p, salt, want = stored.strip().split("$")
        if kind != "scrypt" or not 2 <= int(n) <= 2 ** 17 or not 1 <= int(r) <= 16 or not 1 <= int(p) <= 4:
            return False
        want = bytes.fromhex(want)
        got = hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=len(want))
    except (ValueError, MemoryError, OverflowError):
        return False
    return len(want) >= 16 and hmac.compare_digest(got, want)


class Lockout:
    """5 wrong PINs lock for 5 minutes, then 10, 20 and so on (at most a day), until a right one.

    Kept across restarts without trusting the clock (the Pi may start with a wrong one): a restart during a lockout
    starts that lockout again."""

    def __init__(self, path=None, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.fails, self.level, self.until = 0, 0, 0.0
        try:
            with open(path, encoding="utf-8") as f:
                j = json.load(f)
            self.fails, self.level = int(j["fails"]) % LOCK_TRIES, max(0, int(j["level"]))
            if j.get("locked") is True and self.level:
                self.until = clock() + self._duration()
        except (TypeError, OSError, ValueError, KeyError):
            pass

    def _duration(self):
        return min(LOCK_BASE_S * 2 ** min(self.level - 1, 20), LOCK_CAP_S)

    def _save(self):
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fails": self.fails, "level": self.level, "locked": self.remaining() > 0}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("cannot keep the lockout state: %s", type(e).__name__)

    def remaining(self):
        return max(0.0, self.until - self.clock())

    def tries_left(self):
        return LOCK_TRIES - self.fails

    def failed(self):
        self.fails += 1
        if self.fails >= LOCK_TRIES:
            self.fails, self.level = 0, self.level + 1
            self.until = self.clock() + self._duration()
            log.warning("admin: too many wrong PINs, locked for %d s", int(self._duration()))
        self._save()

    def succeeded(self):
        self.fails, self.level, self.until = 0, 0, 0.0
        self._save()


# ---------------------------------------------------------------- words
FAILED = {"failed": "failed", "blocked": "blocked", "denied": "denied", "expired": "expired", "declined": "declined",
          "settle_timeout": "timed out", "confirmation_required": "needs OK"}
OUTCOMES = {"fired": "fired", "skipped_condition": "skipped", "skipped_cooldown": "cooldown",
            "skipped_daily_limit": "day limit", "skipped_offline": "offline", "blocked_confirm": "blocked",
            "blocked_scope": "blocked", "failed": "failed", "suppressed_kill_switch": "switch off"}


def hhmm(ts):
    try:
        return time.strftime("%H:%M", time.localtime(int(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "--:--"


def say_value(capability, value):
    if capability == "power" and isinstance(value, bool):
        return "on" if value else "off"
    if capability == "position":
        return f"{value}%"
    return f"{capability} {value}"


def say_action(entry, names, scenes):
    """One action-log row, e.g. `12:03 Test light turned off`."""
    if entry.get("kind") == "run_scene":
        what = f"{scenes.get(entry.get('scene_id'), 'A')} scene run"
    else:
        name = names.get(entry.get("endpoint_id"), "A device")
        cap, value = entry.get("capability"), entry.get("value")
        if cap == "power" and isinstance(value, bool):
            what = f"{name} turned {'on' if value else 'off'}"
        else:
            what = f"{name} set to {say_value(cap, value)}"
    tail = FAILED.get(entry.get("status"))
    if tail:
        tail = " - " + tail
    elif str(entry.get("source", "")).startswith("automation:"):
        tail = " (auto)"
    else:
        tail = ""
    return clean(f"{hhmm(entry.get('ts'))} {what}"[:SMALL_W - len(tail)] + tail, SMALL_W)


def say_trigger(t, names):
    kind = t.get("type")
    name = names.get(t.get("endpoint_id"), "a device")
    if kind == "device_state_change":
        to = t.get("to")
        return f"{name} {say_value(t.get('capability'), to) if to is not None else 'changes'}"
    if kind == "device_offline":
        return f"{name} offline {t.get('for_s', 60)} s"
    if kind == "duration_in_state":
        return f"{name} {say_value(t.get('capability'), t.get('value'))} for {t.get('for_s')} s"
    if kind == "time_of_day":
        return f"at {t.get('at')}"
    if kind == "schedule":
        return f"every {int(t.get('every_s', 0)) // 60} min"
    return "something"


def say_effect(a, names):
    if a.get("type") == "notify":
        return f"notify: {a.get('text', '')}"
    return f"{names.get(a.get('endpoint_id'), 'a device')} {say_value(a.get('capability'), a.get('value'))}"


# ---------------------------------------------------------------- screen rows
# kind: '.' text, '>' opens, 'H' hold 1 s, 'B' big button (hold; covers the row below), '_' empty.
#       's', 't', 'h' are '.', '>', 'H' in small print (38 characters instead of 25).
# color: w white, g green, r red, o orange, d dim.
Row = collections.namedtuple("Row", "kind color text key action")


def row(kind, text, color="w", key=None, action=None):
    return Row(kind, color, text, key, action)


EMPTY = row("_", "")


class Expired(Exception):
    """The gateway no longer accepts this login as an admin."""


class AdminUI:
    """`backend` is a GatewayBackend for `panel-admin` (or None when not set up); `read_hash` returns the PIN hash.
    `toast` shows a short message, `down` is what the backend raises when the gateway does not answer."""

    def __init__(self, backend, read_hash, lockout=None, clock=time.monotonic, toast=lambda text: None, down=(OSError,),
                 live=lambda: None, refused=()):
        self.be, self.read_hash, self.clock, self.toast, self.down, self.live = backend, read_hash, clock, toast, down, live
        self.refused = refused               # what the backend raises when the login itself is refused
        self.lockout = lockout or Lockout(clock=clock)
        self.open = False                    # the Uno is showing the Admin tab
        self.unlocked = False
        self.gen = secrets.randbelow(256)
        self.fresh = True                    # the Uno may not have our lines: send them all
        self._digits = []
        self._message = "Enter PIN"
        self._stack = []                     # [view, argument, offset]
        self._rows, self._title, self._sig = [], "", None
        self.last_input = clock()

    @property
    def configured(self):
        try:
            return self.be is not None and bool(self.read_hash())
        except OSError:
            return False

    # ---- locking
    def lock(self, why=None):
        if self.unlocked:
            log.info("admin: locked%s", f" ({why})" if why else "")
        self.unlocked = False
        self._digits.clear()
        self._stack, self._rows, self._sig = [], [], None
        self._message = "Enter PIN"
        self.fresh = True
        if self.be is not None:
            self.be.drop()                   # the tokens are gone with the lock

    def leave(self):
        self.lock("left the tab")
        self.open = False

    def tick(self):
        """-> True if the screen needs to be sent again."""
        if not self.open:
            return False
        idle = self.clock() - self.last_input
        if idle >= IDLE_LOCK_S and (self.unlocked or self._digits):
            self.lock("idle")
            return True
        if not self.unlocked and self.lockout.remaining() <= 0 and self._message.startswith("Locked"):
            self._message = "Enter PIN"
        return False

    # ---- input from the Uno
    def command(self, cmd, args):
        """N, X, K c, R slot gen, H slot gen, G, Q, and `W A off` as ("W", [off])."""
        if cmd == "X":
            self.leave()
            return
        if cmd == "N":
            self.lock()
            self.open = True
            self.last_input = self.clock()
            return
        if not self.open:
            return
        if self.clock() - self.last_input >= IDLE_LOCK_S and (self.unlocked or self._digits):
            self.lock("idle")                # a press that arrives after the idle time acts on nothing
            return
        self.last_input = self.clock()
        if cmd == "Q":
            self.lock("button")
        elif cmd == "K" and len(args) == 1 and not self.unlocked:
            self._key(args[0])
        elif not self.unlocked:
            return
        elif cmd == "G":
            if len(self._stack) > 1:
                self._stack.pop()
                self._load()
        elif cmd == "W" and len(args) == 1 and args[0].isdigit():
            self._stack[-1][2] = int(args[0])
        elif cmd in ("R", "H") and len(args) == 2 and args[0].isdigit() and args[1].isdigit():
            self._press(cmd, int(args[0]), int(args[1]))

    def _key(self, k):
        if not self.configured:
            return
        if self.lockout.remaining() > 0:
            self._digits.clear()
            return
        if k == "<":
            del self._digits[-1:]
        elif k == ">":
            self._submit()
        elif len(k) == 1 and k in "0123456789" and len(self._digits) < PIN_MAX:
            self._digits.append(k)

    def _submit(self):
        pin = "".join(self._digits)
        self._digits.clear()
        if len(pin) < PIN_MIN:
            self._message = f"{PIN_MIN} to {PIN_MAX} digits"
            return
        try:
            good = check_pin(pin, self.read_hash())
        except OSError:
            self._message = "Not set up"
            return
        if not good:
            self.lockout.failed()
            self._message = f"Wrong PIN ({self.lockout.tries_left()} left)"
            return
        self.lockout.succeeded()
        try:
            self.be.login_now()
        except self.down as e:
            log.warning("admin: no login: %s", e)
            self._message = "Login refused" if isinstance(e, self.refused) else "No gateway"
            return
        if self.be.role != "admin":
            self.be.drop()
            self._message = "Account not admin"
            return
        log.info("admin: unlocked")
        self.unlocked, self.fresh = True, True
        self._stack = [["home", None, 0]]
        self._load()

    def _press(self, cmd, slot, gen):
        if gen != self.gen:
            self.toast("Refreshed")
            self.fresh = True
            return
        view, _, off = self._stack[-1]
        index = off + slot
        if not (0 <= slot < PAGE and 0 <= index < len(self._rows)):
            return
        item = self._rows[index]
        if item.kind == "_" and index and self._rows[index - 1].kind == "B":
            item = self._rows[index - 1]
        needs_hold = item.kind in ("H", "h", "B")
        if item.action is None:
            return
        if needs_hold != (cmd == "H"):
            if needs_hold:
                self.toast("Hold to confirm")
            return
        try:
            item.action()
        except Expired:
            self.lock("refused by the gateway")
        except self.down as e:
            log.warning("admin: %s", e)
            self.toast("Failed")

    # ---- gateway
    def _call(self, method, path, body=None, ok=(200,)):
        st, j = self.be.call(method, path, body)
        if st in (401, 403):
            raise Expired()
        if st not in ok:
            log.warning("admin: %s %s: HTTP %s", method, path.split("?")[0], st)
            raise self.down[0](f"{method}: HTTP {st}")
        return j

    def _list(self, path):
        j = self._call("GET", path)
        return [x for x in j if isinstance(x, dict)] if isinstance(j, list) else []

    def _names(self):
        return {d.get("endpoint_id"): str(d.get("name", "?")) for d in self._list("/devices")}

    def _go(self, view, arg=None):
        self._stack.append([view, arg, 0])
        self._load()

    def _back(self, n=1):
        del self._stack[len(self._stack) - n:]
        self._load()

    def _use_dashboard(self):
        self.toast("Use dashboard")

    def _load(self):
        """Read what the top view shows and build its rows."""
        if not self.unlocked or not self._stack:
            return
        view, arg, _ = self._stack[-1]
        try:
            self._title, rows = getattr(self, "_view_" + view)(arg)
        except Expired:
            self.lock("refused by the gateway")
            return
        except self.down as e:
            log.warning("admin: %s", e)
            self._title, rows = "Admin", [row(".", "No answer", "r"), row(">", "Try again", action=self._load)]
        self._rows = rows
        sig = (view, str(arg), tuple((r.kind, r.key if r.key is not None else r.text) for r in rows))
        if sig != self._sig:
            self._sig = sig
            self.gen = (self.gen + 1) % 256

    def changed(self, kind):
        """A gateway event: reload the view if it shows that kind of thing."""
        if self.unlocked and self._stack:
            view = self._stack[-1][0]
            if kind == "automations_changed" and view in ("home", "rules", "rule") \
                    or kind == "registry_changed" and view in ("pending", "nodes"):
                self._load()

    # ---- views
    def _view_home(self, _):
        st, j = self.be.call("GET", "/admin/automations/kill-switch")
        if st in (401, 403):
            raise Expired()
        enabled = j.get("automations_enabled") if st == 200 and isinstance(j, dict) else None
        if isinstance(enabled, bool):
            big = row("B", f"AUTOMATIONS {'ON' if enabled else 'OFF'}", "g" if enabled else "r", ("kill", enabled),
                      lambda: self._kill(not enabled))
        else:
            big = row(".", "Automations: unknown", "d")
        pending = sum(len(n.get("pending_endpoints") or []) for n in self._list("/admin/nodes"))
        menu = [("Automations", "rules"), (f"Pending devices ({pending})", "pending"), ("Devices", "nodes"),
                ("Users", "users"), ("Activity", "activity"), ("System health", "health")]
        rows = [big, EMPTY] + [row(">", label, "o" if view == "pending" and pending else "w", view,
                                   lambda v=view: self._go(v)) for label, view in menu]
        rows.append(row(">", "Use the dashboard", "d", "dash", self._use_dashboard))
        return "Admin", rows

    def _kill(self, enable):
        self._call("PUT", "/admin/automations/kill-switch", {"automations_enabled": enable})
        self.toast("Automations on" if enable else "Automations off")
        self._load()

    def _last_run(self, rule_id):
        page = self._call("GET", f"/automations/{urllib.parse.quote(rule_id, safe='')}/runs?limit=1")
        items = page.get("items") if isinstance(page, dict) else None
        return items[0] if items else None

    @staticmethod
    def _rule_state(r):
        if r.get("broken"):
            return "broken", "r"
        return {"approved": ("on", "g"), "disabled": ("paused", "o"), "proposed": ("new", "d")}.get(
            r.get("status"), ("?", "d"))

    def _view_rules(self, _):
        rows = []
        for r in self._list("/automations"):
            rid = str(r.get("rule_id", ""))
            state, color = self._rule_state(r)
            last = self._last_run(rid)
            outcome = OUTCOMES.get(last.get("outcome"), "?") if last else "never ran"
            rows.append(row("t", f"{clean(r.get('name'), 19):<19} {state:<6} {outcome}", color, (rid, state),
                            lambda rid=rid: self._go("rule", rid)))
        return "Automations", rows or [row(".", "No automations", "d")]

    def _view_rule(self, rid):
        r = self._call("GET", "/automations/" + urllib.parse.quote(rid, safe=""))
        names = self._names()
        state, color = self._rule_state(r)
        last = self._last_run(rid)
        ran = f"{OUTCOMES.get(last.get('outcome'), '?')} at {hhmm(last.get('ts'))}" if last else "never"
        extra = len((r.get("condition") or {}).get("all") or [])
        rows = [row("s", f"When: {say_trigger(r.get('trigger') or {}, names)}"),
                row("s", f"Do: {say_effect(r.get('action') or {}, names)}"),
                row("s", f"Conditions: {extra} (see dashboard)" if extra else "Conditions: none", "d"),
                row("s", f"{state}, last: {ran}", color)]
        if r.get("broken") or r.get("status") == "proposed":
            rows.append(row(">", "Review in dashboard", "d", ("review", state), self._use_dashboard))
        elif r.get("status") == "approved":
            rows.append(row("H", "Hold: Pause", "o", (rid, "pause"), lambda: self._rule(rid, "disable", "Paused")))
        else:
            rows.append(row("H", "Hold: Resume", "g", (rid, "resume", r.get("updated_at")),
                            lambda: self._rule(rid, "approve", "Resumed")))
        return clean(r.get("name"), TITLE_W), rows

    def _rule(self, rid, verb, done):
        self._call("POST", f"/automations/{urllib.parse.quote(rid, safe='')}/{verb}")
        self.toast(done)
        self._load()

    def _view_pending(self, _):
        rows = []
        for node in self._list("/admin/nodes"):
            for ep in node.get("pending_endpoints") or []:
                node_id, local = str(node.get("node_id", "")), str(ep.get("local_id", ""))
                caps = ",".join(str(c.get("id")) for c in ep.get("capabilities") or [])
                rows.append(row(">", f"{str(ep.get('type', '?')).capitalize()} ({caps})", "o", (node_id, local),
                                lambda a=(node_id, local, str(ep.get("type", "generic")), caps): self._go("new", a)))
        return "Pending", rows or [row(".", "Nothing pending", "d")]

    def _view_new(self, arg):
        node_id, local, kind, caps = arg
        rows = [row("s", f"Type: {kind}"), row("s", f"Reports: {caps}"), row("s", f"Node ...{node_id[-6:]}", "d"),
                row("H", "Hold: Find (blink)", key=("find", node_id), action=lambda: self._identify(node_id))]
        if kind == "lock":                   # a lock needs a risk level chosen: not on the panel
            rows.append(row(">", "Lock: use dashboard", "d", "lock", self._use_dashboard))
        else:
            rows.append(row(">", "Approve: pick a room", "g", "approve", lambda: self._go("room", arg)))
        return "New device", rows

    def _view_room(self, arg):
        rooms = sorted({str(d["room"]) for d in self._list("/devices") if d.get("room")})
        rows = [row(">", clean(r, BIG_W), key=r, action=lambda r=r: self._go("confirm", (arg, r))) for r in rooms]
        return "Which room?", rows or [row(">", "No rooms: dashboard", "d", "dash", self._use_dashboard)]

    def _free_name(self, kind, room):
        used = {str(d.get("name", "")).casefold() for d in self._list("/devices")
                if str(d.get("room", "")).casefold() == room.casefold()}
        base = kind.capitalize()
        return next(n for n in (base if i == 1 else f"{base} {i}" for i in range(1, 1000)) if n.casefold() not in used)

    def _view_confirm(self, arg):
        (node_id, local, kind, _), room = arg
        name = self._free_name(kind, room)
        return "Approve?", [row("s", f"Name: {name}"), row("s", f"Room: {room}"),
                            row("s", "Rename later in the dashboard", "d"),
                            row("H", "Hold: Approve", "g", (node_id, local, name, room),
                                lambda: self._approve(node_id, local, name, room))]

    def _approve(self, node_id, local, name, room):
        self._call("POST", f"/admin/nodes/{urllib.parse.quote(node_id, safe='')}/approve",
                   {"endpoints": [{"local_id": local, "name": name, "room": room}]})
        self.toast("Approved")
        self._back(3)                        # confirm, room, the device: back to the pending list

    def _identify(self, node_id):
        self._call("POST", f"/admin/nodes/{urllib.parse.quote(node_id, safe='')}/identify", {}, ok=(200, 202, 204))
        self.toast("Blinking")

    def _view_nodes(self, _):
        rows = [row("s", "Hold a line to Find it", "d")]
        for node in self._list("/admin/nodes"):
            node_id = str(node.get("node_id", ""))
            names = [str(e.get("name")) for e in node.get("endpoints") or [] if e.get("name")]
            title = ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")
            status = str(node.get("status", "?"))
            rows.append(row("h", f"{clean(title or 'Node ..' + node_id[-6:], 30):<30} {status}",
                            {"online": "g", "pending": "o"}.get(status, "r"), (node_id, status),
                            lambda n=node_id: self._identify(n)))
        return "Devices", rows

    def _view_users(self, _):
        rows = [row("s", "Hold a line: pause or resume", "d")]
        for u in self._list("/admin/users"):
            uid, name, role = str(u.get("user_id", "")), str(u.get("username", "?")), str(u.get("role", "?"))
            paused = u.get("disabled") is True
            text = f"{clean(name, 20):<20} {role:<7} {'paused' if paused else 'active'}"
            color = "o" if paused else "w"
            if role == "admin" or name in (PANEL_USER, ADMIN_USER):      # pausing these could lock the house out
                rows.append(row("t", text, "d", (uid, paused), self._use_dashboard))
            else:
                rows.append(row("h", text, color, (uid, paused), lambda uid=uid, p=paused: self._pause(uid, not p)))
        return "Users", rows

    def _pause(self, uid, disabled):
        self._call("PATCH", "/admin/users/" + urllib.parse.quote(uid, safe=""), {"disabled": disabled})
        self.toast("Paused" if disabled else "Resumed")
        self._load()

    def _view_activity(self, _):
        page = self._call("GET", f"/admin/action-log?limit={ACTIVITY_N}")
        names = self._names()
        scenes = {s.get("scene_id"): str(s.get("name", "?")) for s in self._list("/scenes")}
        items = page.get("items") if isinstance(page, dict) else None
        rows = [row("s", say_action(e, names, scenes), "r" if e.get("status") in FAILED else "w", e.get("id"))
                for e in (items or [])[:ACTIVITY_N] if isinstance(e, dict)]
        return "Activity", rows or [row(".", "Nothing yet", "d")]

    def _view_health(self, _):
        j = self._call("GET", "/system/health")
        j = j if isinstance(j, dict) else {}

        def line(label, ok, text):
            color = ok if ok in ("g", "o", "r") else {True: "g", False: "r"}.get(ok, "d")
            return row("s", f"{label:<14} {text}", color, label)

        rows = [line(clean(n.get("name"), 14), n.get("up") is True, "UP" if n.get("up") is True else "DOWN")
                for n in j.get("nodes") or [] if isinstance(n, dict)]
        live = self.live()
        if live is not None:
            rows.append(line("panel updates", live, "live" if live else "polling every 2 s"))
        try:
            rows += self._health_admin(j.get("admin"), line)
        except (TypeError, ValueError, KeyError, AttributeError):
            pass                             # gateway.yaml 3.1.0 fields: absent or odd, show what we have
        return "Health", rows or [row(".", "No data", "d")]

    @staticmethod
    def _health_admin(a, line):
        if not isinstance(a, dict):
            return []
        rows = []

        def get(group, key):
            g = a.get(group)
            return g.get(key) if isinstance(g, dict) else None

        def state(ok):
            return {True: "OK", False: "DOWN"}.get(ok, "--")

        ms = get("llm", "latency_ms")
        if get("llm", "ok") is not None:
            rows.append(line("LLM", get("llm", "ok"), state(get("llm", "ok")) + (f", {ms:.0f} ms" if ms is not None else "")))
        for group, label in (("vision", "Vision"), ("speech", "Speech")):
            if get(group, "ok") is not None:
                rows.append(line(label, get(group, "ok"), state(get(group, "ok"))))
        total, online = get("nodes", "total"), get("nodes", "online")
        # The dashboard's rule: green when all answer, red when none does, amber in between. Names follow the row.
        color = "o"
        if total is not None and online is not None:
            color = "g" if online == total else "r" if online == 0 else "o"
            rows.append(line("Nodes", color, f"{online} of {total} online"))
        for name in (get("nodes", "stale") or [])[:5]:
            rows.append(line("  offline", color, clean(name, 22)))
        for key, label in (("brain_pct", "Disk brain"), ("vlmpi_pct", "Disk vlmpi")):
            pct = get("disk", key)
            if pct is not None:
                color = "r" if pct >= CRITICAL_PCT else "o" if pct >= WARN_PCT else "g"
                rows.append(line(label, color, f"{pct}% used"))
        if isinstance(a.get("backup"), dict):
            age = get("backup", "age_hours")
            color = "o" if age is None or BACKUP_WARN_H < age <= BACKUP_CRITICAL_H else "g" if age <= BACKUP_WARN_H else "r"
            rows.append(line("Backup", color, "none yet" if age is None else f"{age:.0f} h ago"))
        size = get("db", "bytes")
        if size is not None:
            rows.append(line("Database", None, f"{size / 1e6:.1f} MB, WAL {(get('db', 'wal_bytes') or 0) / 1e6:.1f}"))
        return rows

    # ---- what the Uno should be showing
    def message(self):
        if not self.configured:
            return "Not set up"
        left = self.lockout.remaining()
        if left > 0:
            self._message = f"Locked {int(left + 0.999) // 60}:{int(left + 0.999) % 60:02d}"
        return self._message

    def lines(self):
        """{slot: line} in sending order, for the bridge's delta output. Empty while the tab is not open."""
        if not self.open:
            return {}
        if not self.unlocked:
            return {"AK": f"AK {self.message()}"}
        view = self._stack[-1]
        top = max(0, len(self._rows) - PAGE)
        view[2] = max(0, min(view[2], top))
        out = {"AS": f"AS {min(len(self._rows), 99)} {view[2]} {self.gen} {clean(self._title, TITLE_W)}"}
        for slot in range(PAGE):
            index = view[2] + slot
            item = self._rows[index] if index < len(self._rows) else EMPTY
            width = SMALL_W if item.kind in "sth" else BIG_W
            text = "".join(c for c in item.text if 32 <= ord(c) < 127)[:width].rstrip()
            out["AR", slot] = f"AR {slot} {item.kind}{item.color} {text}".rstrip()
        return out


# ---------------------------------------------------------------- setup on the Pi (run with sudo, hidden prompts)
ETC_DIR = "/etc/edge-agent/secrets"
DROPIN_DIR = "/etc/systemd/system/edge-panel.service.d"
STATE_FILE = "/var/lib/edge-panel/lockout.json"
PIN_FILE = "panel-admin" + ".pin"                    # file names under ETC_DIR, not values
PASSWORD_FILE = "panel-admin" + ".password"


def write_secret(directory, name, text):
    path = os.path.join(directory, name)
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def write_dropin(secrets_dir, dropin_dir):
    """The unit may only name credentials that exist, so they are added here as the files appear."""
    os.makedirs(dropin_dir, mode=0o755, exist_ok=True)
    lines = [f"LoadCredential={n}:{secrets_dir}/{n}" for n in (PIN_FILE, PASSWORD_FILE)
             if os.path.exists(os.path.join(secrets_dir, n))]
    path = os.path.join(dropin_dir, "50-admin.conf")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("[Service]\n" + "".join(x + "\n" for x in lines))
    os.chmod(path, 0o644)
    return path


def set_pin(secrets_dir=ETC_DIR, dropin_dir=DROPIN_DIR, state=STATE_FILE, ask=getpass.getpass, say=print):
    first = ask(f"New panel PIN ({PIN_MIN} to {PIN_MAX} digits): ")
    if not valid_pin(first):
        say("not accepted: digits only, 4 to 8 of them. Nothing written.")
        return 1
    if ask("Repeat: ") != first:
        say("they differ. Nothing written.")
        return 1
    if len(first) < PIN_WARN:
        say(f"warning: a PIN shorter than {PIN_WARN} digits is easy to watch or guess.")
    path = write_secret(secrets_dir, PIN_FILE, hash_pin(first))
    write_dropin(secrets_dir, dropin_dir)
    if state and os.path.exists(state):
        os.remove(state)                     # a new PIN starts with no lockout
    say(f"stored a salted hash in {path} (600). Now: sudo systemctl daemon-reload && sudo systemctl restart edge-panel")
    return 0


def setup_admin(backend_for, secrets_dir=ETC_DIR, dropin_dir=DROPIN_DIR, ask=getpass.getpass, ask_name=input,
                say=print, down=(OSError,)):
    """Create (or reset) the gateway account `panel-admin` with role admin, using an existing admin's login."""
    admin = ask_name("Existing admin username: ").strip()
    admin_password = ask(f"Password of {admin}: ")
    new = ask(f"New password for {ADMIN_USER} (at least 8 characters, not the PIN): ")
    if len(new) < 8 or len(new) > 256 or new.isdigit() and len(new) <= PIN_MAX:
        say("not accepted: at least 8 characters, and not just a PIN. Nothing changed.")
        return 1
    if ask("Repeat: ") != new:
        say("they differ. Nothing changed.")
        return 1
    be = backend_for(admin, lambda: admin_password)
    try:
        be.login_now()
        st, _ = be.call("POST", "/admin/users", {"username": ADMIN_USER, "password": new, "role": "admin", "rooms": []})
        if st == 409:                        # exists: set its password and role, and enable it
            st, users = be.call("GET", "/admin/users")
            found = [u for u in users if u.get("username") == ADMIN_USER] if st == 200 and isinstance(users, list) else []
            if found:
                st, _ = be.call("PATCH", "/admin/users/" + urllib.parse.quote(str(found[0]["user_id"]), safe=""),
                                {"password": new, "role": "admin", "disabled": False})
    except down as e:
        say(f"failed: {e}")
        return 1
    finally:
        be.drop()
    if st not in (200, 201):
        say(f"failed: HTTP {st} (is {admin} an admin?)")
        return 1
    write_secret(secrets_dir, PASSWORD_FILE, new)
    write_dropin(secrets_dir, dropin_dir)
    say(f"account {ADMIN_USER} is ready; its password is stored (600). "
        "Now: sudo systemctl daemon-reload && sudo systemctl restart edge-panel")
    return 0


def read_file(directory, name):
    """-> a function returning the file's text, or raising OSError."""
    def read():
        if not directory:
            raise OSError("no credentials directory")
        with open(os.path.join(directory, name), encoding="utf-8") as f:
            return f.read().rstrip("\r\n")
    return read
