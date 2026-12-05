#!/usr/bin/env python3
"""Edge Home panel bridge: USB serial <-> Uno touch panel (tft_panel.ino v1 or v2) <-> gateway (REST + WebSocket).

    python panel_bridge.py --port COM8 --fake                          demo data, no gateway
    python panel_bridge.py --gateway https://... --probe               log in, print what the panel would read, exit
    python panel_bridge.py --port /dev/edge-panel --gateway http://127.0.0.1:8000 --password-file FILE
    sudo python3 -I panel_bridge.py --set-pin | --setup-admin          on the brain, for the Admin tab (hidden prompts)

Needs pyserial (Debian: apt install python3-serial) and nothing else. --probe needs no serial library.

Serial protocol, 115200, one ASCII line per message of at most 47 characters. The sketch says which version it is with
`HELLO panel1 v1|v2`; until it does, v1 is assumed (the v1.3 sketch keeps working with this bridge).
    to the Uno    PING | DN n gen | D i type state risk name | V i [value] | SN n | S i name | Y llm vlm stt pending
                  | T HH:MM | TOAST text
    v2 adds       DN total gen off | SN total off   (D, V, S then number the 6 visible slots)  | Y ... live
                  | PING n | AK message | AS total off gen title | AR slot kind+color text
    from the Uno  HELLO | SYNC | A T|S index gen | HB | PONG | CAL... | TST...
    v2 adds       W D|S|A off | PONG n drawn | N | X | K 0-9<> | R slot gen | H slot gen | G | Q | TL level

The panel never confirms a `risk: confirm` action. Passwords are read from files or hidden prompts and are never logged
or sent to the Uno; neither are PIN digits (see panel_admin.py). One thread handles serial reads, taps, refreshes and
gateway events, so they cannot overlap; the WebSocket reader thread only queues what arrives.

The Uno has a 64-byte receive buffer that it does not read while it redraws, so only lines that changed are sent, a
few ms apart, and each changed line is sent once more a second later in case it was lost.

A state event from the gateway is pushed within COALESCE_S. While the WebSocket is down the devices are polled every
FALLBACK_S, and the v2 System screen says so.

After an accepted tap the new state is shown at once and kept until the gateway reports it (or OPTIMISTIC_S). A
device that is online but reports no value keeps its last one for HOLD_S. Offline and gateway-down show at once.

The Uno shows the link red after 15 s without a line. Every gateway request has a hard total deadline (HTTP_TIMEOUT_S)
and a PING goes out before a request if the line has been quiet, so a chain of slow requests never adds up to silence.
"""
import argparse
import collections
import dataclasses
import http.client
import json
import logging
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))    # `python3 -I` does not add the script's directory
import panel_admin  # noqa: E402
import panel_ws  # noqa: E402

log = logging.getLogger("panel")

MAXDEV, MAXSCN, NAMELEN = 12, 6, 11              # what the v1 sketch holds
MAXDEV2, MAXSCN2, WINDOW, ROW = 48, 24, 6, 3     # v2: the lists are windowed, 6 tiles of 3 per row
COALESCE_S = 0.05                                # gateway events within this are one push
FALLBACK_S = 2.0                                 # device poll while the WebSocket is down
LIVE_GRACE_S = 3.0                               # a reconnect shorter than this is not shown as polling
SERIAL_TIMEOUT_S = 0.02                          # how long a loop turn waits for the Uno
PROBE_EVERY = 10                                 # log latency figures after this many samples
PING_S, DEVICES_S, SLOW_S = 5.0, 20.0, 60.0      # keep-alive, device refresh, scenes + health refresh
SYNC_MIN_S = 2.0                                 # a chattering Uno cannot make us hammer the gateway
RESEND_S = 1.0                                   # once more: after SYNC, an action or a change
LINE_GAP_S = 0.02                                # between lines: the Uno buffers only 64 bytes
TILE_GAP_S = 0.06                                # after a line that repaints a tile: the redraw is slower [est]
REDRAW_GAP_S = 0.3                               # after a count change the sketch redraws the whole body [est]
OPTIMISTIC_S = 10.0                              # show the state just set until the gateway reports it
HOLD_S = 10.0                                    # online but no value: keep the last one this long
HOLD_POLL_S = 2.0                                # read the devices this often while either of the two is active
SETTLE_S = 2.5                                   # opening the port resets the Uno
UNO_LINK_TIMEOUT_S = 15.0                        # the sketch's limit without any line from us
HTTP_TIMEOUT_S = 6.0                             # whole request; the gateway itself gives up on the hub after 5 s
QUIET_S = 1.0                                    # quiet for this long: PING before starting a request
MAX_LINE, MAX_BODY = 128, 1_000_000
LOGIN_BAD_PW_S, LOGIN_MAX_WAIT_S, LOCKOUT_DEFAULT_S = 300.0, 3600.0, 900.0
LOOPBACK = ("127.0.0.1", "localhost", "::1")
TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
# the only lines from the Uno that are ever written to the log: key presses (the PIN) and anything garbled are not
LOGGED_RE = re.compile(r"^(HELLO panel1 v\d|SYNC|A [TS] \d{1,3} \d{1,3}|W [DS] \d{1,3}|CAL( -?\d{1,5}){4}|TL \d)$")
ADMIN_CMDS = ("N", "X", "K", "R", "H", "G", "Q")


@dataclasses.dataclass
class Device:
    id: str
    name: str
    type: str                # L O F C S K X
    state: str               # '1' on/online, '0' off, 'u' offline or unknown
    risky: bool = False
    value: str = ""
    online: bool = True      # False shows OFFLINE at once; True with state 'u' is held for HOLD_S


