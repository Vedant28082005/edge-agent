import hashlib
import json
import random

import pytest
from jsonschema import Draft202012Validator

from conftest import CONTRACTS, NODE_ID, Rig
from presence.config import ConfigError, node_id_for, parse
from presence.node import node_config
from presence.vision import NO, NO_NEWS, UNREACHABLE, YES


def schema(name):
    return Draft202012Validator(json.loads((CONTRACTS / f"{name}.schema.json").read_text(encoding="utf-8")))


# ------------------------------------------------------------------------------------------------ what it announces
def test_announce_is_contract_valid_sensor_only(rig):
    (ann,) = [p for s, p in rig.log() if s == "announce"]
    assert not list(schema("announce").iter_errors(ann))
    assert ann["hw"] == "vision-node" and ann["fw"].startswith("presence-") and ann["node_id"] == NODE_ID
    assert ann["endpoints"] == [{"local_id": "presence", "type": "sensor",
                                 "capabilities": [{"id": "motion", "kind": "sensor", "type": "bool", "interval_s": 45}]}]
    assert not any(c["kind"] == "actuator" for e in ann["endpoints"] for c in e["capabilities"])


def test_node_id_matches_the_provision_script_rule():
    assert node_id_for("presence-livingroom") == "esp32-" + hashlib.sha256(b"presence-livingroom").hexdigest()[:12]
    assert node_config(node_id_for("x"), 45).node_id.startswith("esp32-")


# ------------------------------------------------------------------------------------------------ unknown
def test_before_any_reading_it_is_offline_and_says_nothing(rig):
    assert rig.status() == "offline" and rig.states() == []
    for _ in range(5):
        rig.advance(100_000)                                # past every heartbeat
    assert rig.states() == [] and rig.status() == "offline"


def test_state_is_published_before_online(rig):
    n = rig.mark()
    rig.node.apply(YES)
    assert [s for s, _ in rig.log(n)] == ["state", "status"]
    assert rig.log(n)[0][1]["endpoints"] == {"presence": {"motion": True}} and rig.log(n)[1][1] == "online"
    assert not list(schema("state").iter_errors(rig.log(n)[0][1]))


def test_empty_is_only_ever_said_after_the_node_answered_no(rig):
    rig.node.apply(NO)
    assert rig.states() == [False] and rig.status() == "online"


def test_unreachable_goes_offline_and_never_publishes_empty(rig):
    rig.node.apply(YES)
    n = rig.mark()
    rig.node.apply(UNREACHABLE)
    assert rig.log(n) == [("status", "offline")]
    rig.node.apply(UNREACHABLE)
    rig.advance(100_000)
    assert rig.log(n) == [("status", "offline")] and False not in rig.states()


def test_recovery_publishes_the_new_state_then_online(rig):
    rig.node.apply(NO)
    rig.node.apply(UNREACHABLE)
    n = rig.mark()
    rig.node.apply(YES)
    assert [(s, p if s == "status" else p["endpoints"]["presence"]["motion"]) for s, p in rig.log(n)] == [("state", True), ("status", "online")]


def test_every_poll_refreshes_the_timestamp(rig):
    rig.node.apply(NO)
    rig.advance(45)
    rig.node.apply(NO)
    ts = [p["ts"] for s, p in rig.log() if s == "state"]
    assert len(ts) == 2 and ts[1] - ts[0] == 45


def test_busy_or_unsure_keeps_the_last_answer_but_not_for_ever(rig):
    rig.node.apply(NO)
    rig.advance(60)
    rig.node.apply(NO_NEWS)
    assert rig.status() == "online"
    n = rig.mark()
    rig.advance(60)                                          # 120 s since the last real answer, limit 105
    assert rig.log(n)[-1] == ("status", "offline") and rig.states() == [False]


def test_busy_before_any_answer_stays_unknown(rig):
    rig.node.apply(NO_NEWS)
    assert rig.status() == "offline" and rig.states() == []


