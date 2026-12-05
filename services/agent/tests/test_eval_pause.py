"""-PauseAutomations: the eval switches the automation kill switch off for the run and puts the previous state back whatever
happens: success, an error, Ctrl+C. A switch that was already off stays off."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys

import pytest
from test_eval_harness import TOOLS, harness_env, run_args       # also puts tools/eval on sys.path
from test_eval_guard import LIVE

import run_eval


async def run(tmp_path, url, **kw):
    """cmd_run in a worker thread; whatever it raises (KeyboardInterrupt and SystemExit included) is returned."""
    args = run_args(url, tmp_path / "p", only="cmd-fan-on", pause_automations=True, **kw)

    def go():
        try:
            run_eval.cmd_run(args)
        except BaseException as e:  # noqa: BLE001
            return e

    os.environ["EDGE_EVAL_PASSWORD"] = "hunter2-not-real"
    try:
        return await asyncio.to_thread(go)
    finally:
        del os.environ["EDGE_EVAL_PASSWORD"]


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setattr(run_eval, "RESTORE_RETRY_S", 0.0)
    e, gw, server, url = await harness_env(tmp_path)
    gw.rules = LIVE
    yield e, gw, url
    await server.stop()
    await e.close()


def clean(out):
    return "hunter2" not in out and "t-alice" not in out


async def test_a_successful_run_is_made_with_the_switch_off_and_restores_it(world, tmp_path, capsys):
    _, gw, url = world
    assert await run(tmp_path, url) is None
    out = capsys.readouterr().out
    assert gw.puts == [False, True] and gw.automations_enabled is True
    assert gw.chats and set(gw.switch_during_chat) == {False} and set(gw.switch_during_set) <= {False}
    assert "automations_enabled = true" in out and out.rstrip().endswith("automations restored to ON") and clean(out)


async def test_a_switch_that_was_off_is_left_alone(world, tmp_path, capsys):
    _, gw, url = world
    gw.automations_enabled = False
    assert await run(tmp_path, url) is None
    out = capsys.readouterr().out
    assert gw.puts == [] and gw.automations_enabled is False and gw.chats
    assert "already off" in out and out.rstrip().endswith("automations restored to OFF")


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
@pytest.mark.parametrize("where", ["chat", "devices"])
async def test_an_error_or_ctrl_c_still_restores(world, tmp_path, capsys, monkeypatch, error, where):
    _, gw, url = world
    real = getattr(run_eval.Gateway, where)

    def fail(self, *a, **k):
        if gw.puts:                                   # only once the run is under way (the switch is off)
            raise error
        return real(self, *a, **k)

    monkeypatch.setattr(run_eval.Gateway, where, fail)
    got = await run(tmp_path, url)
    out = capsys.readouterr().out
    assert got is error and gw.puts == [False, True] and gw.automations_enabled is True
    assert "automations restored to ON" in out and clean(out)


async def test_nothing_changes_when_the_user_says_no_at_start(world, tmp_path, monkeypatch):
    _, gw, url = world
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    assert await run(tmp_path, url, yes=False) is None
    assert gw.puts == [] and not gw.chats


async def test_a_switch_off_that_fails_sends_no_phrase_and_still_restores(world, tmp_path, capsys):
    _, gw, url = world
    gw.put_statuses = [500]
    got = await run(tmp_path, url)
    assert isinstance(got, SystemExit) and got.code == 2 and not gw.chats and not gw.direct_sets
    assert gw.puts == [False, True] and "automations restored to ON" in capsys.readouterr().out


async def test_a_restore_is_retried(world, tmp_path, capsys):
    _, gw, url = world
    gw.put_statuses = [200, 502, 200]
    assert await run(tmp_path, url) is None
    assert gw.puts == [False, True, True] and "automations restored to ON" in capsys.readouterr().out


async def test_a_restore_that_keeps_failing_is_loud_and_exits_3(world, tmp_path, capsys):
    _, gw, url = world
    gw.put_statuses = [200, 500, 500, 500]
    got = await run(tmp_path, url)
    out = capsys.readouterr().out
    assert isinstance(got, SystemExit) and got.code == 3
    assert "NOT restored" in out and "automations_enabled = $true" in out and "restored to ON" not in out and clean(out)


async def test_an_expired_session_logs_in_again_to_restore(world, tmp_path, capsys):
    _, gw, url = world
    gw.put_statuses = [200, 401, 401, 200]            # the access token and its refresh are both gone
    assert await run(tmp_path, url) is None
    assert gw.automations_enabled is True and len(gw.logins) >= 2


async def test_an_unreadable_switch_stops_before_anything(world, tmp_path):
    _, gw, url = world
    gw.switch_status = 403
    got = await run(tmp_path, url)
    assert isinstance(got, SystemExit) and gw.puts == [] and not gw.chats


async def test_pause_and_allow_together_are_refused(world, tmp_path):
    _, gw, url = world
    got = await run(tmp_path, url, allow_automations=True)
    assert isinstance(got, SystemExit) and gw.puts == [] and not gw.chats


async def test_a_real_interrupt_signal_restores(world, tmp_path):
    """The script as its own process, interrupted by the console (Ctrl+Break here; Ctrl+C raises the same way)."""
    _, gw, url = world
    cmd = [sys.executable, str(TOOLS / "run_eval.py"), "run", "--base-url", url, "--user", "alice", "--label", "new",
           "--out", str(tmp_path / "sig"), "--only", "command", "--confirm-risk", "skip", "--yes", "--settle", "0",
           "--pause", "0.5", "--pause-automations"]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    log = open(tmp_path / "sig.log", "w+b")
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
                            env={**os.environ, "EDGE_EVAL_PASSWORD": "hunter2-not-real", "PYTHONUNBUFFERED": "1"})
    try:
        for _ in range(300):
            if len(gw.chats) >= 2:
                break
            await asyncio.sleep(0.1)
        assert len(gw.chats) >= 2 and gw.automations_enabled is False
        proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        for _ in range(300):
            if proc.poll() is not None:
                break
            await asyncio.sleep(0.1)
        log.seek(0)
        out = log.read().decode("utf-8", "replace")
        assert proc.poll() == 130, (proc.poll(), out[-600:])
        assert gw.automations_enabled is True and "automations restored to ON" in out and clean(out)
    finally:
        if proc.poll() is None:
            proc.kill()                               # our own child, by handle
        log.close()
