"""/v1/health 1.4.0 (additive): `llm_check` is a cached background check of llama-server's own /health, `db` is the size of
agent.sqlite. `llm`, `hub` and `ok` are exactly what they were."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from test_ambient_polarity import ONE_LIGHT, custom_env

from agent.llm import LlmClient
from agent.mock import LocalServer
from agent.store import Store

CONTRACT = (Path(__file__).resolve().parents[3] / "contracts" / "openapi" / "agent-internal.yaml").read_text(encoding="utf-8")


class FakeLlm:
    mock = False

    def __init__(self, ok=True, delay=0.0):
        self.ok, self.delay, self.calls = ok, delay, 0

    async def health(self):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if isinstance(self.ok, Exception):
            raise self.ok
        return self.ok


async def with_llm(tmp_path, llm):
    e = await custom_env(tmp_path, ONE_LIGHT)
    e.agent.llm = llm
    return e


def test_the_contract_is_1_4_0_and_keeps_llm_a_string():      # shapes are checked by tools/contract-test.ps1 samples
    assert "version: 1.4.0" in CONTRACT and "llm: {type: string, enum: [up, down, mock]}" in CONTRACT
    assert "llm_check:" in CONTRACT and "rows_messages:" in CONTRACT


async def test_health_has_exactly_the_old_fields_plus_the_two_new_objects(tmp_path):
    e = await custom_env(tmp_path, ONE_LIGHT)
    try:
        h = await e.agent.health()
        assert set(h) == {"ok", "llm", "hub", "llm_check", "db"} and h["llm"] == "mock"
        assert set(h["llm_check"]) == {"ok", "latency_ms", "checked_at"}
        assert set(h["db"]) == {"bytes", "wal_bytes", "rows_traces", "rows_messages"}
    finally:
        await e.close()


@pytest.mark.parametrize("answer,ok", [(True, True), (False, False), (RuntimeError("boom"), False)])
async def test_the_check_records_what_llama_server_said(tmp_path, answer, ok):
    e = await with_llm(tmp_path, FakeLlm(answer, delay=0.06))
    try:
        before = int(time.time())
        await e.agent.check_llm_once()
        c = e.agent.llm_check
        assert c["ok"] is ok and before <= c["checked_at"] <= int(time.time())
        assert (isinstance(c["latency_ms"], int) and c["latency_ms"] >= 20) if ok else c["latency_ms"] is None
    finally:
        await e.close()


async def test_before_the_first_check_nothing_is_claimed(tmp_path):
    from agent.config import AgentConfig
    from agent.mock import ScriptedLLM
    from agent.service import Agent
    agent = Agent(AgentConfig(db_path=":memory:", warm_prefix=False), ScriptedLLM(True))
    assert agent.llm_check == {"ok": False, "latency_ms": None, "checked_at": None}
    await agent.stop()


async def test_the_background_task_refreshes_the_cache_and_a_request_never_does(tmp_path):
    llm = FakeLlm()
    e = await with_llm(tmp_path, llm)
    try:
        assert e.agent.llm_check_interval_s == 15.0
        e.agent._llm_check_task.cancel()
        e.agent.llm_check_interval_s = 0.05
        e.agent._start_llm_check()
        await asyncio.sleep(0.2)
        assert llm.calls >= 2 and e.agent.llm_check["ok"] is True
        e.agent._llm_check_task.cancel()
        llm.ok, n, cached = False, llm.calls, dict(e.agent.llm_check)
        h = await e.agent.health()
        assert h["llm_check"] == cached                     # served from the cache
        assert h["llm"] == "down" and llm.calls == n + 1    # the old string still asks, exactly once, as before
    finally:
        await e.close()


async def test_a_real_client_against_a_llama_style_health_endpoint(tmp_path):
    state = {"status": 200}

    async def health(_):
        return JSONResponse({"status": "ok"}, status_code=state["status"])

    server = LocalServer(Starlette(routes=[Route("/health", health)]))
    url = await server.start()
    http = httpx.AsyncClient()
    e = await with_llm(tmp_path, LlmClient(url, http=http))
    try:
        await e.agent.check_llm_once()
        assert e.agent.llm_check["ok"] is True
        state["status"] = 503                                # llama-server while it loads the model
        await e.agent.check_llm_once()
        assert e.agent.llm_check["ok"] is False and e.agent.llm_check["latency_ms"] is None
    finally:
        await http.aclose()
        await server.stop()
        await e.close()


def test_db_facts_of_a_file_database(tmp_path):
    path = tmp_path / "agent.sqlite"
    s = Store(str(path))
    for i in range(3):
        s.add_message("u", "s", "user", "x")
    s.log_trace(user_id="u", req_id="r", route="fast", detail={})
    f = s.facts()
    assert f["rows_messages"] == 3 and f["rows_traces"] == 1
    assert f["bytes"] == path.stat().st_size > 0 and f["wal_bytes"] == Path(str(path) + "-wal").stat().st_size > 0
    s.close()


def test_db_facts_never_raise():
    s = Store()
    assert s.facts() == {"bytes": None, "wal_bytes": None, "rows_traces": 0, "rows_messages": 0}
    s.close()
    broken = s.facts()
    assert broken == {"bytes": None, "wal_bytes": None, "rows_traces": None, "rows_messages": None}


async def test_over_http_still_needs_the_secret_and_answers_with_the_new_fields(tmp_path):
    from agent.app import create_app
    from agent.auth import ApiAuth
    import hashlib
    e = await custom_env(tmp_path, ONE_LIGHT)
    verifier = tmp_path / "api.sha256"
    verifier.write_text(hashlib.sha256(b"unit-test-gateway-value").hexdigest())
    server = LocalServer(create_app(e.agent, ApiAuth(str(verifier))))
    url = await server.start()
    try:
        async with httpx.AsyncClient() as c:
            assert (await c.get(url + "/v1/health")).status_code == 401      # what the container healthcheck sees
            j = (await c.get(url + "/v1/health", headers={"X-Service-Secret": "unit-test-gateway-value"})).json()
            assert j["llm"] == "mock" and "llm_check" in j and "db" in j and json.dumps(j)
    finally:
        await server.stop()
        await e.close()
