"""Latency of a gateway event to the panel redraw, in fake mode: real WebSocket and bridge, the Uno is a model.

    .venv\\Scripts\\python.exe tools\\panel\\tests\\measure_latency.py

The tile redraw time (40 ms) is an estimate, so the result is [est]. Not a test; on hardware see the runbook.
"""
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import panel_bridge as pb                                    # noqa: E402
import panel_ws                                              # noqa: E402
from fake_uno_v2 import FakeUnoV2                            # noqa: E402
from gateway_v2 import AdminGateway, WsServer                # noqa: E402
from test_panel_bridge import PASSWORD                       # noqa: E402

SAMPLES = 100


def spin(bridge, condition, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        bridge.step()
        if condition():
            return True
        time.sleep(pb.SERIAL_TIMEOUT_S)                      # the real loop waits this long for serial input
    return False


def main():
    gw, ws = AdminGateway(), WsServer()
    be = pb.GatewayBackend(gw.url, "panel", lambda: PASSWORD, timeout=3.0)
    events = panel_ws.EventStream(be.base, be.ws_ticket, down=(pb.GatewayDown,),
                                  connect=lambda base, ticket: panel_ws.WsClient(ws.url, ticket))
    bridge = pb.Bridge(be, gen=0, events=events)
    uno = FakeUnoV2(time.monotonic)
    bridge.attach(uno)
    uno.boot()
    assert spin(bridge, lambda: events.live and bridge.proto == 2 and uno.tiles()[0], 10)
    spin(bridge, lambda: False, 2)
    total = []
    for i in range(SAMPLES):
        spin(bridge, lambda: False, random.uniform(0.1, 0.3))
        want, seen = "1" if i % 2 == 0 else "0", len(bridge.latency)
        started = time.monotonic()
        ws.state("ep_00000001", power=want == "1")
        assert spin(bridge, lambda: uno.rows["D"][0][1] == want, 3), "no redraw"
        total.append((uno.busy_until - started) * 1000)      # when the model finishes drawing
        assert spin(bridge, lambda: len(bridge.latency) > seen, 3), "no PONG"
    for name, samples in (("gateway sends event -> tile drawn", total),
                          ("bridge probe (event received -> PONG back)", list(bridge.latency))):
        p50, p95, worst = pb.percentiles(samples)
        print(f"{name}: n={len(samples)} p50 {p50:.0f} ms, p95 {p95:.0f} ms, max {worst:.0f} ms [est]")
    events.close()
    ws.close()
    gw.close()


if __name__ == "__main__":
    main()
