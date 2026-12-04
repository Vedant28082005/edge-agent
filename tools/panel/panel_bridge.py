#!/usr/bin/env python3
"""Edge Home panel bridge: USB serial <-> Uno touch panel (tft_panel.ino v1) <-> gateway REST API (3.0.1).

    python panel_bridge.py --port COM8 --fake                          demo data, no gateway
    python panel_bridge.py --gateway https://... --probe               log in, print what the panel would read, exit
    python panel_bridge.py --port /dev/edge-panel --gateway http://127.0.0.1:8000 --password-file FILE

Needs pyserial (Debian: apt install python3-serial). --probe needs no serial library.

Serial protocol, 115200, one ASCII line per message (defined at the top of firmware/tft_panel/tft_panel.ino):
    to the Uno    PING | DN n gen | D i type state risk name | V i [value] | SN n | S i name | Y llm vlm stt pending
                  | T HH:MM | TOAST text
    from the Uno  HELLO | SYNC | A T|S index gen | HB | PONG | RAW... | TST...

The panel never confirms a `risk: confirm` action. The password is read from a file or a hidden prompt and is
never logged or sent to the Uno. One thread handles serial reads, taps and refreshes, so they cannot overlap.

The Uno shows the link red after 15 s without a line. Every gateway request has a hard total deadline (HTTP_TIMEOUT_S)
and a PING goes out before a request if the line has been quiet, so a chain of slow requests never adds up to silence.
"""
import argparse
import dataclasses
import http.client
import json
import logging
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("panel")

MAXDEV, MAXSCN, NAMELEN = 12, 6, 11
PING_S, DEVICES_S, SLOW_S = 5.0, 20.0, 60.0      # keep-alive, device refresh, scenes + health refresh
SYNC_MIN_S = 2.0                                 # a chattering Uno cannot make us hammer the gateway
RESEND_S = 1.0                                   # after SYNC: once more, the Uno may have been busy drawing
SETTLE_S = 2.5                                   # opening the port resets the Uno
UNO_LINK_TIMEOUT_S = 15.0                        # the sketch's limit without any line from us
HTTP_TIMEOUT_S = 6.0                             # whole request; the gateway itself gives up on the hub after 5 s
QUIET_S = 1.0                                    # quiet for this long: PING before starting a request
MAX_LINE, MAX_BODY = 128, 1_000_000
LOGIN_BAD_PW_S, LOGIN_MAX_WAIT_S, LOCKOUT_DEFAULT_S = 300.0, 3600.0, 900.0
LOOPBACK = ("127.0.0.1", "localhost", "::1")