class NeedsApp(Exception):
    """The gateway wants a human confirmation (risk: confirm). The panel never confirms."""


class ActionFailed(Exception):
    """The gateway answered and did not do it."""


class GatewayDown(Exception):
    """No usable answer from the gateway (unreachable, error, or not logged in)."""


class LoginBlocked(GatewayDown):
    """Waiting before the next login attempt (lockout or rejected password)."""


def clean(s, n):
    s = "".join(ch for ch in str(s) if 32 <= ord(ch) < 127)
    return s[:n].strip() or "?"


class FakeBackend:
    def __init__(self):
        self._d = [
            Device("l1", "Bedroom", "L", "1"),
            Device("l2", "Lamp", "L", "0"),
            Device("f1", "Fan", "F", "0"),
            Device("o1", "Outlet1", "O", "0"),
            Device("c1", "Cover", "C", "0"),
            Device("s1", "Presence", "S", "1", value="Clear"),
            Device("k1", "Front door", "K", "1", risky=True),
            Device("l3", "Test light", "L", "u", online=False),
        ]
        self._s = [("night", "Night"), ("movie", "Movie"), ("away", "Away"), ("all-off", "All off")]

    def devices(self):
        return [dataclasses.replace(d) for d in self._d]

    def scenes(self):
        return list(self._s)

    def toggle(self, shown):
        for d in self._d:
            if d.id == shown.id and d.state in "01" and d.type in "LFO":
                d.state = "0" if shown.state == "1" else "1"
                return True
        raise ActionFailed("device unavailable")

    def run_scene(self, scene_id):
        types = "L" if scene_id == "movie" else "LFO"
        for d in self._d:
            if d.type in types and d.state == "1":
                d.state = "0"

    def status(self):
        return (1, 1, 1, 1)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                                  # never carry a token or password to another address


