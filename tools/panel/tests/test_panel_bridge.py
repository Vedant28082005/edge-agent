"""panel_bridge against a mock gateway (real HTTP on 127.0.0.1) and a fake serial port. No hardware, no pyserial.

    .venv\\Scripts\\python.exe -m pytest tools\\panel\\tests -q
"""
import json
import logging
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import panel_bridge as pb  # noqa: E402

PASSWORD = secrets.token_urlsafe(16)


class MockGateway:
    def __init__(self):
        self.requests = []                       # (method, path)
        self.devices = [
            {"endpoint_id": "ep_00000001", "name": "Bedroom light", "type": "light", "online": True,
             "risk": "normal", "state": {"power": False}},
            {"endpoint_id": "ep_00000002", "name": "Front door", "type": "lock", "online": True,
             "risk": "confirm", "state": {"lock": "locked"}},
            {"endpoint_id": "ep_00000003", "name": "Presence", "type": "sensor", "online": True,
             "risk": "normal", "state": {"motion": False}},
            {"endpoint_id": "ep_00000004", "name": "Heater", "type": "outlet", "online": True,
             "risk": "confirm", "state": {"power": False}},
        ]
        self.scenes = [{"scene_id": "sc_1", "name": "Night"}, {"scene_id": "sc_risky", "name": "Leave"}]
        self.access, self.refresh = set(), set()
        self.logins = self.refreshes = 0
        self.login_answer = None                 # (status, headers) to force
        self.issued = []
        self.before_answer = lambda: None
        self.trickle = False

        gw = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body, headers=None):
                raw = json.dumps(body).encode()
                gw.before_answer()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if not gw.trickle:
                    self.wfile.write(raw)
                    return
                try:
                    for i in range(len(raw)):                    # a byte now and then: no socket timeout ever fires
                        time.sleep(0.1)
                        self.wfile.write(raw[i:i + 1])
                        self.wfile.flush()
                except OSError:
                    pass

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                gw.requests.append((method, self.path))
                self._send(*gw.answer(method, self.path, body, self.headers.get("Authorization", "")))

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *a: None       # a client that gave up is expected in the deadline tests
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def _tokens(self):
        a, r = secrets.token_hex(8), secrets.token_hex(8)
        self.access.add(a)
        self.refresh.add(r)
        self.issued += [a, r]
        return 200, {"access_token": a, "refresh_token": r, "role": "member"}

    def answer(self, method, path, body, auth):
        if path == "/auth/login":
            self.logins += 1
            if self.login_answer:
                status, headers = self.login_answer
                return status, {"error": "x"}, headers
            return self._tokens() if body.get("password") == PASSWORD else (401, {"error": "unauthorized"})
        if path == "/auth/refresh":
            self.refreshes += 1
            if body.get("refresh_token") not in self.refresh:
                return 401, {"error": "unauthorized"}
            self.refresh.discard(body["refresh_token"])          # single use
            return self._tokens()
        if auth.removeprefix("Bearer ") not in self.access:
            return 401, {"error": "unauthorized"}
        if path == "/devices":
            return 200, self.devices
        if path == "/scenes":
            return 200, self.scenes
        if path == "/system/health":
            return 200, {"nodes": [{"name": "agent", "up": True}, {"name": "vision-node", "up": False}]}
        if path.endswith("/set"):
            ep = next(d for d in self.devices if d["endpoint_id"] == path.split("/")[2])
            if ep["risk"] == "confirm":
                return 409, {"error": "confirmation_required", "summary": "s", "action": {}, "action_hash": "0"}
            if not ep["online"]:
                return 409, {"error": "endpoint_offline"}
            ep["state"]["power"] = body["value"]
            return 200, {"ok": True, "status": "done"}
        if path == "/scenes/sc_risky/run":
            return 409, {"ok": False, "executed": False, "status": "needs_confirmation"}
        if path.endswith("/run"):
            return 200, {"ok": True, "executed": True}
        return 404, {"error": "not_found"}


class FakePort:
    def __init__(self):
        self.incoming, self.lines, self.closed = [], [], False
        self.fail_write = False

    def read(self, n):
        if not self.incoming:
            return b""
        item = self.incoming.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def write(self, data):
        if self.fail_write:
            raise OSError("write failed")
        self.lines.append(data.decode().rstrip("\n"))

    def close(self):
        self.closed = True

    def take(self):
        out, self.lines = self.lines, []
        return out


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def gw():
    g = MockGateway()
    yield g
    g.close()