@dataclasses.dataclass
class Device:
    id: str
    name: str
    type: str                # L O F C S K X
    state: str               # '1' on/online, '0' off, 'u' offline or unknown
    risky: bool = False
    value: str = ""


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
            Device("l3", "Test light", "L", "u"),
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
                return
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
        self.access = self.refresh_tok = None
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

    def _call(self, method, path, body=None):
        st, j, _ = self._http(method, path, body, self._token())
        if st == 401:                                    # nothing was executed, so one retry is safe
            self.access = None
            st, j, _ = self._http(method, path, body, self._token())
        return st, j

    def _get_list(self, path):
        st, j = self._call("GET", path)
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
                      risky=(it.get("risk") == "confirm"), value=value)

    def devices(self):
        return [self._device(it) for it in self._get_list("/devices") if it.get("endpoint_id")]

    def scenes(self):
        return [(str(it["scene_id"]), str(it.get("name") or it["scene_id"]))
                for it in self._get_list("/scenes") if it.get("scene_id")]

    # ---- actions: a POST is never repeated after a network error (it may have happened) ----
    def _action(self, path, body=None):
        st, j = self._call("POST", path, body)
        j = j if isinstance(j, dict) else {}
        if st == 409 and (j.get("error") == "confirmation_required" or j.get("status") == "needs_confirmation"):
            raise NeedsApp()
        if st != 200 or j.get("ok") is False:
            raise ActionFailed(f"HTTP {st} {clean(j.get('error', ''), 40) if j.get('error') else ''}".strip())

    def toggle(self, shown):
        """Set the opposite of what the panel SHOWS (not of what changed meanwhile). No read before the write."""
        if shown.state not in ("0", "1"):
            raise ActionFailed("offline or unknown")
        if shown.type == "K" or (shown.type == "X" and shown.value):      # no power to flip
            if shown.risky:
                raise NeedsApp()
            raise ActionFailed("not toggleable from the panel")
        if shown.type not in ("L", "O", "F", "X"):
            raise ActionFailed("not toggleable from the panel")
        path = "/devices/" + urllib.parse.quote(shown.id, safe="") + "/set"
        self._action(path, {"capability": "power", "value": shown.state != "1"})

    def run_scene(self, scene_id):
        self._action("/scenes/" + urllib.parse.quote(scene_id, safe="") + "/run")

    def status(self):
        # "up" only means the service ANSWERED: a model that failed to load still counts as up.
        st, j = self._call("GET", "/system/health")
        if st != 200 or not isinstance(j, dict):
            return (2, 2, 2, 0)
        up = {n.get("name"): n.get("up") is True for n in j.get("nodes", []) if isinstance(n, dict)}

        def f(k):
            return (1 if up[k] else 0) if k in up else 2

        # speech runs on vision-node, so it has no row of its own; the pending count is admin-only (always 0)
        return (f("agent"), f("vision-node"), f("vision-node"), 0)

    def probe(self):
        for path in ("/devices", "/scenes", "/system/health"):
            st, j = self._call("GET", path)
            print(f"--- GET {path} -> {st}")
            print(json.dumps(j, indent=1)[:2500])