class GatewayBackend:
    """The gateway as a limited `member` account.

    `read_password` is called at each login. Refresh tokens are single use; there is one thread, so there are never
    two refreshes at once. A failed login is never retried immediately: 429 waits Retry-After, a rejected password
    waits 5 minutes and doubles (the gateway locks out after 5 failures in 15 minutes)."""

    def __init__(self, base_url, username, read_password, clock=time.monotonic, timeout=HTTP_TIMEOUT_S):
        u = urllib.parse.urlsplit(base_url)
        if not (u.scheme == "https" or (u.scheme == "http" and u.hostname in LOOPBACK)):
            raise ValueError("--gateway must be https://, or http:// on this machine only")
        self.base = base_url.rstrip("/")
        self.user, self.read_password = username, read_password
        self.clock, self.timeout = clock, timeout
        self.heartbeat = lambda: None                      # called before each request; the Bridge sets it
        self.access = self.refresh_tok = self.role = None
        self.raw = {}                                       # endpoint id -> the gateway's last description of it
        self.expires = 0.0
        self.blocked_until = 0.0
        self.rejected = 0
        # no proxy from the environment, no redirects
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    # ---- http ----
    def _http(self, method, path, body=None, token=None):
        """-> (status, parsed JSON or {}, headers). Raises GatewayDown when there is no HTTP answer at all."""
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        self.heartbeat()
        status, headers, raw = self._exchange(req, f"{method} {path}")
        try:
            parsed = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, RecursionError):
            parsed = {}
        return status, parsed, headers

    def _exchange(self, req, what):
        """One request with a deadline for the WHOLE exchange: a socket timeout alone restarts with every byte received."""
        box = []

        def work():
            try:
                try:
                    r = self._opener.open(req, timeout=self.timeout)
                except urllib.error.HTTPError as e:
                    r = e
                with r:
                    box.append((r.code, r.headers, r.read(MAX_BODY)))
            except Exception as e:                            # handed to the caller's thread
                box.append(e)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(self.timeout)
        if not box:                                           # abandoned; a POST is not repeated (it may have happened)
            raise GatewayDown(f"{what}: no answer in {self.timeout:g} s")
        if isinstance(box[0], Exception):                     # URLError and socket timeouts are OSError
            if isinstance(box[0], (OSError, http.client.HTTPException)):
                raise GatewayDown(f"{what}: {type(box[0]).__name__}") from None
            raise box[0]
        return box[0]

    # ---- tokens ----
    def _store(self, j):
        try:
            self.access, self.refresh_tok = str(j["access_token"]), str(j["refresh_token"])
        except (KeyError, TypeError):
            raise GatewayDown("token answer without tokens") from None
        self.expires = self.clock() + 14 * 60            # access tokens last 15 min by default
        self.role = j.get("role")
        self.rejected = 0

    @staticmethod
    def _retry_after(headers, default):
        try:
            return max(1.0, float(headers.get("Retry-After")))
        except (TypeError, ValueError):
            return default

    def _login(self):
        wait = self.blocked_until - self.clock()
        if wait > 0:
            raise LoginBlocked(f"login paused for {int(wait) + 1} s")
        try:
            password = self.read_password()
        except OSError as e:
            raise GatewayDown(f"cannot read the password file ({type(e).__name__})") from None
        if not password:
            raise GatewayDown("the password is empty")
        st, j, headers = self._http("POST", "/auth/login", {"username": self.user, "password": password})
        if st == 200:
            self._store(j)
            log.info("logged in")
            return
        if st == 429:
            wait = self._retry_after(headers, LOCKOUT_DEFAULT_S)
        elif st in (400, 401, 403):
            self.rejected += 1
            wait = min(LOGIN_BAD_PW_S * 2 ** (self.rejected - 1), LOGIN_MAX_WAIT_S)
        else:
            raise GatewayDown(f"login: HTTP {st}")
        self.blocked_until = self.clock() + wait
        log.error("login refused (HTTP %s); next attempt in %d s", st, int(wait))
        raise LoginBlocked(f"login refused: HTTP {st}")

    def _token(self):
        if self.access and self.clock() < self.expires:
            return self.access
        if self.refresh_tok:
            st, j, headers = self._http("POST", "/auth/refresh", {"refresh_token": self.refresh_tok})
            if st == 200:
                self._store(j)
                return self.access
            if st not in (400, 401, 403):                # busy or broken: keep the token, try later
                raise GatewayDown(f"refresh: HTTP {st}")
            self.refresh_tok = None                      # revoked or already used: log in again
        self.access = None
        self._login()
        return self.access

    def drop(self):
        """Forget the tokens. The back-off after a refused login is kept."""
        self.access = self.refresh_tok = self.role = None
        self.expires = 0.0

    def login_now(self):
        self.drop()
        self._login()

    def ws_ticket(self):
        """A single-use ticket. The socket ends with the access token that asked for it, so ask with a young one."""
        if self.refresh_tok and self.expires - self.clock() < 13 * 60:
            self.access = None
        st, j, headers = self._http("POST", "/ws/ticket", None, self._token())
        if st == 429:
            raise panel_ws.RateLimited(self._retry_after(headers, panel_ws.LIMITED_MIN_S))
        if st == 401:
            self.access = None
        ticket = j.get("ticket") if isinstance(j, dict) else None
        if st != 200 or not isinstance(ticket, str) or not TICKET_RE.match(ticket):
            raise GatewayDown(f"POST /ws/ticket: HTTP {st}")
        return ticket

    def call(self, method, path, body=None):
        st, j, _ = self._http(method, path, body, self._token())
        if st == 401:                                    # nothing was executed, so one retry is safe
            self.access = None
            st, j, _ = self._http(method, path, body, self._token())
        return st, j

    def _get_list(self, path):
        st, j = self.call("GET", path)
        if st != 200 or not isinstance(j, list):
            raise GatewayDown(f"GET {path}: HTTP {st}")
        return [x for x in j if isinstance(x, dict)]

    # ---- mapping ----
    @staticmethod
    def _val(x):
        return x.get("value") if isinstance(x, dict) else x

    @staticmethod
    def _letter(t):
        t = str(t or "").lower()
        for key, ch in (("light", "L"), ("lamp", "L"), ("outlet", "O"), ("plug", "O"), ("switch", "O"), ("fan", "F"),
                        ("cover", "C"), ("blind", "C"), ("curtain", "C"), ("sensor", "S"), ("lock", "K")):
            if key in t:
                return ch
        return "X"

    def _device(self, it):
        typ = self._letter(it.get("type"))
        state = it.get("state") if isinstance(it.get("state"), dict) else {}
        s, value = "u", ""                               # unknown unless the gateway says otherwise
        if it.get("online") is True:
            if typ == "S":
                s, value = "1", "--"                     # the sketch shows ON for an empty value
                for k in ("temperature", "motion", "humidity"):
                    if k in state:
                        v = self._val(state[k])
                        if v is None:
                            value = "--"
                        elif k == "motion":
                            value = "Motion" if v else "Clear"
                        elif k == "temperature" and isinstance(v, (int, float)):
                            value = f"{v:.1f}C"
                        else:
                            value = str(v)
                        break
            elif typ == "C":
                pos = self._val(state.get("position"))
                if isinstance(pos, (int, float)):
                    s, value = ("1" if pos > 0 else "0"), f"{int(pos)}%"
            else:
                power = self._val(state.get("power"))
                if power is not None:
                    s = "1" if power else "0"
                elif typ == "K":                         # online, not switchable by power: show it, not OFFLINE
                    lock = self._val(state.get("lock"))
                    s, value = "1", {"locked": "Locked", "unlocked": "Unlckd"}.get(lock, "--")
                elif typ == "X":
                    s, value = "1", "--"
        return Device(str(it.get("endpoint_id", "")), str(it.get("name", "?")), typ, s,
                      risky=(it.get("risk") == "confirm"), value=value, online=it.get("online") is True)

    def devices(self):
        self.raw = {str(it["endpoint_id"]): it for it in self._get_list("/devices") if it.get("endpoint_id")}
        return self.cached_devices()

    def cached_devices(self):
        return [self._device(it) for it in self.raw.values()]

    def apply_state(self, endpoint_id, values):
        """A `state` event on top of the last read. -> False if that device is not known (read the list again)."""
        item = self.raw.get(endpoint_id)
        if item is None or not isinstance(values, dict):
            return False
        old = item.get("state") if isinstance(item.get("state"), dict) else {}
        item["state"] = {**old, **values}
        return True

    def scenes(self):
        return [(str(it["scene_id"]), str(it.get("name") or it["scene_id"]))
                for it in self._get_list("/scenes") if it.get("scene_id")]

    # ---- actions: a POST is never repeated after a network error (it may have happened) ----
    def _action(self, path, body=None):
        st, j = self.call("POST", path, body)
        j = j if isinstance(j, dict) else {}
        if st == 409 and (j.get("error") == "confirmation_required" or j.get("status") == "needs_confirmation"):
            raise NeedsApp()
        if st != 200 or j.get("ok") is False:
            raise ActionFailed(f"HTTP {st} {clean(j.get('error', ''), 40) if j.get('error') else ''}".strip())
        return j

    def toggle(self, shown):
        """Set the opposite of what the panel SHOWS (not of what changed meanwhile). No read before the write.
        -> False if the hub accepted the command but had not yet read the new state back."""
        if shown.state not in ("0", "1"):
            raise ActionFailed("offline or unknown")
        if shown.type == "K" or (shown.type == "X" and shown.value):      # no power to flip
            if shown.risky:
                raise NeedsApp()
            raise ActionFailed("not toggleable from the panel")
        if shown.type not in ("L", "O", "F", "X"):
            raise ActionFailed("not toggleable from the panel")
        path = "/devices/" + urllib.parse.quote(shown.id, safe="") + "/set"
        return self._action(path, {"capability": "power", "value": shown.state != "1"}).get("verified") is not False

    def run_scene(self, scene_id):
        self._action("/scenes/" + urllib.parse.quote(scene_id, safe="") + "/run")

    def status(self):
        # "up" only means the service ANSWERED: a model that failed to load still counts as up.
        st, j = self.call("GET", "/system/health")
        if st != 200 or not isinstance(j, dict):
            return (2, 2, 2, 0)
        up = {n.get("name"): n.get("up") is True for n in j.get("nodes", []) if isinstance(n, dict)}

        def f(k):
            return (1 if up[k] else 0) if k in up else 2

        # speech runs on vision-node, so it has no row of its own; the pending count is admin-only (always 0)
        return (f("agent"), f("vision-node"), f("vision-node"), 0)

    def probe(self):
        for path in ("/devices", "/scenes", "/system/health"):
            st, j = self.call("GET", path)
            print(f"--- GET {path} -> {st}")
            print(json.dumps(j, indent=1)[:2500])


