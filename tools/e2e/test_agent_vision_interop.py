"""Interop: the agent's real VisionNodeClient against the REAL vision-node process (mock models, real HTTP socket, real
X-Service-Secret check, VLM-only config like the vlmpi). Proves the wire format, the health shape of a VLM-only node, and that
off / unauthorised / unavailable nodes degrade to a fast, fixed-reason BackendAnswer instead of hanging.

    .venv\\Scripts\\python.exe -m pytest tools/e2e/test_agent_vision_interop.py

The two services never import each other: the node runs as a subprocess, the agent package is imported only here.
Latency/slow/busy behaviour against scripted nodes is covered by services/agent/tests/test_sched_nodes.py."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "agent"))

from agent.sched import nodes as N  # noqa: E402
from agent.sched.config import normalise_nodes  # noqa: E402
from agent.sched.images import NodeImage, SnapshotRef  # noqa: E402
from agent.scope import UNRESTRICTED  # noqa: E402

SECRET = "interop-" + "k" * 24  # scan-ok: test fixture, not a credential


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def png() -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (320, 240), (90, 120, 150)).save(b, "PNG")
    return b.getvalue()


@pytest.fixture
def node(tmp_path):
    port = free_port()
    frames = tmp_path / "frames" / "livingroom"
    frames.mkdir(parents=True)
    (frames / "1-empty.png").write_bytes(png())
    (frames / "2-person.png").write_bytes(png())
    (tmp_path / "frames" / "empty").mkdir()
    (tmp_path / "agent.sha256").write_text(hashlib.sha256(SECRET.encode()).hexdigest())
    (tmp_path / "secret").write_text(SECRET + "\n")                     # the agent strips the newline
    cfg = {"node": "vlmpi", "http": {"host": "127.0.0.1", "port": port},
           "auth": {"verifier_file": str(tmp_path / "agent.sha256")}, "contracts_dir": str(ROOT / "contracts"),
           "whisper": {"enabled": False}, "yolo": {"enabled": False}, "limits": {"vlm_max_side": 224},
           "sources": {"livingroom": {"kind": "folder", "path": str(frames)},
                       "empty": {"kind": "folder", "path": str(tmp_path / "frames" / "empty")}}}
    (tmp_path / "node.json").write_text(json.dumps(cfg))
    svc = ROOT / "services" / "vision-node"
    proc = subprocess.Popen([sys.executable, "-m", "vision_node", "--mock", "--config", str(tmp_path / "node.json")],
                            cwd=svc, env={**os.environ, "PYTHONPATH": str(svc)},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/health", timeout=1).read()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("vision-node did not start")
    yield {"url": url, "secret_file": str(tmp_path / "secret"), "proc": proc}
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)


def client(node, secret=None, timeout_s=5.0):
    cfg = normalise_nodes({"vision": {"enabled": True, "base_url": node["url"], "secret_file": node["secret_file"],
                                      "timeout_s": timeout_s, "snapshot_sources": [{"source_id": "livingroom", "room": "Living room"}]}})
    if secret is None:
        (c,) = N.build_backends(cfg)
        return c
    return N.VisionNodeClient(node["url"], secret, timeout_s)


IMG = NodeImage("img_01", "image/png", png())


def test_vlm_only_node_is_healthy_for_the_agent(node):
    async def go():
        c = client(node)
        try:
            return await c.health()
        finally:
            await c.aclose()
    ok, mem = asyncio.run(go())
    assert ok is True and mem > 400


def test_yesno_short_json_roundtrip(node):
    async def go():
        c = client(node)
        try:
            return [await c.answer(s, "is there a person in the room?", [IMG]) for s in ("vlm_yesno", "vlm_short", "vlm_json")]
        finally:
            await c.aclose()
    for a in asyncio.run(go()):
        assert a.ok and a.text and not a.busy, a.reason


def test_disabled_yolo_fallback_fails_fast_with_a_fixed_reason(node):
    async def go():
        c = client(node)
        try:
            return await c.answer("yolo_pi", "is anyone there?", [IMG])
        finally:
            await c.aclose()
    t0 = time.monotonic()
    a = asyncio.run(go())
    assert not a.ok and a.reason == "vision_unavailable" and time.monotonic() - t0 < 3


def test_wrong_secret_is_unauthorized_not_a_hang(node):
    async def go():
        c = client(node, secret="wrong-" + "x" * 16)  # scan-ok: test fixture
        try:
            return await c.answer("vlm_yesno", "q?", [IMG])
        finally:
            await c.aclose()
    t0 = time.monotonic()
    a = asyncio.run(go())
    assert not a.ok and a.reason == "unauthorized" and time.monotonic() - t0 < 3


def test_node_off_is_reported_as_unreachable_not_as_a_timeout(node):
    node["proc"].terminate()
    node["proc"].wait(timeout=10)

    async def go():
        c = client(node, timeout_s=20.0)
        try:
            return await c.answer("vlm_yesno", "is anyone there?", [IMG]), await c.health()
        finally:
            await c.aclose()
    t0 = time.monotonic()
    a, (ok, _) = asyncio.run(go())
    assert not a.ok and a.reason == "unreachable" and ok is False
    assert time.monotonic() - t0 < 15          # well under the 20 s call timeout (a refused connect on Windows takes ~2 s each)


def test_snapshot_roundtrip_against_the_real_node(node):
    """vision-node 1.1.0: the agent names a source, the node reads its own folder, the answer carries no frame."""
    async def go():
        c = client(node)
        try:
            health = await c.health()
            ref = c.snapshot_source("member", UNRESTRICTED, "what do you see in the living room?")
            yn = await c.answer("vlm_yesno", "is anyone in the living room?", [ref])
            await asyncio.sleep(1.1)                                    # the node allows 1 snapshot per source per second
            sh = await c.answer("vlm_short", "what do you see in the living room?", [ref])
            busy = await c.answer("vlm_yesno", "is anyone in the living room?", [ref])      # inside the rate-limit second
            return health, ref, yn, sh, busy, c.contract_version
        finally:
            await c.aclose()
    health, ref, yn, sh, busy, version = asyncio.run(go())
    assert health[0] and version == (1, 2, 0) and ref == SnapshotRef("livingroom")
    assert yn.ok and yn.text in ("Yes.", "No.", "I'm not sure.")
    assert sh.ok and sh.text.startswith("The camera view (unverified description): ")
    assert not busy.ok and busy.busy and busy.reason == "queue_full"          # neutral: rate limit is not a node failure


def test_offline_snapshot_source_is_neutral(node):
    """The node owns a source called "empty" whose folder has no frames: 409 source_offline, a neutral busy answer."""
    async def go():
        c = N.VisionNodeClient(node["url"], SECRET, 5.0, snapshot_sources=[{"source_id": "empty", "room": "Empty"}])
        try:
            return await c.answer("vlm_yesno", "is anyone in the empty room?", [SnapshotRef("empty")])
        finally:
            await c.aclose()
    a = asyncio.run(go())
    assert not a.ok and a.busy and a.reason == "source_offline"