@pytest.fixture
def clock():
    return Clock()


def backend(gw, clock, password=PASSWORD):
    return pb.GatewayBackend(gw.url, "panel", lambda: password, clock=clock, timeout=3.0)


@pytest.fixture
def rig(gw, clock):
    bridge = pb.Bridge(backend(gw, clock), clock=clock, gen=7)
    port = FakePort()
    bridge.attach(port)
    bridge.step()
    return bridge, port


def tap(bridge, port, kind, idx, gen=None):
    port.take()
    port.incoming.append(f"A {kind} {idx} {bridge.gen if gen is None else gen}\n".encode())
    bridge.step()
    return port.take()


def toasts(lines):
    return [x for x in lines if x.startswith("TOAST")]


def test_first_frame_uses_the_protocol(rig):
    _, port = rig
    lines = port.take()
    assert lines[:5] == ["PING", "DN 4 8", "D 0 L 0 0 Bedroom lig", "V 0", "D 1 K 1 1 Front door"]
    assert "V 1 Locked" in lines and "D 2 S 1 0 Presence" in lines and "V 2 Clear" in lines
    assert "SN 2" in lines and "S 0 Night" in lines
    assert "Y 1 0 0 0" in lines and lines[-1].startswith("T ")


def test_toggle_sets_the_opposite_with_one_write_and_one_read(rig, gw):
    bridge, port = rig
    gen = bridge.gen
    gw.requests.clear()
    out = tap(bridge, port, "T", 0)
    assert gw.requests == [("POST", "/devices/ep_00000001/set"), ("GET", "/devices")]
    assert gw.devices[0]["state"]["power"] is True
    assert toasts(out) == ["TOAST Done"]
    assert "D 0 L 1 0 Bedroom lig" in out and bridge.gen == gen + 1


def test_stale_generation_does_nothing(rig, gw):
    bridge, port = rig
    gw.requests.clear()
    out = tap(bridge, port, "T", 0, gen=(bridge.gen - 1) % 256)
    assert toasts(out) == ["TOAST Refreshed"]
    assert not [r for r in gw.requests if r[0] == "POST"]


def test_changed_scene_list_bumps_the_generation(rig, gw, clock):
    bridge, port = rig
    old = bridge.gen
    gw.scenes.insert(0, {"scene_id": "sc_new", "name": "Away"})
    clock.t += pb.SLOW_S
    bridge.step()
    assert bridge.gen != old
    out = tap(bridge, port, "S", 0, gen=old)
    assert toasts(out) == ["TOAST Refreshed"] and not [r for r in gw.requests if r[1].endswith("/run")]


@pytest.mark.parametrize("kind,idx", [("T", 1), ("T", 3), ("S", 1)])   # lock, 409 on a set, 409 on a scene
def test_confirm_actions_say_use_the_app_and_never_confirm(rig, gw, kind, idx):
    bridge, port = rig
    out = tap(bridge, port, kind, idx)
    assert toasts(out) == ["TOAST Use the app"]
    assert gw.devices[1]["state"] == {"lock": "locked"} and gw.devices[3]["state"]["power"] is False
    if idx == 3:
        assert ("POST", "/devices/ep_00000004/set") in gw.requests
    assert not [r for r in gw.requests if r[1].startswith("/confirmations")]


def test_scene_runs(rig, gw):
    bridge, port = rig
    assert toasts(tap(bridge, port, "S", 0)) == ["TOAST Done"]
    assert ("POST", "/scenes/sc_1/run") in gw.requests


@pytest.mark.parametrize("line", [b"A T -1 8\n", b"A T 99 8\n", b"A T x 8\n", b"A Z 0 8\n", b"HELLO\n", b"HB\n",
                                  b"\xff\xfe garbage\n", b"x" * 500])
def test_bad_input_is_ignored(rig, gw, line):
    bridge, port = rig
    gw.requests.clear()
    port.incoming.append(line)
    bridge.step()
    assert not [r for r in gw.requests if r[0] == "POST"]
    assert len(bridge.buf) <= pb.MAX_LINE