class Bridge:
    """Protocol logic for one serial port at a time. `step()` must be called repeatedly."""

    def __init__(self, backend, clock=time.monotonic, gen=None, sleep=time.sleep, events=None, admin=None):
        self.be, self.clock, self.sleep = backend, clock, sleep
        self.events, self.admin = events, admin      # panel_ws.EventStream and panel_admin.AdminUI, or None
        self.proto = 1                       # what the sketch said in HELLO
        self.win = {"D": 0, "S": 0}          # first item of the visible window (v2)
        self.flush_at = None                 # gateway events are waiting to be pushed until then
        self.event_at = None                 # when the first of them arrived
        self.refetch = self.refetch_slow = False
        self.down_since = float("-inf")
        self.next_count = 0.0
        self.probes = {}                     # number -> when the event that the probe follows arrived
        self.probe_n = 0
        self.latency = collections.deque(maxlen=200)
        self.measured = 0
        self.ser = None
        self.buf = b""
        self.queue = []                      # (line from the Uno, (devices, scenes) its screen showed then)
        self.gen = random.randrange(256) if gen is None else gen      # an old screen should not match a new process
        self._sig = None
        self.up = False
        self.devs, self.scn = [], []                                  # exactly what the panel was last sent
        self._devices, self._scenes, self._status = [], [], (2, 2, 2, 0)
        self.sent = {}                       # slot -> line the Uno was last given
        self.again = {}                      # slot -> when to send that line once more
        self.optimistic = {}                 # device id -> (state set, until, the hub had read it back)
        self.known = {}                      # device id -> (state, value) last reported
        self.missing = {}                    # device id -> online without a value since
        self.next_ping = self.next_devices = self.next_slow = 0.0
        self.resend_at = None
        self.fetched_at = float("-inf")
        self.sent_at = self.free_at = float("-inf")
        if hasattr(backend, "heartbeat"):
            backend.heartbeat = self.heartbeat
        if admin is not None:
            admin.toast = self.toast
            admin.live = self.live
            if admin.be is not None:
                admin.be.heartbeat = self.heartbeat

    def live(self):
        """-> True/False for the System screen, None if this bridge has no WebSocket at all."""
        if self.events is None:
            return None
        return self.events.live or self.clock() - self.down_since < LIVE_GRACE_S

    def toast(self, text):
        if self.ser is not None:
            self.send("TOAST " + text[:16])

    # ---- serial ----
    def attach(self, port):
        self.ser, self.buf, self.queue = port, b"", []
        self.sent, self.again = {}, {}                   # a new port: the Uno has nothing
        self.next_ping = self.next_devices = self.next_slow = self.clock()
        self.resend_at = None
        self.free_at = float("-inf")
        self.proto, self.win, self.probes = 1, {"D": 0, "S": 0}, {}    # opening the port resets the Uno: it says HELLO
        if self.admin is not None:
            self.admin.leave()

    def send(self, line, pause=LINE_GAP_S):
        """Write one line, no sooner than the pause asked for by the line before."""
        wait = self.free_at - self.clock()
        if wait > 0:
            self.sleep(wait)
        self.ser.write((line + "\n").encode("ascii", "replace"))
        self.sent_at = self.clock()
        self.free_at = self.sent_at + pause

    def ping(self):
        self.next_ping = self.clock() + PING_S
        self.send("PING")

    def heartbeat(self):
        if self.ser is not None and self.clock() - self.sent_at >= QUIET_S:
            self.ping()

    def _take(self, data):
        """Queue complete lines, each with what the screen showed when it arrived."""
        if not data:
            return
        self.buf += data
        while b"\n" in self.buf:
            raw, self.buf = self.buf.split(b"\n", 1)
            self.queue.append((raw, (self.devs, self.scn)))
        if len(self.buf) > MAX_LINE:
            self.buf = b""

    def step(self):
        """One loop turn: read what arrived, then the timers. Serial errors (OSError) go to the caller."""
        self._take(self.ser.read(getattr(self.ser, "in_waiting", 0) or 1))     # returns as soon as something is there
        while self.queue:
            self._line(*self.queue.pop(0))
        if self.events is not None:
            self._events()
        now = self.clock()
        if now >= self.next_ping:
            self.ping()
        if self.flush_at is not None and now >= self.flush_at:
            self._flush()
        if now >= self.next_devices:
            self.refresh()
        elif self.resend_at is not None and now >= self.resend_at:
            self.resend_at = None
            self.push(full=True, repeat=False)           # no gateway request
        self._admin_tick()
        self._send_again()

    def _line(self, raw, shown):
        line = raw[:MAX_LINE].decode("ascii", "replace").strip()
        if not line or line in ("HB", "PONG") or line.startswith(("RAW", "TST")):
            return
        if line.startswith("PONG "):
            self._pong(line.split())
            return
        if LOGGED_RE.match(line):
            log.info("<- %r", line)
        try:
            self.handle(line, shown)
        except OSError:
            raise
        except Exception as e:                           # a bad line must not stop the bridge
            log.warning("ignored a line from the panel: %s", type(e).__name__)

    # ---- gateway events ----
    def _events(self):
        for what, at, msg in self.events.poll():
            now = self.clock()
            if what == "open":                           # events were missed while it was down: read everything
                self.refetch = self.refetch_slow = True
                self.flush_at = now
            elif what == "closed":
                if now - self.down_since > LIVE_GRACE_S:
                    self.down_since = now
                self.next_devices = min(self.next_devices, now + FALLBACK_S)
            else:
                self._event(at, msg)
        if self.up and self.sent.get("Y", "").endswith(" 1") and self.live() is False:
            self.push()                                  # the System screen must say that it polls now

    def _event(self, at, msg):
        kind = msg.get("type")
        if kind in ("registry_changed", "automations_changed") and self.admin is not None and self.admin.open:
            self.admin.changed(kind)
            self._admin_push()
        if kind == "state":
            ep = msg.get("endpoint_id")
            if not (isinstance(ep, str) and self.up and self.be.apply_state(ep, msg.get("values"))):
                self.refetch = True
        elif kind == "registry_changed":                 # also: a node went online or offline
            self.refetch = True
        elif kind == "scenes_changed":
            self.refetch = self.refetch_slow = True
        else:
            return
        if self.flush_at is None:
            self.flush_at, self.event_at = self.clock() + COALESCE_S, at

    def _flush(self):
        refetch, slow, at = self.refetch, self.refetch_slow, self.event_at
        self.flush_at = self.event_at = None
        self.refetch = self.refetch_slow = False
        if refetch or not self.up:
            self.refresh(slow=slow, event_at=at)
            return
        self._devices = self._merge(self.be.cached_devices())
        self.next_devices = self._next_read(self.clock())
        self.push(event_at=at)

    def _pong(self, parts):
        """`PONG n drawn`: the Uno has redrawn what came after `PING n`."""
        if len(parts) != 3 or not parts[1].isdigit():
            return
        at = self.probes.pop(int(parts[1]), None)
        if at is None or parts[2] != "1":
            return                                       # nothing was drawn: that device is not on the screen
        ms = (self.clock() - at) * 1000
        self.latency.append(ms)
        self.measured += 1
        log.debug("latency: %.0f ms", ms)
        if self.measured % PROBE_EVERY == 0:
            p50, p95, worst = percentiles(self.latency)
            log.info("latency event->redraw, last %d: p50 %.0f ms, p95 %.0f ms, max %.0f ms", len(self.latency),
                     p50, p95, worst)

    # ---- admin tab ----
    def _admin_input(self, cmd, args):
        if self.admin is None:
            return
        self.admin.command(cmd, args)
        self._admin_push()

    def _admin_push(self):
        if self.admin.fresh:                             # the Uno may not have these lines (new screen, new login)
            self._forget(_is_admin_slot)
            self.admin.fresh = False
        self.push()

    def _admin_tick(self):
        a = self.admin
        if a is None or not a.open:
            return
        now = self.clock()
        if a.tick():
            self._admin_push()
        elif not a.unlocked and now >= self.next_count:   # the lockout countdown
            self.next_count = now + 1.0
            if self.sent.get("AK") not in (None, f"AK {a.message()}"):
                self.push(repeat=False)

    def _leave_admin(self):
        if self.admin is not None and self.admin.open:
            self.admin.leave()
            self._forget(_is_admin_slot)

    def _forget(self, which):
        self.sent = {k: v for k, v in self.sent.items() if not which(k)}
        self.again = {k: v for k, v in self.again.items() if not which(k)}

    # ---- state ----
    def refresh(self, slow=False, full=False, event_at=None):
        """Fetch (devices; scenes and health when due or asked) and send what changed (everything if `full`)."""
        now = self.clock()
        slow = slow or now >= self.next_slow or not self.up
        self.fetched_at = now
        try:
            devices = self.be.devices()
            if slow:
                scenes, status = self.be.scenes(), self.be.status()
                self._scenes, self._status = scenes, status
                self.next_slow = now + SLOW_S
            self._devices = self._merge(devices)
            if not self.up:
                log.info("gateway link up")
            if len(devices) > self._limit("D") or len(self._scenes) > self._limit("S"):
                log.debug("panel shows %d devices and %d scenes at most", self._limit("D"), self._limit("S"))
            self.up = True
        except GatewayDown as e:
            if self.up or self._sig is None:
                log.warning("gateway link down: %s", e)
            self.up = False
            self.optimistic, self.known, self.missing = {}, {}, {}
        self.next_devices = self._next_read(now)
        self.push(full=full, repeat=not full, event_at=event_at)

    def _limit(self, kind):
        if self.proto == 2:
            return MAXDEV2 if kind == "D" else MAXSCN2
        return MAXDEV if kind == "D" else MAXSCN

    def _merge(self, devices):
        """What to show for a fresh device list: the gateway's values, except inside the two short windows."""
        now = self.clock()
        ids = {d.id for d in devices}
        for table in (self.optimistic, self.known, self.missing):
            for gone in [k for k in table if k not in ids]:
                del table[gone]
        out = []
        for d in devices:
            if not d.online:                             # offline is news: show it at once
                for table in (self.optimistic, self.known, self.missing):
                    table.pop(d.id, None)
                out.append(d)
                continue
            missing = d.state == "u"
            if missing:
                self.missing.setdefault(d.id, now)
            else:
                self.missing.pop(d.id, None)
            if d.id in self.optimistic:
                want, until, verified = self.optimistic[d.id]
                # an old value is not news when the hub itself said it had not read the new one back yet
                if now < until and (missing or (d.state != want and not verified)):
                    out.append(dataclasses.replace(d, state=want, value=""))
                    continue
                del self.optimistic[d.id]
            if not missing:
                self.known[d.id] = (d.state, d.value)
            elif d.id in self.known and now - self.missing[d.id] < HOLD_S:
                d = dataclasses.replace(d, state=self.known[d.id][0], value=self.known[d.id][1])
            out.append(d)
        return out

    def _next_read(self, now):
        ends = [until for _, until, _ in self.optimistic.values()]
        ends += [t + HOLD_S for k, t in self.missing.items() if k in self.known and now < t + HOLD_S]
        if ends:
            return min(now + HOLD_POLL_S, *ends)
        if self.events is None:
            return now + DEVICES_S
        return now + (SLOW_S if self.events.live else FALLBACK_S)      # live: only a safety re-read

    def _frame(self):
        """-> (devices shown, scenes shown, {slot: line} in sending order). With v2 "shown" is the whole list: the
        Uno holds a window of it and names items by their place in the list."""
        v2 = self.proto == 2
        devs = self._devices[:self._limit("D")]
        if not self.up:                                  # never show a last value as current
            devs = [dataclasses.replace(d, state="u", value="") for d in devs]
        scn = self._scenes[:self._limit("S")]
        sig = ([(d.id, d.type, d.risky, d.name) for d in devs], list(scn))
        if sig != self._sig:                             # new generation when the lists change, not their states
            self._sig = sig
            self.gen = (self.gen + 1) % 256
        if v2:
            self.win = {"D": clamp_window(self.win["D"], len(devs)), "S": clamp_window(self.win["S"], len(scn))}
            d_off, s_off = self.win["D"], self.win["S"]
            d_shown, s_shown = devs[d_off:d_off + WINDOW], scn[s_off:s_off + WINDOW]
            lines = {"DN": f"DN {len(devs)} {self.gen} {d_off}"}
        else:
            d_shown, s_shown = devs, scn
            lines = {"DN": f"DN {len(devs)} {self.gen}"}
        for i, d in enumerate(d_shown):
            lines["D", i] = f"D {i} {d.type} {d.state} {1 if d.risky else 0} {clean(d.name, NAMELEN)}"
            lines["V", i] = f"V {i} {clean(d.value, 6) if d.value else ''}".rstrip()
        lines["SN"] = f"SN {len(scn)} {self.win['S']}" if v2 else f"SN {len(scn)}"
        for i, (_, name) in enumerate(s_shown):
            lines["S", i] = f"S {i} {clean(name, NAMELEN)}"
        llm, vlm, stt, pending = self._status if self.up else (2, 2, 2, 0)
        lines["Y"] = f"Y {llm} {vlm} {stt} {min(int(pending), 9)}"
        if v2:
            lines["Y"] += " 0" if self.live() is False else " 1"
            if self.admin is not None:
                lines.update(self.admin.lines())
        lines["T"] = "T " + time.strftime("%H:%M")
        return devs, scn, lines

    def push(self, full=False, repeat=True, event_at=None):
        """Send the lines that differ from what the Uno was given; all of them if asked, or if a count or the
        generation changed. With `repeat`, each changed line goes out once more after RESEND_S. With `event_at`, a
        numbered PING goes before the last tile line, to time the redraw."""
        self._take(self.ser.read(self.ser.in_waiting) if getattr(self.ser, "in_waiting", 0) else b"")  # old screen's taps
        devs, scn, lines = self._frame()
        full = full or any(self.sent.get(k, "").split()[:n] != lines[k].split()[:n] for k, n in (("DN", 3), ("SN", 2)))
        changed = [k for k, line in lines.items() if self.sent.get(k) != line]
        self.devs, self.scn = devs, scn
        timed = None
        if event_at is not None and self.proto == 2 and not full:
            tiles = [k for k in changed if isinstance(k, tuple) and k[0] in ("D", "V")]
            timed = tiles[-1] if tiles else None
        for k in (lines if full else changed):
            if k in ("DN", "SN", "AK", "AS") and self.sent.get(k, "").split()[:2] != lines[k].split()[:2]:
                pause = REDRAW_GAP_S
            else:
                pause = TILE_GAP_S if self._repaints(k) and k in changed else LINE_GAP_S
            if k == timed:
                self._probe(event_at)
            self.send(lines[k], pause)
        self.sent = lines
        if full:
            self.again = {}
        if repeat:
            due = self.clock() + RESEND_S
            self.again.update({k: due for k in changed if k != "T"})

    def _probe(self, event_at):
        now = self.clock()
        self.probes = {n: t for n, t in self.probes.items() if now - t < 5.0}
        self.probe_n = self.probe_n % 999 + 1             # never 0: the sketch reads that as no number
        self.probes[self.probe_n] = event_at
        self.send(f"PING {self.probe_n}", 0.0)           # short enough to share the buffer with the tile line

    @staticmethod
    def _repaints(slot):
        return isinstance(slot, tuple) and slot[0] in ("D", "V", "AR")

    def _send_again(self):
        now = self.clock()
        due = {k for k, at in self.again.items() if now >= at}
        if not due:
            return
        self.again = {k: at for k, at in self.again.items() if k not in due}
        for k, line in self.sent.items():                # frame order; slots that no longer exist are skipped
            if k in due:                                 # it may have been lost, so it may repaint now
                self.send(line, TILE_GAP_S if self._repaints(k) else LINE_GAP_S)

    # ---- taps ----
    def handle(self, line, shown=None):
        """`shown` is (devices, scenes) as the screen had them when the line arrived."""
        parts = line.split()
        if not parts:
            return
        if parts[0] == "HELLO":
            self.proto = 2 if parts[-1] == "v2" else 1
            self.win, self.sent, self.again, self.probes = {"D": 0, "S": 0}, {}, {}, {}
            if self.admin is not None:
                self.admin.leave()
            return                                       # SYNC follows
        if self.proto == 2:
            if parts[0] in ADMIN_CMDS:
                self._admin_input(parts[0], parts[1:])
                return
            if parts[0] == "W" and len(parts) == 3 and parts[2].isdigit():
                if parts[1] == "A":
                    self._admin_input("W", parts[2:])
                elif parts[1] in ("D", "S"):
                    self._leave_admin()
                    self._window(parts[1], int(parts[2]))
                return
        if parts == ["SYNC"]:
            if self.clock() - self.fetched_at < SYNC_MIN_S:
                self.push(full=True, repeat=False)
            else:
                self.refresh(slow=True, full=True)
            self.resend_at = self.clock() + RESEND_S
            return
        if len(parts) != 4 or parts[0] != "A" or parts[1] not in ("T", "S"):
            return                                       # unknown lines
        self._leave_admin()                              # a tap on a tile: the Admin tab is not on the screen
        kind, idx, gen = parts[1], int(parts[2]), int(parts[3])
        if gen != self.gen:                              # the panel has an old list: do nothing, send it all again
            self.send("TOAST Refreshed")
            self.refresh(full=True)
            return
        devs, scenes = shown or (self.devs, self.scn)
        items = devs if kind == "T" else scenes
        if not 0 <= idx < len(items):
            return
        item = items[idx]
        try:
            if kind == "T":
                self._expect(item, self.be.toggle(item))
            else:
                self.be.run_scene(item[0])
            self.send("TOAST Done")
        except (NeedsApp, ActionFailed, GatewayDown) as e:
            if kind == "T":
                self.optimistic.pop(item.id, None)       # show what the gateway says, now
            if isinstance(e, NeedsApp):
                self.send("TOAST Use the app")
            else:
                log.warning("action failed: %s", e)
                self.send("TOAST Failed")
        self.refresh()
        slot = idx - self.win["D"] if self.proto == 2 else idx
        if kind == "T" and (self.proto == 1 or 0 <= slot < WINDOW):   # the Uno may have been redrawing: once more
            self.again["D", slot] = self.again["V", slot] = self.clock() + RESEND_S

    def _window(self, kind, offset):
        """The Uno scrolled: it moved the rows it keeps and wants the rest. Do the same to what it is known to have."""
        total = len(self.devs if kind == "D" else self.scn)
        new = clamp_window(offset, total)
        delta, self.win[kind] = new - self.win[kind], new
        prefixes = ("D", "V") if kind == "D" else ("S",)
        mine = {k: v for k, v in self.sent.items() if isinstance(k, tuple) and k[0] in prefixes}
        self._forget(lambda k: k in mine)
        kept = {}
        if delta and new == offset and abs(delta) < WINDOW:
            for (p, slot), line in mine.items():
                to = slot - delta
                if 0 <= to < WINDOW:
                    kept[p, to] = f"{p} {to}" + line[len(f"{p} {slot}"):]
        self.sent.update(kept)
        # The sketch ignores rows until it hears DN/SN, so send that even if the clamped window did not move.
        head, parts = ("DN", 3) if kind == "D" else ("SN", 2)
        if head in self.sent:
            self.sent[head] = " ".join(self.sent[head].split()[:parts])
        self.push()
        due = self.clock() + RESEND_S
        self.again.update({k: due for k in kept if k in self.sent})   # in case the Uno's rows are not what we think

    def _expect(self, item, verified):
        """The set was accepted: show the new state at once, before reading it back."""
        want = "0" if item.state == "1" else "1"
        self.optimistic[item.id] = (want, self.clock() + OPTIMISTIC_S, verified)
        self._devices = [dataclasses.replace(d, state=want, value="") if d.id == item.id else d for d in self._devices]
        self.push()


