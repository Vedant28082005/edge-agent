"""v2: WebSocket and fallback, coalescing, v1/v2 handshake, window requests, latency probe, swipe/tap separation.

The Uno and the touch logic are Python models of the sketch (fake_uno_v2.py); the WebSocket server is real.
"""
import time

import pytest

import panel_bridge as pb
import panel_ws
from fake_uno_v2 import WIN, FakeUnoV2, Gesture, table
from gateway_v2 import AdminGateway, WsServer
from test_panel_bridge import PASSWORD, Clock, FakePort, backend, toasts


@pytest.fixture(autouse=True)
def fixed_clock_text(monkeypatch):
    monkeypatch.setattr(pb.time, "strftime", lambda *_: "12:00")


@pytest.fixture
def gw():
    g = AdminGateway()
    yield g
    g.close()


@pytest.fixture
def clock():
    return Clock()


def many(gw, devices=14, scenes=8):
    gw.devices = [{"endpoint_id": f"ep_{i:08d}", "name": f"Dev {i:02d}", "type": "light", "online": True,
                   "risk": "normal", "state": {"power": False}} for i in range(devices)]
    gw.scenes = [{"scene_id": f"sc_{i}", "name": f"Scene {i}"} for i in range(scenes)]


def run(bridge, clock, seconds, step_s=0.02):
    for _ in range(int(round(seconds / step_s))):
        clock.t += step_s
        bridge.step()


def v2(gw, clock, **kwargs):
    """A bridge talking to the fake v2 Uno on a simulated clock."""
    bridge = pb.Bridge(backend(gw, clock), clock=clock, gen=0, sleep=clock.sleep, **kwargs)
    uno = FakeUnoV2(clock)
    bridge.attach(uno)
    bridge.step()                                          # the first frame is v1: the Uno has not said hello yet
    clock.t += pb.SYNC_MIN_S
    uno.boot()
    run(bridge, clock, 3)
    return bridge, uno


# ---- v1 / v2 handshake ----
def test_v1_sketch_gets_exactly_the_v1_protocol(gw, clock):
    many(gw)
    bridge = pb.Bridge(backend(gw, clock), clock=clock, gen=0, sleep=clock.sleep)
    port = FakePort()
    bridge.attach(port)
    bridge.step()
    port.incoming.append(b"HELLO panel1 v1\nSYNC\n")
    clock.t += pb.SYNC_MIN_S
    run(bridge, clock, 2)
    lines = port.take()
    assert bridge.proto == 1 and "DN 12 1" in lines and "SN 6" in lines and "Y 1 0 0 0" in lines
    assert any(x.startswith("D 11 ") for x in lines)
    assert not [x for x in lines if x.startswith(("AK", "AS", "AR", "PING "))]
    port.incoming.append(f"W D 3\nN\nK 1\nA T 7 {bridge.gen}\n".encode())     # v2 words from a v1 panel do nothing
    run(bridge, clock, 1)
    assert gw.sets == [True] and bridge.win == {"D": 0, "S": 0}


