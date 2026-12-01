"""A sensor on an offline endpoint is "unknown": its last value (often "no motion") is never reported as the present."""
from __future__ import annotations


from sched_fixtures import DEVICES, registry

from agent.executor import CallOutcome, clean_result, mask_unknown_sensors
from agent.render import fmt_value

MOTION = "ep_b000000a"          # "Motion sensor" in the Hall
FAN = "ep_b0000002"


def reg(offline=()):
    devices = [{**d, "online": d["endpoint_id"] not in offline} for d in DEVICES]
    return registry(devices)


def read(value, stale=False, ep=MOTION, cap="motion"):
    return {"endpoint_id": ep, "capability": cap, "value": value, "ts": 1760000000, "stale": stale}


def test_offline_motion_sensor_reads_unknown_never_no():
    out = mask_unknown_sensors("read_sensor", read(False, stale=True), reg(offline={MOTION}))
    assert out["value"] == "unknown" and out["stale"] is True
    assert clean_result("read_sensor", out)["value"] == "unknown"
    assert fmt_value(out["value"]) == "unknown"


def test_stale_motion_is_unknown_even_if_the_registry_still_says_online():
    assert mask_unknown_sensors("read_sensor", read(False, stale=True), reg())["value"] == "unknown"


def test_a_current_motion_reading_is_untouched():
    r = read(False)
    assert mask_unknown_sensors("read_sensor", r, reg()) == r


def test_a_merely_old_temperature_keeps_its_value_and_stale_flag():
    r = read(21.5, stale=True, ep="ep_b0000003", cap="temperature")
    assert mask_unknown_sensors("read_sensor", r, reg()) == r


def test_errors_are_left_alone():
    r = {"ok": False, "error": "unknown_endpoint", "endpoint_id": MOTION}
    assert mask_unknown_sensors("read_sensor", r, reg(offline={MOTION})) == r


def test_get_state_hides_sensor_values_of_offline_endpoints_only():
    r = {"states": [{"endpoint_id": MOTION, "online": False, "values": {"motion": False}, "ts": 1},
                    {"endpoint_id": FAN, "online": False, "values": {"power": True}, "ts": 1},
                    {"endpoint_id": "ep_b0000003", "online": True, "values": {"temperature": 21.5}, "ts": 1}]}
    out = mask_unknown_sensors("get_state", r, reg(offline={MOTION, FAN}))["states"]
    assert out[0]["values"] == {"motion": "unknown"}
    assert out[1]["values"] == {"power": True}                      # actuator state: unchanged behaviour
    assert out[2]["values"] == {"temperature": 21.5}
    assert r["states"][0]["values"] == {"motion": False}            # the input is not mutated


def test_fast_path_sentence_says_unknown():
    from agent.sched.scheduler import Scheduler
    s = Scheduler.__new__(Scheduler)
    s.registry = reg(offline={MOTION})
    text = Scheduler._sensor_text(s, CallOutcome("c1", "read_sensor", {}, mask_unknown_sensors(
        "read_sensor", read(False, stale=True), s.registry), True, "done", None))
    assert "unknown" in text and " no." not in text and "is no" not in text and "Hall" in text
