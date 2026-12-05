"""Retention: chat history and turn traces older than N days, or beyond a row cap, are pruned in small batches by a
background task that waits while a chat turn is running. Nothing else in the database is touched."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
from test_ambient_polarity import ONE_LIGHT, custom_env

from agent.config import load_config
from agent.retention import DEFAULTS, retention_settings
from agent.store import Store

DAY = 86400.0
KEPT_TABLES = ("action_log", "memories", "rules")


def add(store, table, n, age_days, session="s"):
    ts = time.time() - age_days * DAY
    for i in range(n):
        if table == "messages":
            store._q("INSERT INTO messages(user_id,session_id,role,text,ts) VALUES('u',?,'user',?,?)", (session, f"m{i}", ts))
        else:
            store._q("INSERT INTO turn_traces(ts,user_id,route,detail) VALUES(?,'u','fast','{}')", (ts,))


def count(store, table):
    return store._q(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


def drain(store, **kw):
    args = dict(cutoff=time.time() - 30 * DAY, max_messages=20000, max_traces=5000, batch=200)
    args.update(kw)
    steps = []
    while True:
        done = store.prune_batch(**args)
        if not any(done.values()):
            return steps
        steps.append(done)


def test_old_history_and_traces_go_recent_ones_stay():
    s = Store()
    for table in ("messages", "turn_traces"):
        add(s, table, 5, 31)
        add(s, table, 3, 29)
    drain(s)
    assert count(s, "messages") == 3 and count(s, "turn_traces") == 3


def test_a_batch_deletes_at_most_batch_rows_per_table():
    s = Store()
    add(s, "messages", 25, 40)
    add(s, "turn_traces", 25, 40)
    steps = drain(s, batch=10)
    assert [d["messages"] for d in steps] == [10, 10, 5] and [d["turn_traces"] for d in steps] == [10, 10, 5]


def test_the_row_caps_drop_the_oldest_even_when_young():
    s = Store()
    add(s, "messages", 30, 1)
    add(s, "turn_traces", 30, 1)
    newest = s._q("SELECT MAX(id) AS i FROM messages")[0]["i"]
    drain(s, max_messages=12, max_traces=7, batch=5)
    assert count(s, "messages") == 12 and count(s, "turn_traces") == 7
    assert s._q("SELECT MIN(id) AS i FROM messages")[0]["i"] == newest - 11


def test_a_summary_goes_only_when_its_session_has_nothing_recent():
    s = Store()
    old = time.time() - 40 * DAY
    for session in ("dead", "alive", "fresh"):
        s.put_summary("u", session, "x", 0)
    s._q("UPDATE summaries SET ts=? WHERE session_id IN ('dead','alive')", (old,))
    add(s, "messages", 2, 40, "dead")
    add(s, "messages", 2, 1, "alive")
    drain(s)
    assert sorted(r["session_id"] for r in s._q("SELECT session_id FROM summaries")) == ["alive", "fresh"]


def test_pruning_changes_no_schema_and_no_other_table(tmp_path):
    path = str(tmp_path / "agent.sqlite")
    s = Store(path)
    s.add_memory("u", "likes it warm")
    s.add_rule("r", "x", {}, [])
    s.log_action(user_id="u", req_id="r1", trigger_kind="user", trigger_ref=None, reason="why", tool="set_state",
                 args={}, status="ok", ok=True)
    s._q("UPDATE action_log SET ts=0")
    s._q("UPDATE memories SET updated_at=0")
    add(s, "messages", 5, 400)
    add(s, "turn_traces", 5, 400)

    def snapshot():
        db = sqlite3.connect(path)
        schema = db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        rows = {t: db.execute(f"SELECT * FROM {t}").fetchall() for t in KEPT_TABLES}
        db.close()
        return schema, rows

    before = snapshot()
    drain(s, max_messages=1, max_traces=1)
    assert snapshot() == before and count(s, "messages") == 0
    s.close()
    again = Store(path)                                              # the agent still starts on the pruned database
    again.add_message("u", "s", "user", "hello")
    again.log_trace(user_id="u", req_id="r2", route="fast", detail={})
    assert again.recent("u", "s") == [("user", "hello")] and len(again.list_memories("u")) == 1
    again.close()


def test_defaults_and_overrides():
    assert retention_settings({}) == DEFAULTS and DEFAULTS["enabled"] and DEFAULTS["days"] == 30
    assert retention_settings({"days": 7})["days"] == 7 and retention_settings({"days": 7})["batch"] == DEFAULTS["batch"]


@pytest.mark.parametrize("bad", [{"days": 0}, {"days": "30"}, {"days": True}, {"batch": 5000}, {"max_messages": 0},
                                 {"max_traces": -1}, {"interval_s": 1}, {"enabled": 1}, {"nope": 1}, []])
def test_a_bad_setting_stops_the_agent_at_start(tmp_path, bad):
    p = tmp_path / "agent.json"
    p.write_text(json.dumps({"retention": bad}))
    with pytest.raises(ValueError, match="retention"):
        load_config(str(p))


async def env_with_old_rows(tmp_path, **settings):
    e = await custom_env(tmp_path, ONE_LIGHT)
    e.agent.retention.update(settings)
    add(e.agent.store, "messages", 25, 40)
    add(e.agent.store, "turn_traces", 25, 40)
    return e


async def test_the_task_waits_while_a_chat_turn_is_running(tmp_path):
    e = await env_with_old_rows(tmp_path, batch=10)
    try:
        e.agent.prune_pause_s = e.agent.prune_busy_wait_s = 0.01
        e.agent.chat._active = 1
        task = asyncio.create_task(e.agent.prune_once())
        await asyncio.sleep(0.15)
        assert not task.done() and count(e.agent.store, "messages") == 25
        e.agent.chat._active = 0
        deleted = await asyncio.wait_for(task, 5)
        assert deleted["messages"] == 25 and count(e.agent.store, "messages") == 0
    finally:
        await e.close()


async def test_the_background_task_starts_prunes_and_stops(tmp_path):
    e = await env_with_old_rows(tmp_path)
    try:
        assert e.agent._prune_task is not None and not e.agent._prune_task.done()
        assert count(e.agent.store, "messages") == 25                 # not at start: only after the first delay
        e.agent._prune_task.cancel()
        e.agent.prune_first_delay_s = 0.01
        e.agent._start_pruning()
        for _ in range(200):
            if not count(e.agent.store, "messages"):
                break
            await asyncio.sleep(0.02)
        assert count(e.agent.store, "messages") == 0 and count(e.agent.store, "turn_traces") == 0
        task = e.agent._prune_task
    finally:
        await e.close()
    assert task.done()


async def test_a_failing_prune_is_logged_and_the_task_keeps_going(tmp_path, caplog):
    e = await env_with_old_rows(tmp_path)
    try:
        calls = []

        def boom(**kw):
            calls.append(1)
            raise sqlite3.OperationalError("database is locked")

        e.agent.store.prune_batch = boom
        e.agent._prune_task.cancel()
        e.agent.prune_first_delay_s = 0.01
        e.agent.retention["interval_s"] = 0.02
        e.agent._start_pruning()
        await asyncio.sleep(0.2)
        assert len(calls) >= 2 and not e.agent._prune_task.done() and "prune failed" in caplog.text
    finally:
        await e.close()


async def test_disabled_means_no_task_and_the_trace_cap_comes_from_config(tmp_path):
    from agent.config import AgentConfig
    from agent.mock import ScriptedLLM
    from agent.service import Agent
    agent = Agent(AgentConfig(db_path=":memory:", warm_prefix=False, retention={"enabled": False, "max_traces": 3}),
                  ScriptedLLM(True))
    await agent.start()
    try:
        assert agent._prune_task is None
        for i in range(6):
            agent.store.log_trace(user_id="u", req_id=str(i), route="fast", detail={})
        assert count(agent.store, "turn_traces") == 3
    finally:
        await agent.stop()