def test_v2_hello_switches_to_windows(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    assert bridge.proto == 2 and uno.n == {"D": 14, "S": 8} and uno.off == {"D": 0, "S": 0}
    assert uno.tiles() == [f"Dev {i:02d}" for i in range(6)] and uno.rows["S"][5] == "Scene 5" and uno.live is True
    assert uno.dropped == 0 and max(map(len, uno.received)) <= 47


def test_reopening_the_port_forgets_the_version(gw, clock):
    bridge, uno = v2(gw, clock)
    bridge.attach(FakePort())
    assert bridge.proto == 1 and bridge.win == {"D": 0, "S": 0}


def test_v2_holds_more_than_the_v1_screen(gw, clock):
    many(gw, devices=60, scenes=30)
    bridge, uno = v2(gw, clock)
    assert uno.n == {"D": pb.MAXDEV2, "S": pb.MAXSCN2}


# ---- windows ----
@pytest.mark.parametrize("offset,total,want", [(0, 4, 0), (3, 4, 0), (3, 7, 3), (6, 7, 3), (9, 14, 9), (12, 14, 9),
                                               (4, 14, 3), (99, 48, 42)])
def test_window_clamp(offset, total, want):
    assert pb.clamp_window(offset, total) == want


def test_scrolling_shows_the_next_rows_and_asks_the_gateway_nothing(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    gw.requests.clear()
    for _ in range(4):                                     # 0 3 6 9, then the end
        uno.scroll("D", 3)
        run(bridge, clock, 1.5)
        assert uno.tiles()[:3] == [f"Dev {uno.off['D'] + i:02d}" for i in range(3)]
    assert uno.off["D"] == bridge.win["D"] == 9
    assert uno.tiles() == [f"Dev {i:02d}" for i in range(9, 14)] + [""]
    uno.scroll("D", -6)
    run(bridge, clock, 1.5)
    assert uno.off["D"] == 3 and uno.tiles() == [f"Dev {i:02d}" for i in range(3, 9)]
    assert gw.requests == [] and uno.dropped == 0


def test_one_row_scroll_sends_the_new_row_first(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    run(bridge, clock, 2)
    uno.received.clear()
    uno.scroll("D", 3)
    run(bridge, clock, 0.6)
    sent = [x for x in uno.received if x.split()[0] in ("DN", "D", "V")]
    assert sent[0].startswith("DN 14 ") and sent[0].endswith(" 3")
    assert [x.split()[1] for x in sent if x.startswith("D ")] == ["3", "4", "5"]


def test_scrolling_scenes_and_running_one_by_its_place_in_the_list(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    uno.scroll("S", 3)
    run(bridge, clock, 1.5)
    assert uno.off["S"] == 3 and uno.rows["S"][0] == "Scene 3"
    uno.tap("S", 4)                                        # the 5th button of the window = scene 7
    run(bridge, clock, 1)
    assert ("POST", "/scenes/sc_7/run") in gw.requests


def test_tap_after_scrolling_sets_the_device_shown(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    uno.scroll("D", 6)
    run(bridge, clock, 1.5)
    uno.tap("T", 1)                                        # window 6.., second tile = device 7
    run(bridge, clock, 2)
    assert ("POST", "/devices/ep_00000007/set") in gw.requests and uno.toasts[-1] == "Done"
    assert uno.rows["D"][1][1] == "1"


def test_a_shorter_list_pulls_the_window_back(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    uno.scroll("D", 9)
    run(bridge, clock, 1.5)
    del gw.devices[7:]
    clock.t += pb.DEVICES_S
    run(bridge, clock, 3)
    assert uno.off["D"] == bridge.win["D"] == 3 and uno.n["D"] == 7
    assert uno.tiles() == [f"Dev {i:02d}" for i in range(3, 7)] + ["", ""]


def test_a_window_request_past_the_end_is_answered_with_the_real_window(gw, clock):
    many(gw)
    bridge, uno = v2(gw, clock)
    uno.off["D"], uno.wait["D"], uno.rows["D"] = 30, True, {}
    uno.say("W D 30")
    run(bridge, clock, 3)
    assert uno.off["D"] == 9 and uno.tiles()[0] == "Dev 09"


@pytest.mark.parametrize("kind", ["D", "S"])
def test_a_request_that_does_not_move_the_window_is_still_answered(gw, clock, kind):
    """The sketch ignores rows until DN/SN: silence here would leave its rows blank."""
    many(gw)
    bridge, uno = v2(gw, clock)
    top = {"D": 9, "S": 3}[kind]
    uno.scroll(kind, top)
    run(bridge, clock, 2)
    uno.rows[kind], uno.wait[kind] = {}, True               # it thinks it is waiting for a window further down
    uno.say(f"W {kind} {top + 3}")
    run(bridge, clock, 3)
    assert not uno.wait[kind] and uno.off[kind] == top and len(uno.rows[kind]) == 5


# ---- WebSocket ----
@pytest.fixture
def ws():
    server = WsServer()
    yield server
    server.close()


def wait_for(condition, bridge, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        bridge.step()
        if condition():
            return True
        time.sleep(0.005)
    return False


def live_rig(gw, ws):
    """Real clock: the WebSocket reader is a thread."""
    be = pb.GatewayBackend(gw.url, "panel", lambda: PASSWORD, timeout=3.0)
    events = panel_ws.EventStream(be.base, be.ws_ticket, down=(pb.GatewayDown,),
                                  connect=lambda base, ticket: panel_ws.WsClient(ws.url, ticket))
    bridge = pb.Bridge(be, gen=0, events=events)
    uno = FakeUnoV2(time.monotonic)
    bridge.attach(uno)
    uno.boot()
    assert wait_for(lambda: events.live and bridge.proto == 2 and uno.tiles()[0], bridge)
    wait_for(lambda: False, bridge, 1.3)                   # let the repeats go out
    return bridge, uno, events


def test_state_event_reaches_the_panel_fast_without_a_read(gw, ws):
    bridge, uno, events = live_rig(gw, ws)
    assert uno.rows["D"][0][1] == "0"
    gw.requests.clear()
    started = time.monotonic()
    ws.state("ep_00000001", power=True)
    assert wait_for(lambda: uno.rows["D"][0][1] == "1", bridge, 2)
    assert time.monotonic() - started < 0.5 and gw.requests == []
    events.close()


def test_ticket_is_in_the_header_never_in_the_url(gw, ws):
    bridge, _, events = live_rig(gw, ws)
    path, offered = ws.connections[0]
    assert path == "/ws" and offered == "edge-ticket." + gw.tickets[0] and gw.tickets[0] not in path
    events.close()


def test_a_burst_is_one_push(gw, ws):
    bridge, uno, events = live_rig(gw, ws)
    uno.received.clear()
    for on in (True, False, True):
        ws.state("ep_00000001", power=on)
    assert wait_for(lambda: uno.rows["D"][0][1] == "1", bridge, 2)
    wait_for(lambda: False, bridge, 0.3)
    assert [x for x in uno.received if x.startswith("D 0 ")] == ["D 0 L 1 0 Bedroom lig"]
    events.close()


def test_latency_is_measured_to_the_redraw(gw, ws):
    bridge, uno, events = live_rig(gw, ws)
    for i in range(6):
        ws.state("ep_00000001", power=i % 2 == 0)
        assert wait_for(lambda: len(bridge.latency) == i + 1, bridge, 2)
    assert all(pb.COALESCE_S * 1000 <= ms < 500 for ms in bridge.latency)
    events.close()


def test_unknown_device_in_an_event_reads_the_list(gw, ws):
    bridge, uno, events = live_rig(gw, ws)
    gw.devices.append({"endpoint_id": "ep_00000009", "name": "New one", "type": "fan", "online": True,
                       "state": {"power": True}})
    ws.state("ep_00000009", power=True)
    assert wait_for(lambda: "New one" in uno.tiles(), bridge, 2)
    events.close()


@pytest.mark.parametrize("kind,message", [
    ("registry", {"type": "registry_changed", "version": 2, "endpoint_ids": ["ep_00000001"]}),
    ("scenes", {"type": "scenes_changed", "scene_id": "sc_1", "change": "updated"})])
def test_list_changes_are_read_again(gw, ws, kind, message):
    bridge, uno, events = live_rig(gw, ws)
    if kind == "registry":
        gw.devices[0]["online"] = False
    else:
        gw.scenes[0]["name"] = "Dusk"
    ws.out.put(message)
    want = (lambda: uno.rows["D"][0][1] == "u") if kind == "registry" else (lambda: uno.rows["S"][0] == "Dusk")
    assert wait_for(want, bridge, 2)
    events.close()


def test_socket_down_polls_every_2_s_and_says_so(gw, ws):
    bridge, uno, events = live_rig(gw, ws)
    ws.close()
    gw.ticket_answer = (503, {"error": "x"})
    assert wait_for(lambda: not events.live, bridge, 5)
    gw.devices[0]["state"]["power"] = True
    started = time.monotonic()
    assert wait_for(lambda: uno.rows["D"][0][1] == "1", bridge, 4)
    assert time.monotonic() - started <= pb.FALLBACK_S + 1
    assert wait_for(lambda: uno.live is False, bridge, pb.LIVE_GRACE_S + 3)
    events.close()


def test_ping_is_answered(gw, ws):
    bridge, _, events = live_rig(gw, ws)
    ws.out.put(("ping", None))
    assert wait_for(lambda: ws.pongs == 1, bridge, 3)
    events.close()


def test_close_4401_reconnects_with_a_new_ticket(gw, ws):
    bridge, _, events = live_rig(gw, ws)
    ws.out.put(("close", 4401))
    assert wait_for(lambda: len(ws.connections) == 2 and events.live, bridge, 5)
    assert len(set(gw.tickets)) == 2
    events.close()


class DeadStream(panel_ws.EventStream):
    """Back-off only: no threads."""

    def __init__(self, clock):
        super().__init__("http://127.0.0.1:1", lambda: "t", clock=clock)


@pytest.mark.parametrize("code,waits", [(4429, [5, 10, 20, 40, 60, 60]), (None, [1, 2, 4, 8, 16, 32, 60])])
def test_backoff(clock, code, waits):
    stream = DeadStream(clock)
    for want in waits:
        stream._wait(code)
        assert stream.next_try - clock.t == pytest.approx(want)


def test_backoff_resets_after_a_stable_connection_and_token_expiry_returns_at_once(clock):
    stream = DeadStream(clock)
    for _ in range(4):
        stream._wait(None)
    stream.opened_at = clock.t
    clock.t += panel_ws.STABLE_S
    stream._wait(4401)
    assert stream.next_try - clock.t == pytest.approx(panel_ws.EXPIRY_RECONNECT_S)
    stream._wait(4429)
    assert stream.next_try - clock.t == pytest.approx(panel_ws.LIMITED_MIN_S)


def test_ticket_rate_limit_is_honoured(gw, clock):
    gw.ticket_answer = (429, {"error": "rate_limited"}, {"Retry-After": "30"})
    be = backend(gw, clock)
    stream = panel_ws.EventStream(be.base, be.ws_ticket, clock=clock, down=(pb.GatewayDown,))
    assert stream.poll() == [] and stream.next_try - clock.t == pytest.approx(30)


def test_percentiles():
    assert pb.percentiles(range(1, 101)) == (50, 95, 100) and pb.percentiles([7]) == (7, 7, 7)


# ---- swipe or tap ----
def tile(x, y):
    return (x // 105) + 3 * ((y - 28) // 88) if 28 <= y < 204 else None


def stroke(gesture, points, start=0, ms=10):
    for i, (x, y) in enumerate(points):
        gesture.read(start + i * ms, x, y)
    end = start + len(points) * ms
    for k in range(20):
        gesture.read(end + k * 10, None, None)
    return gesture.events


def test_a_short_light_press_is_a_tap():
    assert stroke(Gesture(tile), [(50, 60)] * 3) == [("tap", 0)]


def test_one_stray_reading_is_nothing():
    assert stroke(Gesture(tile), [(50, 60)]) == []


def test_jitter_under_the_threshold_is_still_a_tap():
    assert stroke(Gesture(tile), [(50, 60), (51, 63), (49, 68), (52, 70), (50, 66)]) == [("tap", 0)]


def test_one_spike_is_not_a_swipe():
    assert stroke(Gesture(tile), [(50, 60), (50, 60), (50, 120), (50, 61), (50, 61)]) == [("tap", 0)]


@pytest.mark.parametrize("ys,step", [([150, 150, 130, 120, 110], 3), ([60, 60, 80, 90, 100], -3),
                                     ([190, 190, 150, 100, 60], 6)])
def test_a_drag_scrolls_and_never_taps(ys, step):
    assert stroke(Gesture(tile), [(50, y) for y in ys]) == [("scroll", step)]


def test_a_drag_back_to_the_start_still_does_not_tap():
    assert [e[0] for e in stroke(Gesture(tile), [(50, y) for y in (60, 60, 90, 95, 62, 60)])] == ["scroll"]


def test_hold_tile_needs_a_second_and_a_drag_cancels_it():
    still = Gesture(tile, is_hold=lambda i: True)
    assert stroke(still, [(50, 60)] * 120) == [("hold", 0)]
    assert stroke(Gesture(tile, is_hold=lambda i: True), [(50, 60)] * 50) == []
    moving = Gesture(tile, is_hold=lambda i: True)
    assert [e[0] for e in stroke(moving, [(50, 60)] * 3 + [(50, 90)] * 120)] == ["scroll"]


def test_the_sketch_has_hysteresis_in_every_touch_level():
    start, keep = table("P_START"), table("P_KEEP")
    assert len(start) == len(keep) == 3 and all(k < s for s, k in zip(start, keep)) and start == sorted(start, reverse=True)


def test_every_window_line_fits(gw, clock):
    many(gw, devices=48, scenes=24)
    for d in gw.devices:
        d["name"] = "N" * 99
    bridge, uno = v2(gw, clock)
    assert max(map(len, uno.received)) <= 47 and WIN == pb.WINDOW
    assert not toasts(uno.received) or max(len(x) - 6 for x in toasts(uno.received)) <= 16
