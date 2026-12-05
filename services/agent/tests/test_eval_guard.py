"""The eval refuses to run while a live automation could write to a device: the gateway's kill switch is on and an approved,
enabled rule has a set_state action. Nothing (no phrase, no device reset) is sent before that check."""
from __future__ import annotations

import json

import pytest
from test_eval_harness import harness_env, read_csv, run_args, run_harness


def rule(name, action="set_state", status="approved", enabled=True):
    a = {"type": "notify", "text": "x"} if action == "notify" else \
        {"type": "set_state", "endpoint_id": "ep_c0000001", "capability": "power", "value": False}
    return {"rule_id": "ru_00000001", "name": name, "status": status, "enabled": enabled, "action": a}


LIVE = [rule("Lamp at night"), rule("test off"), rule("Only tells me", "notify"),
        rule("Not approved", status="proposed", enabled=False), rule("Switched off", status="disabled", enabled=False)]


async def run(tmp_path, monkeypatch, gw, url, **kw):
    await run_harness(monkeypatch, run_args(url, tmp_path / "g", only="cmd-fan-on", **kw))


def nothing_sent(gw, env):
    return not gw.chats and not gw.direct_sets and not env.llm.requests


async def test_an_acting_rule_stops_the_eval_before_anything_is_sent(tmp_path, monkeypatch, capsys):
    e, gw, server, url = await harness_env(tmp_path)
    gw.rules = LIVE
    try:
        with pytest.raises(SystemExit) as x:
            await run(tmp_path, monkeypatch, gw, url)
        out = capsys.readouterr().out
        assert x.value.code == 2 and nothing_sent(gw, e)
        assert "Automations kill switch: automations_enabled = true" in out
        assert "Lamp at night" in out and "test off" in out
        assert not any(n in out for n in ("Only tells me", "Not approved", "Switched off"))
        assert "PUT /admin/automations/kill-switch" in out and '{"automations_enabled": false}' in out
        assert "Invoke-RestMethod -Method Put" in out and "-AllowAutomations" in out
        assert "t-alice" not in out and not (tmp_path / "g.json").exists()
    finally:
        await server.stop()
        await e.close()


@pytest.mark.parametrize("enabled,rules,kw,header", [
    (False, LIVE, {}, "automations_enabled = false"),
    (True, LIVE[2:], {}, "automations_enabled = true"),
    (True, [], {}, "automations_enabled = true"),
    (True, LIVE, {"allow_automations": True}, "automations_enabled = true"),
])
async def test_the_eval_runs_when_nothing_can_act_or_when_overridden(tmp_path, monkeypatch, capsys, enabled, rules, kw, header):
    e, gw, server, url = await harness_env(tmp_path)
    gw.rules, gw.automations_enabled = rules, enabled
    try:
        await run(tmp_path, monkeypatch, gw, url, **kw)
        out = capsys.readouterr().out
        assert header in out and gw.chats and read_csv(str(tmp_path / "g.csv"))
        assert json.loads((tmp_path / "g.json").read_text(encoding="utf-8"))["automations_enabled"] is enabled
        if kw:
            assert "WARNING" in out and "test off" in out
    finally:
        await server.stop()
        await e.close()


@pytest.mark.parametrize("path,status", [("switch", 403), ("rules", 500), ("switch", 404)])
async def test_a_state_that_cannot_be_read_stops_the_eval(tmp_path, monkeypatch, capsys, path, status):
    e, gw, server, url = await harness_env(tmp_path)
    setattr(gw, path + "_status", status)
    try:
        with pytest.raises(SystemExit):
            await run(tmp_path, monkeypatch, gw, url)
        out = capsys.readouterr().out
        assert "automations_enabled = unknown" in out if path == "switch" else "HTTP 500" in out
        assert str(status) in out and nothing_sent(gw, e)
        await run(tmp_path, monkeypatch, gw, url, allow_automations=True)
        assert gw.chats
    finally:
        await server.stop()
        await e.close()


def test_a_rule_name_cannot_forge_output_lines():
    import run_eval
    assert run_eval.rule_label({"name": "x\n\x1b[2Jfake" + "y" * 80, "rule_id": "ru_00000001"}) == "x  [2Jfake" + "y" * 38 + " (ru_00000001)"
