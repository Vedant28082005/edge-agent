"""v26: comfort phrases ("I'm cold") are answered by the deterministic path: a short fixed offer naming devices from the
registry, no model, nothing written until the user says yes."""
from __future__ import annotations

import time

import pytest
from conftest import one
from test_eval_harness import FakeGateway, read_csv, run_args, run_harness
from test_s15_deterministic import POSITION, POWER, SPEED, dev, sets
from test_v25_fixes import BEDLIGHT, FAN, HOUSE, call, home

from agent.mock import LocalServer
from agent.scope import Scope

COVER = dev(5, "Cover", "Bedroom", "cover", [POSITION])
THERMO = dev(6, "Thermostat", "Bedroom", "thermostat",
             [{"id": "mode", "kind": "actuator", "type": "enum", "values": ["heat", "cool", "off"]}])
LIVE = [*HOUSE, COVER]
ONE_LIGHT = [dev(2, "Bedroom light", "Bedroom", "light", [POWER]), dev(3, "Fan", "Bedroom", "fan", [POWER, SPEED])]
COVER_EP = "ep_c0000005"


async def say(e, text):
    _, ev = await e.chat(text)
    return one(ev, "final")


@pytest.mark.parametrize("devices,text,reply", [
    (LIVE, "I'm cold", "Want me to close Cover?"),
    (HOUSE, "I'm cold", "no heater"),
    ([*LIVE, THERMO], "I'm freezing", "Want me to set Thermostat to heat?"),
    (LIVE, "I'm feeling hot", "Want me to turn on Fan?"),
    (LIVE, "it's boiling in here", "Want me to turn on Fan?"),
    (ONE_LIGHT, "it's too dark in here", "Want me to turn on Bedroom light?"),
    (ONE_LIGHT, "it is so bright", "Want me to turn off Bedroom light?"),
    (LIVE, "it's stuffy in here", "Want me to turn on Fan?"),
    (LIVE, "it's too noisy", "Want me to turn off Fan?"),
    (LIVE, "it's really loud in here, please", "Want me to turn off Fan?"),
    ([HOUSE[0]], "I'm hot", "no fan"),
    ([HOUSE[0]], "it's stuffy", "no fan"),
    ([HOUSE[0]], "it's noisy", "no fan"),
    ([HOUSE[2]], "it's dark", "no light"),
])
async def test_the_comfort_reply_is_fixed_fast_and_writes_nothing(tmp_path, devices, text, reply):
    e = await home(tmp_path, devices=devices)
    try:
        t0 = time.perf_counter()
        f = await say(e, text)
        ms = (time.perf_counter() - t0) * 1000
        assert reply in f["text"] and f["route"] == "fast", f
        assert e.llm.requests == [] and sets(e) == [] and ms < 100, (len(e.llm.requests), sets(e), ms)
    finally:
        await e.close()


async def test_a_closed_cover_is_not_offered_to_close(tmp_path):
    e = await home(tmp_path, devices=LIVE)
    try:
        e.fake.state[COVER_EP]["position"] = 0
        f = await say(e, "I'm cold")
        assert "already closed" in f["text"] and "no heater" in f["text"] and "Want me to" not in f["text"], f
        assert sets(e) == [] and e.llm.requests == []
        await say(e, "yes")
        assert sets(e) == []                                   # no offer is open, so nothing runs
    finally:
        await e.close()


async def test_an_open_cover_is_still_offered(tmp_path):
    e = await home(tmp_path, devices=LIVE)
    try:
        e.fake.state[COVER_EP]["position"] = 40
        assert (await say(e, "I'm cold"))["text"] == "Want me to close Cover?"
    finally:
        await e.close()


async def test_only_the_cover_that_is_still_open_is_offered(tmp_path):
    other = dev(7, "Blind", "Bedroom", "cover", [POSITION])
    e = await home(tmp_path, devices=[*LIVE, other])
    try:
        e.fake.state[COVER_EP]["position"] = 0
        e.fake.state["ep_c0000007"]["position"] = 60
        assert (await say(e, "I'm cold"))["text"] == "Want me to close Blind?"
    finally:
        await e.close()


