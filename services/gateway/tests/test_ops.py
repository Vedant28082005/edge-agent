"""gateway.yaml 3.1.0: the admin fields of GET /system/health and the disk warnings."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from gateway.ops import Ops
from gateway.upstream import JsonClient
from test_contract import validate

ROWS = {"gateway", "device-hub", "agent", "vision-node"}
NODES = [
    {"node_id": "esp32-aabbccddeeff", "status": "online", "endpoints": [{"name": "Ceiling light"}]},
    {"node_id": "esp32-000000000002", "status": "offline", "endpoints": [{"name": "Bedroom fan"}, {"name": "Fan\u0007 sensor"}]},
    {"node_id": "esp32-000000000003", "status": "offline", "endpoints": []},
    {"node_id": "esp32-000000000004", "status": "pending", "endpoints": []},
]


def health(gw, who="admin") -> dict:
    r = gw.pub.get("/system/health", headers=gw.h(who))
    assert r.status_code == 200, r.text
    validate({"$ref": "#/components/schemas/SystemHealth"}, r.json())
    return r.json()


def put_status(gw, name: str, value) -> None:
    gw.ctx.cfg.data.mkdir(parents=True, exist_ok=True)
    (gw.ctx.cfg.data / name).write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def vision(gw, body: dict | None) -> list:
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if body is None:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=body)
    gw.ctx.vision = JsonClient("vision-node", "http://vision", 1.0, None, httpx.MockTransport(handler))
    return seen


def disk_node(pct, **extra) -> dict:
    return {"mem_available_mb": 900, "queue_depth": 0, "models": [{"name": "qwen3-vl-2b-q4", "loaded": True}], "disk_used_pct": pct, **extra}


@pytest.fixture
def ops_gw(gw, tmp_path):
    gw.ctx.cfg.data_dir = str(tmp_path / "gwdata")
    return gw


@pytest.mark.parametrize("who", ["member", "guest"])
def test_members_and_guests_see_what_they_saw_before(ops_gw, who):
    body = health(ops_gw, who)
    assert set(body) == {"nodes"} and {n["name"] for n in body["nodes"]} == ROWS


def test_admin_gets_every_field(ops_gw):
    now = int(ops_gw.clock())
    put_status(ops_gw, "ops-disk.json", {"ts": now - 60, "used_pct": 43})
    put_status(ops_gw, "ops-backup.json", {"last_ok_ts": now - 7200, "last_ok": True})
    seen = vision(ops_gw, disk_node(70, models=[{"name": "qwen3-vl-2b-q4", "loaded": True}, {"name": "whisper-base.en", "loaded": False}]))
    a = health(ops_gw)["admin"]
    assert a["disk"] == {"brain_pct": 43, "vlmpi_pct": 70}
    assert a["backup"] == {"last_ok_ts": now - 7200, "age_hours": 2.0}
    assert a["vision"] == {"ok": True} and a["speech"] == {"ok": False}
    assert a["automations"] == {"enabled": True}
    assert a["llm"] == {"ok": True, "latency_ms": 3} and a["db"] == {"bytes": 1048576, "wal_bytes": 4096}
    assert a["nodes"] == {"total": 1, "online": 1, "stale": []}           # the mock hub's one node
    assert any(u.endswith("/health?disk=1") for u in seen)


def test_unknown_values_are_null_not_guesses(ops_gw):
    vision(ops_gw, None)
    ops_gw.ctx.agent = JsonClient("agent", "http://agent", 1.0, None,          # an agent before 1.4.0
                                  httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})))
    a = health(ops_gw)["admin"]
    assert a["disk"] == {"brain_pct": None, "vlmpi_pct": None}
    assert a["backup"] == {"last_ok_ts": None, "age_hours": None}
    assert a["vision"] == {"ok": False} and a["speech"] == {"ok": False}
    assert a["db"] == {"bytes": None, "wal_bytes": None}


@pytest.mark.parametrize("content", ["not json", "[1,2]", {"ts": "now", "used_pct": 50}, {"ts": 1, "used_pct": 50},
                                     {"used_pct": 50}, "x" * 70_000])
def test_a_bad_or_stale_disk_file_reads_as_unknown(ops_gw, content):
    put_status(ops_gw, "ops-disk.json", content)
    assert Ops(ops_gw.ctx).brain_pct() is None


@pytest.mark.parametrize("pct", [True, -1, 101, 50.5, "50"])
def test_a_bad_percentage_reads_as_unknown(ops_gw, pct):
    put_status(ops_gw, "ops-disk.json", {"ts": int(ops_gw.clock()), "used_pct": pct})
    assert Ops(ops_gw.ctx).brain_pct() is None


_NO_DB = {"bytes": None, "wal_bytes": None}
_CHECK = {"ok": True, "latency_ms": 12, "checked_at": 1_700_000_000}
_DB = {"bytes": 4096, "wal_bytes": 0, "rows_traces": 7, "rows_messages": 9}


@pytest.mark.parametrize("agent,llm,db", [
    ({"ok": True, "llm": "up"}, {"ok": True, "latency_ms": None}, _NO_DB),                         # an agent before 1.4.0
    ({"ok": True, "llm": "down"}, {"ok": False, "latency_ms": None}, _NO_DB),
    ({"ok": True, "llm": "up", "llm_check": _CHECK, "db": _DB}, {"ok": True, "latency_ms": 12}, {"bytes": 4096, "wal_bytes": 0}),
    ({"ok": True, "llm": "up", "llm_check": {**_CHECK, "ok": False, "latency_ms": None}},          # the check is believed
     {"ok": False, "latency_ms": None}, _NO_DB),
    ({"ok": True, "llm": "up", "llm_check": {"ok": False, "latency_ms": None, "checked_at": None}},  # not checked yet
     {"ok": True, "latency_ms": None}, _NO_DB),
    ({"ok": True, "llm_check": {"ok": "yes", "latency_ms": -1, "checked_at": 1_700_000_000}, "db": {"bytes": "4096"}},
     {"ok": None, "latency_ms": None}, _NO_DB),
])
def test_llm_and_db_come_from_the_agent_health(ops_gw, agent, llm, db):
    ops_gw.ctx.agent = JsonClient("agent", "http://agent", 1.0, None, httpx.MockTransport(lambda r: httpx.Response(200, json=agent)))
    vision(ops_gw, disk_node(10))
    a = health(ops_gw)["admin"]
    assert a["llm"] == llm and a["db"] == db


def test_offline_approved_nodes_are_listed_by_name():
    got = Ops.nodes(NODES)
    assert got == {"total": 3, "online": 1, "stale": ["Bedroom fan, Fan sensor", "esp32-000000000003"]}
    assert Ops.nodes({"error": "x"}) == {"total": None, "online": None, "stale": []}


def test_the_page_loads_when_device_hub_is_down(ops_gw):
    def refuse(request):
        raise httpx.ConnectError("down")
    ops_gw.ctx.hub = JsonClient("device-hub", "http://hub", 1.0, None, httpx.MockTransport(refuse))
    async def hub_call(method, path, actor=None, **kw):
        return await ops_gw.ctx.hub.call(method, path, **kw)
    ops_gw.ctx.hub.hub = hub_call
    body = health(ops_gw)
    assert body["admin"]["nodes"] == {"total": None, "online": None, "stale": []}


def test_the_kill_switch_state_is_shown(ops_gw):
    assert ops_gw.pub.put("/admin/automations/kill-switch", headers=ops_gw.h("admin"), json={"automations_enabled": False}).status_code == 200
    assert health(ops_gw)["admin"]["automations"] == {"enabled": False}


def disk_notes(gw, who="admin") -> list:
    gw._tok.clear()                                  # the test clock moves past the access token lifetime
    r = gw.pub.get("/notifications", headers=gw.h(who))
    assert r.status_code == 200, r.text
    for n in r.json()["items"]:
        validate({"$ref": "#/components/schemas/Notification"}, n)
    return [(n["level"], n["text"]) for n in reversed(r.json()["items"]) if n["text"].startswith("Disk")]


def check(gw, brain, vlmpi) -> None:
    put_status(gw, "ops-disk.json", {"ts": int(gw.clock()), "used_pct": brain})
    vision(gw, disk_node(vlmpi))
    asyncio.run(Ops(gw.ctx).check_disk())


@pytest.mark.parametrize("pct,level", [(79, None), (80, "warning"), (89, "warning"), (90, "critical"), (100, "critical")])
def test_disk_levels(ops_gw, pct, level):
    check(ops_gw, pct, 10)
    assert [lv for lv, _ in disk_notes(ops_gw)] == ([level] if level else [])


def test_one_notification_per_level_per_day_and_admins_only(ops_gw):
    check(ops_gw, 85, 95)
    notes = disk_notes(ops_gw)
    assert notes == [("critical", "Disk almost full. The vision computer: 95% used."),
                     ("warning", "Disk getting full. The main computer: 85% used.")]
    for _ in range(3):
        ops_gw.clock.advance(3600)
        check(ops_gw, 86, 96)
    assert len(disk_notes(ops_gw)) == 2
    assert disk_notes(ops_gw, "member") == []
    ops_gw.clock.advance(86400)
    check(ops_gw, 86, 96)
    assert len(disk_notes(ops_gw)) == 4