def test_sync_does_not_hammer_the_gateway(rig, gw, clock):
    bridge, port = rig
    gw.requests.clear()
    port.incoming.append(b"SYNC\nSYNC\nSYNC\n")
    bridge.step()
    assert gw.requests == []
    assert sum(x.startswith("DN ") for x in port.take()) >= 3


def test_periodic_load(rig, gw, clock):
    bridge, _ = rig
    gw.requests.clear()
    for _ in range(60):                              # one simulated minute
        clock.t += 1
        bridge.step()
    paths = [p for _, p in gw.requests]
    assert paths.count("/devices") == 3 and paths.count("/scenes") == 1 and paths.count("/system/health") == 1


def test_token_is_refreshed_once_and_rotates(rig, gw, clock):
    bridge, _ = rig
    for _ in range(3):
        clock.t += 15 * 60
        bridge.step()
    assert gw.logins == 1 and gw.refreshes == 3 and bridge.up


def test_revoked_refresh_token_logs_in_again(rig, gw, clock):
    bridge, _ = rig
    gw.access.clear()
    gw.refresh.clear()
    clock.t += pb.DEVICES_S
    bridge.step()
    assert gw.logins == 2 and bridge.up


def test_lockout_honours_retry_after(gw, clock):
    gw.login_answer = (429, {"Retry-After": "600"})
    be = backend(gw, clock)
    for _ in range(5):
        with pytest.raises(pb.LoginBlocked):
            be.devices()
        clock.t += 100
    assert gw.logins == 1
    clock.t += 101
    gw.login_answer = None
    assert be.devices() and gw.logins == 2


def test_rejected_password_backs_off(gw, clock):
    be = backend(gw, clock, password="wrong-" + PASSWORD)
    attempts_at = []
    for second in range(3600):                       # an hour of retries every second
        before = gw.logins
        with pytest.raises(pb.GatewayDown):
            be.devices()
        if gw.logins != before:
            attempts_at.append(second)
        clock.t += 1
    assert attempts_at == [0, 300, 900, 2100]        # never 5 within the gateway's 15 minute window


def test_gateway_restart_shows_unknown_then_recovers(rig, gw, clock):
    bridge, port = rig
    url = bridge.be.base
    bridge.be.base = "http://127.0.0.1:9"            # nothing listens: connection refused
    port.take()
    clock.t += pb.DEVICES_S
    bridge.step()
    out = port.take()
    assert "D 0 L u 0 Bedroom lig" in out and "V 2" in out and "Y 2 2 2 0" in out
    assert toasts(tap(bridge, port, "T", 0)) == ["TOAST Failed"]
    bridge.be.base = url
    clock.t += pb.DEVICES_S
    bridge.step()
    assert "D 0 L 0 0 Bedroom lig" in port.take() and bridge.up


def test_every_line_fits_the_sketch(rig, gw, clock):
    bridge, port = rig
    gw.devices[0]["name"] = "N" * 200
    gw.devices[2]["state"] = {"motion": None}
    gw.scenes[0]["name"] = "S" * 200
    port.take()
    clock.t += pb.SLOW_S
    bridge.step()
    out = port.take()
    assert max(map(len, out)) <= 47                              # LINEMAX 48 in the sketch
    assert "V 2 --" in out                                       # an empty value would be drawn as ON
    assert max(len(x) for x in ("Done", "Failed", "Use the app", "Refreshed")) <= 16


def test_sync_sends_the_frame_again_a_second_later(rig, gw, clock):
    bridge, port = rig
    clock.t += pb.SYNC_MIN_S
    port.incoming.append(b"HELLO panel1 v1\nSYNC\n")
    bridge.step()
    port.take()
    gw.requests.clear()
    clock.t += pb.RESEND_S
    bridge.step()
    assert any(x.startswith("DN ") for x in port.take()) and gw.requests == []


def test_unknown_power_is_not_shown_as_off(rig, gw, clock):
    bridge, port = rig
    gw.devices[0]["state"] = {}
    port.take()
    clock.t += pb.DEVICES_S
    bridge.step()
    assert "D 0 L u 0 Bedroom lig" in port.take()


