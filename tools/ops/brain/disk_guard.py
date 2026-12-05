#!/usr/bin/env python3
"""Disk guard of pi-brain. Standard library only; runs as root from edge-disk-guard.timer.

Measures the use of / (as `df` reports it), the three databases with their write-ahead logs and Docker's container logs,
and writes the figures to the gateway's data directory, where GET /system/health (admin) and the gateway's disk
notification read them. It changes and deletes nothing else.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

WARN_PCT, CRITICAL_PCT = 80, 90
STATUS_NAME = "ops-disk.json"
DATABASES = {"agent": "agent/agent.sqlite", "device-hub": "device-hub/device-hub.sqlite", "gateway": "gateway/gateway.db"}


def used_pct(path: str) -> int:
    """The Use% column of df: used / (used + available to users), rounded up."""
    u = shutil.disk_usage(path)
    return min(100, math.ceil(100 * u.used / max(1, u.used + u.free)))


def level(pct: int) -> str:
    return "critical" if pct >= CRITICAL_PCT else "warn" if pct >= WARN_PCT else "ok"


def size(path: Path) -> int:
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    return st.st_size


def database_sizes(data_root: Path) -> dict:
    return {name: {"bytes": size(data_root / below), "wal_bytes": size(data_root / (below + "-wal"))}
            for name, below in DATABASES.items()}


def docker_logs(docker_root: Path) -> dict:
    """Bytes of the json-file logs per container (rotated files included)."""
    out: dict[str, int] = {}
    for folder in sorted(docker_root.glob("containers/*")):
        total = sum(size(p) for p in folder.glob("*-json.log*"))
        name = folder.name[:12]
        with contextlib.suppress(OSError, ValueError, AttributeError):
            name = json.loads((folder / "config.v2.json").read_text(encoding="utf-8"))["Name"].lstrip("/")[:64] or name
        out[name] = out.get(name, 0) + total
    return out


def write_status(path: Path, data: dict) -> None:
    """Temporary file then rename: the gateway owns this directory, so a link planted there is replaced, never followed."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def measure(disk_path: str, data_root: Path, docker_root: Path, now: float) -> dict:
    pct = used_pct(disk_path)
    return {"ts": int(now), "used_pct": pct, "level": level(pct), "databases": database_sizes(data_root),
            "docker_logs": docker_logs(docker_root)}


def summary(m: dict) -> str:
    db = sum(d["bytes"] + d["wal_bytes"] for d in m["databases"].values())
    return f"disk {m['used_pct']}% used, databases {db >> 20} MB, docker logs {sum(m['docker_logs'].values()) >> 20} MB"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Disk guard of the brain.")
    p.add_argument("--disk-path", default="/")
    p.add_argument("--data-root", type=Path, default=Path("/var/lib/edge-agent"))
    p.add_argument("--docker-root", type=Path, default=Path("/var/lib/docker"))
    p.add_argument("--print", action="store_true", help="print the figures; write nothing")
    a = p.parse_args(argv)
    m = measure(a.disk_path, a.data_root, a.docker_root, time.time())
    priority = {"ok": 6, "warn": 4, "critical": 2}[m["level"]]
    prefix = f"<{priority}>" if os.environ.get("JOURNAL_STREAM") else ""
    print(f"{prefix}edge-disk-guard: {m['level']}: {summary(m)}", flush=True)
    if a.print:
        print(json.dumps(m, indent=1, sort_keys=True))
        return 0
    gw = a.data_root / "gateway"
    if not gw.is_dir() or gw.is_symlink():
        print(f"edge-disk-guard: FAILED: {gw} is not a directory", file=sys.stderr)
        return 1
    try:
        write_status(gw / STATUS_NAME, m)
    except OSError as e:                         # a full disk lands here: the journal line above still says why
        print(f"edge-disk-guard: FAILED: cannot write the status ({type(e).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