def test_a_hung_poller_expires_the_reading_on_its_own(rig):
    rig.node.apply(YES)
    rig.advance(106)                                         # no apply at all: only the tick
    assert rig.status() == "offline"


def test_random_sequences_never_report_empty_without_a_no():
    rng = random.Random(7)
    for _ in range(50):
        r = Rig()
        for _ in range(40):
            result = rng.choice([YES, NO, NO_NEWS, UNREACHABLE, "advance", "drop"])
            n = r.mark()
            if result == "advance":
                r.advance(rng.choice([10, 60, 200]))
            elif result == "drop":
                r.transport.drop(5)
                r.advance(rng.choice([6, 300]))
            else:
                r.node.apply(result)
            falses = [p for s, p in r.log(n) if s == "state" and p["endpoints"]["presence"]["motion"] is False]
            if falses:                                       # a false state needs a fresh NO as its source
                assert r.node.reading is False
                assert result == NO or r.clock.monotonic() - r.node.read_at <= r.node.stale_after_s


# ------------------------------------------------------------------------------------------------ broker
def test_link_loss_sends_the_will_and_reconnect_restores_a_fresh_reading(rig):
    rig.node.apply(YES)
    n = rig.mark()
    rig.transport.drop(5)
    assert rig.log(n) == [("status", "offline")]
    rig.advance(6)
    kinds = [(s, p) for s, p in rig.log(n) if s in ("status", "state")]
    assert kinds[-1] == ("status", "online") and kinds[-2][0] == "state"


def test_reconnect_after_the_reading_went_stale_stays_offline_without_state(rig):
    rig.node.apply(NO)
    rig.transport.drop(5)
    n = rig.mark()
    rig.advance(600)
    after = rig.log(n)
    assert ("status", "offline") in after and all(s != "state" for s, _ in after)


def test_shutdown_says_offline(rig):
    rig.node.apply(YES)
    n = rig.mark()
    rig.node.shutdown()
    assert rig.log(n) == [("status", "offline")]


# ------------------------------------------------------------------------------------------------ no actuator
def test_commands_can_change_nothing(rig):
    rig.node.apply(NO)
    n = rig.mark()
    rig.bus.inject(NODE_ID, {"cmd_id": "3f0c1c2e-1111-4222-8333-abcdefabcdef", "endpoint": "presence",
                             "set": {"motion": True}, "by": "agent"})
    (ack,) = [p for s, p in rig.log(n) if s == "ack"]
    assert ack["ok"] is False and ack["error"] == "unsupported" and rig.node.reading is False
    assert all(s == "ack" for s, _ in rig.log(n))
    rig.bus.inject(NODE_ID, {"cmd_id": "3f0c1c2e-2222-4222-8333-abcdefabcdef", "cmd": "identify", "duration_s": 5})
    assert [p for s, p in rig.log(n) if s == "ack"][-1]["ok"] is True and rig.node.reading is False


# ------------------------------------------------------------------------------------------------ config
BASE = {"label": "presence-livingroom", "broker_host": "192.168.1.10", "vision_secret_file": "/x/presence.secret",
        "creds_dir": "/x/creds"}


def test_config_defaults():
    c = parse(BASE)
    assert c.poll_s == 45 and c.source_id == "livingroom" and c.stale_after_s == 105 and c.node_id == node_id_for(c.label)
    assert parse({**BASE, "poll_s": 20}).stale_after_s == 55


@pytest.mark.parametrize("bad", [{"poll_s": 5}, {"poll_s": "45"}, {"source_id": "../x"}, {"label": "a b"},
                                 {"vision_url": "http://user:pw@h"}, {"vision_url": "file:///etc/passwd"}, {"extra": 1},
                                 {"max_age_s": 10}, {"broker_port": 0}])
def test_bad_config_is_refused(bad):
    with pytest.raises(ConfigError):
        parse({**BASE, **bad})


def test_missing_keys_are_refused():
    with pytest.raises(ConfigError):
        parse({"label": "x"})