class Bridge:
    """Protocol logic for one serial port at a time. `step()` must be called repeatedly."""

    def __init__(self, backend, clock=time.monotonic, gen=None):
        self.be, self.clock = backend, clock
        self.ser = None
        self.buf = b""
        self.gen = random.randrange(256) if gen is None else gen      # an old screen should not match a new process
        self._sig = None
        self.up = False
        self.devs, self.scn = [], []                                  # exactly what the panel was last sent
        self._devices, self._scenes, self._status = [], [], (2, 2, 2, 0)
        self.next_ping = self.next_devices = self.next_slow = 0.0
        self.resend_at = None
        self.fetched_at = float("-inf")
        self.sent_at = float("-inf")
        if hasattr(backend, "heartbeat"):
            backend.heartbeat = self.heartbeat

    # ---- serial ----
    def attach(self, port):
        self.ser, self.buf = port, b""
        self.next_ping = self.next_devices = self.next_slow = self.clock()
        self.resend_at = None

    def send(self, line):
        self.ser.write((line + "\n").encode("ascii", "replace"))
        self.sent_at = self.clock()

    def ping(self):
        self.next_ping = self.clock() + PING_S
        self.send("PING")

    def heartbeat(self):
        if self.ser is not None and self.clock() - self.sent_at >= QUIET_S:
            self.ping()

    def step(self):
        """One loop turn: read what arrived, then the timers. Serial errors (OSError) go to the caller."""
        data = self.ser.read(64)
        if data:
            self.buf += data
            while b"\n" in self.buf:
                raw, self.buf = self.buf.split(b"\n", 1)
                self._line(raw)
            if len(self.buf) > MAX_LINE:
                self.buf = b""
        now = self.clock()
        if now >= self.next_ping:
            self.ping()
        if now >= self.next_devices:
            self.refresh()
        elif self.resend_at is not None and now >= self.resend_at:
            self.resend_at = None
            self.send_frame()                            # no gateway request

    def _line(self, raw):
        line = raw[:MAX_LINE].decode("ascii", "replace").strip()
        if not line or line in ("HB", "PONG") or line.startswith(("RAW", "TST")):
            return
        log.info("<- %r", line[:40])
        try:
            self.handle(line)
        except OSError:
            raise
        except Exception as e:                           # a bad line must not stop the bridge
            log.warning("ignored line %r: %s", line[:40], type(e).__name__)

    # ---- state ----
    def refresh(self, slow=False):
        """Fetch (devices; scenes and health when due or asked) and send the whole list to the panel."""
        now = self.clock()
        slow = slow or now >= self.next_slow or not self.up
        self.next_devices = now + DEVICES_S
        self.fetched_at = now
        try:
            devices = self.be.devices()
            if slow:
                scenes, status = self.be.scenes(), self.be.status()
                self._scenes, self._status = scenes, status
                self.next_slow = now + SLOW_S
            self._devices = devices
            if not self.up:
                log.info("gateway link up")
            if len(devices) > MAXDEV or len(self._scenes) > MAXSCN:
                log.debug("panel shows %d devices and %d scenes at most", MAXDEV, MAXSCN)
            self.up = True
        except GatewayDown as e:
            if self.up or self._sig is None:
                log.warning("gateway link down: %s", e)
            self.up = False
        self.send_frame()

    def send_frame(self):
        devs = self._devices[:MAXDEV]
        if not self.up:                                  # never show a last value as current
            devs = [dataclasses.replace(d, state="u", value="") for d in devs]
        scn = self._scenes[:MAXSCN]
        sig = ([dataclasses.astuple(d) for d in devs], list(scn))
        if sig != self._sig:                             # new generation only when a list really changed
            self._sig = sig
            self.gen = (self.gen + 1) % 256
        self.devs, self.scn = devs, scn
        self.send(f"DN {len(devs)} {self.gen}")
        for i, d in enumerate(devs):
            self.send(f"D {i} {d.type} {d.state} {1 if d.risky else 0} {clean(d.name, NAMELEN)}")
            self.send(f"V {i} {clean(d.value, 6) if d.value else ''}".rstrip())
        self.send(f"SN {len(scn)}")
        for i, (_, name) in enumerate(scn):
            self.send(f"S {i} {clean(name, NAMELEN)}")
        llm, vlm, stt, pending = self._status if self.up else (2, 2, 2, 0)
        self.send(f"Y {llm} {vlm} {stt} {min(int(pending), 9)}")
        self.send("T " + time.strftime("%H:%M"))

    # ---- taps ----
    def handle(self, line):
        parts = line.split()
        if parts == ["SYNC"]:
            if self.clock() - self.fetched_at < SYNC_MIN_S:
                self.send_frame()
            else:
                self.refresh(slow=True)
            self.resend_at = self.clock() + RESEND_S
            return
        if len(parts) != 4 or parts[0] != "A" or parts[1] not in ("T", "S"):
            return                                       # HELLO and unknown lines
        kind, idx, gen = parts[1], int(parts[2]), int(parts[3])
        if gen != self.gen:                              # the panel was showing an old list: refresh, do nothing
            self.send("TOAST Refreshed")
            self.refresh()
            return
        items = self.devs if kind == "T" else self.scn
        if not 0 <= idx < len(items):
            return
        try:
            if kind == "T":
                self.be.toggle(items[idx])
            else:
                self.be.run_scene(items[idx][0])
            self.send("TOAST Done")
        except NeedsApp:
            self.send("TOAST Use the app")
        except (ActionFailed, GatewayDown) as e:
            log.warning("action failed: %s", e)
            self.send("TOAST Failed")
        self.refresh()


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
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(message)s")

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
        return serial.Serial(name, a.baud, timeout=0.2, write_timeout=2.0, **kwargs)

    def alive():
        return os.name == "nt" or os.path.exists(chosen["port"])

    try:
        serve(open_port, Bridge(be), alive=alive)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