def _is_admin_slot(k):
    return k in ("AK", "AS") or isinstance(k, tuple) and k[0] == "AR"


def clamp_window(offset, total):
    """A window starts on a row, and the last one shows the last row."""
    last = max(0, -(-total // ROW) * ROW - WINDOW)
    return min(max(0, offset // ROW * ROW), last)


def percentiles(samples):
    """-> (p50, p95, max), nearest rank."""
    ordered = sorted(samples)

    def rank(p):
        return ordered[max(0, -(-p * len(ordered) // 100) - 1)]

    return rank(50), rank(95), ordered[-1]


def serve(open_port, bridge, stop=lambda: False, sleep=time.sleep, alive=lambda: True):
    """Run forever: (re)open the serial port with backoff, and recover from unplug and write errors."""
    delay, last_error = 1.0, None
    while not stop():
        port = None
        try:
            port = open_port()
            sleep(SETTLE_S)
            bridge.attach(port)
            log.info("serial port open")
            delay, last_error = 1.0, None
            while not stop():
                bridge.step()
                if not alive():
                    raise OSError("serial device disappeared")
        except OSError as e:                             # serial.SerialException is an OSError
            if type(e).__name__ != last_error:
                last_error = type(e).__name__
                log.warning("serial: %s: %s", last_error, e)
            sleep(delay)
            delay = min(delay * 2, 30.0)
        finally:
            if port is not None:
                try:
                    port.close()
                except OSError:
                    pass


def find_port():
    import serial.tools.list_ports
    for p in serial.tools.list_ports.comports():
        if "Arduino" in (p.description or "") or "CH340" in (p.description or "") or p.vid == 0x2341:
            return p.device
    return None


def password_reader(path, username):
    if path:
        def read():
            with open(path, encoding="utf-8") as f:
                return f.read().rstrip("\r\n")
        return read
    import getpass
    typed = getpass.getpass(f"Password for {username}: ")
    return lambda: typed


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", help="serial port; found automatically if omitted")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--fake", action="store_true", help="use the demo backend")
    ap.add_argument("--gateway", help="gateway base URL: https://..., or http://127.0.0.1:8000 on the brain")
    ap.add_argument("--user", default="panel")
    ap.add_argument("--password-file", help="file holding the panel password (otherwise a hidden prompt)")
    ap.add_argument("--probe", action="store_true", help="log in, print /devices /scenes /system/health, and exit")
    ap.add_argument("--no-ws", action="store_true", help="do not use the gateway WebSocket, only poll")
    ap.add_argument("--admin-dir", default=os.environ.get("CREDENTIALS_DIRECTORY"),
                    help="directory holding panel-admin.pin and panel-admin.password (default: systemd credentials)")
    ap.add_argument("--state-dir", default=os.environ.get("STATE_DIRECTORY"), help="where the PIN lockout is kept")
    ap.add_argument("--verbose", action="store_true", help="also log each latency sample")
    ap.add_argument("--set-pin", action="store_true", help="set the Admin tab PIN (root, hidden prompt), then exit")
    ap.add_argument("--setup-admin", action="store_true",
                    help="create the gateway account panel-admin (root, hidden prompts), then exit")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")
    if a.verbose:
        log.setLevel(logging.DEBUG)

    if a.set_pin or a.setup_admin:
        if os.name != "nt" and os.geteuid() != 0:
            sys.exit("run with sudo")
        if not sys.stdin.isatty():
            sys.exit("needs a terminal (ssh -t)")
        if not os.path.isdir(panel_admin.ETC_DIR):
            sys.exit(f"{panel_admin.ETC_DIR} is missing (tools/setup-pi-brain.sh creates it)")
        try:
            if a.set_pin:
                sys.exit(panel_admin.set_pin())
            gateway = a.gateway or "http://127.0.0.1:8000"
            sys.exit(panel_admin.setup_admin(lambda u, pw: GatewayBackend(gateway, u, pw), down=(GatewayDown,)))
        except (KeyboardInterrupt, EOFError):
            sys.exit("\ncancelled, nothing written")

    if a.fake:
        be = FakeBackend()
    else:
        if not a.gateway:
            sys.exit("Pass --gateway https://... (or --fake).")
        try:
            be = GatewayBackend(a.gateway, a.user, password_reader(a.password_file, a.user))
        except ValueError as e:
            sys.exit(str(e))
        if a.probe:
            try:
                be.probe()
            except GatewayDown as e:
                sys.exit(f"probe failed: {e}")
            return

    try:
        import serial
    except ImportError:
        sys.exit("pyserial is missing (Debian: sudo apt-get install python3-serial)")

    chosen = {"port": a.port}

    def open_port():
        name = a.port or find_port()
        if not name:
            raise OSError("no Uno found; pass --port")
        chosen["port"] = name
        kwargs = {} if os.name == "nt" else {"exclusive": True}          # a second reader would corrupt both
        return serial.Serial(name, a.baud, timeout=SERIAL_TIMEOUT_S, write_timeout=2.0, **kwargs)

    def alive():
        return os.name == "nt" or os.path.exists(chosen["port"])

    events = None
    if not a.fake and not a.no_ws:
        events = panel_ws.EventStream(be.base, be.ws_ticket, down=(GatewayDown,))
    bridge = Bridge(be, events=events, admin=None if a.fake else make_admin(a.gateway, a.admin_dir, a.state_dir))
    try:
        serve(open_port, bridge, alive=alive)
    except KeyboardInterrupt:
        pass
    finally:
        if events is not None:
            events.close()


def make_admin(gateway, directory, state_dir, clock=time.monotonic, **kwargs):
    """The Admin tab. Without both files it only says `Not set up`."""
    read_hash = panel_admin.read_file(directory, panel_admin.PIN_FILE)
    read_password = panel_admin.read_file(directory, panel_admin.PASSWORD_FILE)
    backend = None
    if directory and os.path.isfile(os.path.join(directory, panel_admin.PASSWORD_FILE)):
        backend = GatewayBackend(gateway, panel_admin.ADMIN_USER, read_password, clock=clock, **kwargs)
    state = os.path.join(state_dir, "lockout.json") if state_dir else None
    return panel_admin.AdminUI(backend, read_hash, panel_admin.Lockout(state, clock), clock=clock,
                               down=(GatewayDown,), refused=(LoginBlocked,))


if __name__ == "__main__":
    main()