@pytest.mark.parametrize("failure", ["read", "write", "gone"])
def test_serial_reconnects(gw, clock, failure):
    first, second = FakePort(), FakePort()
    if failure == "read":
        first.incoming.append(OSError("unplugged"))
    first.fail_write = failure == "write"
    ports = [first, OSError("no such device"), second]
    sleeps, steps = [], {"n": 0}

    def open_port():
        p = ports.pop(0)
        if isinstance(p, Exception):
            raise p
        return p

    def stop():
        steps["n"] += 1
        return bool(second.lines)

    pb.serve(open_port, pb.Bridge(backend(gw, clock), clock=clock), stop=stop, sleep=sleeps.append,
             alive=lambda: not (failure == "gone" and not first.closed))
    assert first.closed and second.closed
    assert any(x.startswith("DN ") for x in second.lines)
    assert [s for s in sleeps if s != pb.SETTLE_S] == [1.0, 2.0]


def test_logs_carry_no_secrets(gw, clock, caplog):
    caplog.set_level(logging.DEBUG)
    bridge = pb.Bridge(backend(gw, clock), clock=clock)
    port = FakePort()
    bridge.attach(port)
    bridge.step()
    tap(bridge, port, "T", 1)
    clock.t += 15 * 60
    bridge.step()
    wrong = pb.Bridge(backend(gw, clock, password="wrong-" + PASSWORD), clock=clock)
    wrong.attach(FakePort())
    wrong.step()
    text = caplog.text + "\n".join(port.lines)
    assert gw.issued and not [t for t in gw.issued if t in text]
    assert PASSWORD not in text


@pytest.mark.parametrize("url", ["http://192.168.1.10:8000", "ftp://127.0.0.1", "homebench"])
def test_password_is_never_sent_in_clear_to_another_machine(url):
    with pytest.raises(ValueError):
        pb.GatewayBackend(url, "panel", lambda: "x")


def test_password_file_keeps_inner_spaces(tmp_path):
    f = tmp_path / "pw"
    f.write_bytes(b" two words \r\n")
    assert pb.password_reader(str(f), "panel")() == " two words "


def test_fake_mode():
    bridge = pb.Bridge(pb.FakeBackend(), gen=0)
    port = FakePort()
    bridge.attach(port)
    bridge.step()
    out = tap(bridge, port, "T", 0)
    assert toasts(out) == ["TOAST Done"] and "D 0 L 0 0 Bedroom" in out


def test_probe(gw, clock, capsys):
    backend(gw, clock).probe()
    out = capsys.readouterr().out
    assert "GET /devices -> 200" in out and "GET /system/health -> 200" in out
    assert PASSWORD not in out and not [t for t in gw.issued if t in out]


def test_slow_gateway_never_leaves_the_panel_silent_for_15_s(gw, clock):
    """Every request takes the whole timeout (simulated on the fake clock), through login, taps, refresh and re-login."""
    sent = []

    class TimedPort(FakePort):
        def write(self, data):
            sent.append(clock.t)
            super().write(data)

    def slow():
        clock.t += pb.HTTP_TIMEOUT_S

    gw.before_answer = slow
    bridge = pb.Bridge(backend(gw, clock), clock=clock)
    port = TimedPort()
    bridge.attach(port)
    started = clock.t
    bridge.step()
    for kind, idx in (("T", 0), ("T", 1), ("S", 0)):
        tap(bridge, port, kind, idx)
    gw.access.clear()                                    # 401, refresh, retry
    gw.refresh.clear()                                   # ... refused: login again
    clock.t += pb.DEVICES_S
    sent.append(clock.t)
    bridge.step()
    gaps = [b - a for a, b in zip([started] + sent, sent)]
    assert len(gw.requests) > 12 and gw.logins == 2
    assert max(g for g in gaps if g != pb.DEVICES_S) <= pb.HTTP_TIMEOUT_S + pb.QUIET_S
    assert pb.HTTP_TIMEOUT_S + pb.QUIET_S < pb.UNO_LINK_TIMEOUT_S / 2


@pytest.mark.parametrize("how", ["stall", "trickle"])
def test_one_request_has_a_total_deadline(gw, how):
    release = threading.Event()
    if how == "stall":
        gw.before_answer = lambda: release.wait(10)
    else:
        gw.trickle = True
    be = pb.GatewayBackend(gw.url, "panel", lambda: PASSWORD, timeout=0.5)
    began = time.monotonic()
    with pytest.raises(pb.GatewayDown):
        be.devices()
    release.set()
    assert time.monotonic() - began < 1.5
