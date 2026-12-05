"""Operations view of the household (gateway.yaml 3.1.0): the admin fields of GET /system/health and the disk warnings.

Two files in the data directory are written on the host, by root, outside this container: `ops-disk.json`
(tools/ops/brain/disk_guard.py) and `ops-backup.json` (tools/backup/edge_backup.py). They and every upstream reply are read
defensively: a value that is missing, of the wrong type or stale is reported as null, never guessed."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from .automations import ADMIN_ONLY, _plain
from .upstream import UpstreamError

log = logging.getLogger("gateway.ops")

WARN_PCT, CRITICAL_PCT = 80, 90
DISK_STALE_S = 2 * 3600                 # the brain's guard runs every 15 minutes
CHECK_EVERY_S = 300.0
NOTIFY_THROTTLE_S = 86400               # at most one notification per level per day
MAX_STATUS_BYTES = 64 * 1024
MAX_STALE_NAMES = 64


def _int(v, lo: int = 0, hi: int = 2**53) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


def _number(v) -> float | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1e9 else None


def _bool(v) -> bool | None:
    return v if isinstance(v, bool) else None


async def _call(client, path: str, **kw) -> dict | None:
    """A short GET; None when the service did not answer 200 with an object."""
    try:
        status, body = await asyncio.wait_for(client.call("GET", path, timeout=2.0, **kw), 2.5)
    except (UpstreamError, asyncio.TimeoutError):
        return None
    return body if status == 200 and isinstance(body, dict) else None


class Ops:
    def __init__(self, ctx) -> None:
        self.ctx = ctx

    # ---- the host's status files
    def _status(self, name: str) -> dict:
        try:
            p = Path(self.ctx.cfg.data) / name
            if p.stat().st_size > MAX_STATUS_BYTES:
                return {}
            v = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        return v if isinstance(v, dict) else {}

    def brain_pct(self) -> int | None:
        s = self._status("ops-disk.json")
        ts = _int(s.get("ts"))
        if ts is None or self.ctx.clock() - ts > DISK_STALE_S:
            return None
        return _int(s.get("used_pct"), 0, 100)

    def backup(self) -> dict:
        ts = _int(self._status("ops-backup.json").get("last_ok_ts"), 1_000_000_000)
        age = None if ts is None else round(max(0.0, self.ctx.clock() - ts) / 3600, 1)
        return {"last_ok_ts": ts, "age_hours": age}

    # ---- the vision node (its /health is open; `disk=1` is vision-node-internal 2.2.0)
    async def vision(self) -> dict:
        """{vision: bool|None, speech: bool|None, disk: int|None}. None = not set up or not reported."""
        b = await _call(self.ctx.vision, "/health", params={"disk": "1"})
        if b is None:
            return {"vision": False, "speech": False, "disk": None}
        models = [m for m in b.get("models") or [] if isinstance(m, dict) and isinstance(m.get("name"), str)]

        def loaded(speech: bool) -> bool | None:
            mine = [m.get("loaded") is True for m in models if m["name"].startswith("whisper") is speech]
            return all(mine) if mine else None
        return {"vision": loaded(False), "speech": loaded(True), "disk": _int(b.get("disk_used_pct"), 0, 100)}

    # ---- the agent: `llm_check` and `db` of GET /v1/health (agent-internal.yaml 1.4.0)
    async def agent(self) -> tuple[dict, dict]:
        b = await _call(self.ctx.agent, "/v1/health") or {}
        check, db = b.get("llm_check"), b.get("db")
        if isinstance(check, dict) and _int(check.get("checked_at"), 1_000_000_000) is not None:
            llm = {"ok": _bool(check.get("ok")), "latency_ms": _number(check.get("latency_ms"))}
        else:                           # an older agent, or no check finished yet: the word is all there is
            word = b.get("llm")
            llm = {"ok": {"up": True, "mock": True, "down": False}.get(word) if isinstance(word, str) else None,
                   "latency_ms": None}
        db = db if isinstance(db, dict) else {}
        return llm, {"bytes": _int(db.get("bytes")), "wal_bytes": _int(db.get("wal_bytes"))}

    @staticmethod
    def nodes(listing) -> dict:
        """From device-hub's admin node list. Pending nodes are not part of the household yet. `stale` = approved but offline,
        named by the admin's endpoint names."""
        if not isinstance(listing, list):
            return {"total": None, "online": None, "stale": []}
        mine = [n for n in listing if isinstance(n, dict) and n.get("status") in ("online", "offline")]
        stale = []
        for n in mine:
            if n["status"] == "offline":
                names = [_plain(e["name"], 48) for e in n.get("endpoints") or [] if isinstance(e, dict) and isinstance(e.get("name"), str)]
                stale.append(_plain(", ".join(x for x in names if x) or n.get("node_id") or "node", 100))
        return {"total": len(mine), "online": sum(n["status"] == "online" for n in mine), "stale": sorted(stale)[:MAX_STALE_NAMES]}

    async def admin_health(self, node_listing) -> dict:
        (llm, db), v = await asyncio.gather(self.agent(), self.vision())
        return {"llm": llm, "db": db, "vision": {"ok": v["vision"]}, "speech": {"ok": v["speech"]},
                "nodes": self.nodes(node_listing), "disk": {"brain_pct": self.brain_pct(), "vlmpi_pct": v["disk"]},
                "backup": self.backup(), "automations": {"enabled": self.ctx.auto.enabled}}

    # ---- disk warnings
    async def check_disk(self) -> list[dict]:
        """One notification per level, naming every computer at that level; the throttle keeps it to one a day."""
        pcts = [("The main computer", self.brain_pct()), ("The vision computer", (await self.vision())["disk"])]
        sent = []
        for level, lo, hi, head in (("critical", CRITICAL_PCT, 101, "Disk almost full."),
                                    ("warning", WARN_PCT, CRITICAL_PCT, "Disk getting full.")):
            hit = [f"{name}: {p}% used." for name, p in pcts if p is not None and lo <= p < hi]
            if not hit:
                continue
            n = self.ctx.auto.notify(level, "system", None, None, " ".join([head, *hit]), owner=ADMIN_ONLY, rooms=[],
                                     throttle_s=NOTIFY_THROTTLE_S)
            if n:
                sent.append(n)
        return sent


async def run_ops(ops: Ops, stop: asyncio.Event, every_s: float = CHECK_EVERY_S) -> None:
    while not stop.is_set():
        try:
            await ops.check_disk()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("disk check failed")
        try:
            await asyncio.wait_for(stop.wait(), every_s)
        except asyncio.TimeoutError:
            pass