async def test_several_lights_are_listed_and_the_answer_picks_one(tmp_path):
    e = await home(tmp_path, devices=LIVE)
    try:
        q = (await say(e, "it's too dark in here"))["text"]
        assert q.startswith("Which one do you mean") and all(n in q for n in ("Lamp", "Bedroom light", "Test light")), q
        assert "among those" in (await say(e, "toaster"))["text"] and sets(e) == []
        await say(e, "the bedroom light")
        assert sets(e) == [(BEDLIGHT, "power", True)] and e.llm.requests == []
    finally:
        await e.close()


async def test_a_room_in_the_phrase_narrows_the_offer(tmp_path):
    e = await home(tmp_path, devices=LIVE)
    try:
        assert (await say(e, "it's dark in the living room"))["text"] == "Want me to turn on Test light?"
    finally:
        await e.close()


@pytest.mark.parametrize("text,yes,write", [
    ("I'm feeling hot", "yes", (FAN, "power", True)),
    ("I'm cold", "yes please", (COVER_EP, "position", 0)),
    ("it's noisy", "sure", (FAN, "power", False)),
])
async def test_yes_does_exactly_the_offered_action_once(tmp_path, text, yes, write):
    e = await home(tmp_path, devices=LIVE)
    try:
        await say(e, text)
        await say(e, yes)
        assert sets(e) == [write] and e.llm.requests == []
        await say(e, "yes")
        assert sets(e) == [write]
    finally:
        await e.close()


@pytest.mark.parametrize("no", ["no", "no thanks", "cancel"])
async def test_no_cancels_without_the_model(tmp_path, no):
    e = await home(tmp_path, devices=LIVE)
    try:
        await say(e, "I'm feeling hot")
        assert "Nothing was changed" in (await say(e, no))["text"]
        await say(e, "yes")
        assert sets(e) == []
    finally:
        await e.close()


async def test_a_new_message_drops_the_offer(tmp_path):
    e = await home(tmp_path, devices=LIVE)
    try:
        await say(e, "it's too dark in here")
        assert (await say(e, "I'm feeling hot"))["text"] == "Want me to turn on Fan?"
        await say(e, "turn off the lamp")
        n = len(sets(e))
        await say(e, "yes")
        assert len(sets(e)) == n
    finally:
        await e.close()


async def test_it_is_dark_is_not_read_as_the_last_device(tmp_path):
    e = await home(tmp_path, devices=ONE_LIGHT)
    try:
        await say(e, "turn on the fan")
        assert (await say(e, "it is too dark in here"))["text"] == "Want me to turn on Bedroom light?"
        assert e.llm.requests == []
    finally:
        await e.close()


async def test_an_offline_device_is_not_offered(tmp_path):
    devs = [dev(1, "Lamp", "Bedroom", "light", [POWER]), {**dev(2, "Bedroom light", "Bedroom", "light", [POWER]), "online": False}]
    e = await home(tmp_path, devices=devs)
    try:
        assert (await say(e, "it's dark"))["text"] == "Want me to turn on Lamp?"
    finally:
        await e.close()


@pytest.mark.parametrize("text", ["is it dark in here", "I'm cold, turn on the fan", "play something loud"])
async def test_other_sentences_are_not_taken_for_a_complaint(tmp_path, text):
    from agent.sched.comfort import comfort_request
    e = await home(tmp_path, devices=LIVE)
    try:
        assert comfort_request(text, e.agent.registry) is None
    finally:
        await e.close()


async def test_the_guard_still_rejects_an_unnamed_write_while_an_offer_is_open(tmp_path):
    e = await home(tmp_path, devices=LIVE)
    try:
        await say(e, "I'm feeling hot")
        e.llm.script.append((r".", {"calls": [call("ep_c0000001", "power", True)]}))
        await say(e, "organise my evening somehow")
        assert sets(e) == []
    finally:
        await e.close()


async def test_the_comfort_eval_cases_pass_through_the_harness(tmp_path, monkeypatch):
    e = await home(tmp_path, devices=LIVE)
    gw = FakeGateway(e, Scope(frozenset({"Bedroom"}), frozenset()))
    server = LocalServer(gw.app())
    url = await server.start()
    try:
        only = "comfort-hot,comfort-dark,comfort-cold,comfort-bright,comfort-stuffy,comfort-noisy"
        await run_harness(monkeypatch, run_args(url, tmp_path / "comfort", only=only))
        rows = read_csv(str(tmp_path / "comfort.csv"))
        bad = [(r["id"], r["notes"], r["reply"][:80]) for r in rows if r["correct"] != "yes"]
        assert not bad and len(rows) == 6, bad
    finally:
        await server.stop()
        await e.close()
