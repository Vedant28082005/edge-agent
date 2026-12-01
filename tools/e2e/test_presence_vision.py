"""The camera-free demo end to end: the presence node (in-memory broker) against the REAL vision-node process (mock model,
real folder source, real per-caller secrets). Swapping the photo flips presence; no photo or no node means "unknown".

    .venv\Scripts\python.exe -m pytest tools/e2e/test_presence_vision.py

The mock model answers yes or no from a hash of the image bytes, so two photos are picked that give each answer."""
from __future__ import annotations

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
sys.path.insert(0, str(ROOT / "services" / "presence-node"))

from presence.engine import PREFIX, MemoryBus, MemoryTransport, Validator  # noqa: E402
from presence.node import PresenceNode  # noqa: E402
from presence.vision import NO, UNREACHABLE, YES, VisionProbe  # noqa: E402
from simesp32.clock import ManualClock  # noqa: E402

AGENT_KEY = "e2e-agent-" + "a" * 24  # scan-ok: test fixture, not a credential
PRESENCE_KEY = "e2e-presence-" + "p" * 24  # scan-ok: test fixture, not a credential
NODE = "esp32-0123456789ab"


def photo(want_yes: bool) -> bytes:
    for i in range(256):
        b = io.BytesIO()
        Image.new("RGB", (64, 48), (i, 90, 120)).save(b, "PNG")
        if (hashlib.sha256(b.getvalue()).digest()[0] % 2 == 0) == want_yes:
            return b.getvalue()
    raise AssertionError("no suitable image")


@pytest.fixture
def vision(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    folder = tmp_path / "livingroom"
    folder.mkdir()
    (tmp_path / "agent.sha256").write_text(hashlib.sha256(AGENT_KEY.encode()).hexdigest())
    (tmp_path / "presence.sha256").write_text(hashlib.sha256(PRESENCE_KEY.encode()).hexdigest())
    cfg = {"node": "vlmpi", "http": {"host": "127.0.0.1", "port": port}, "contracts_dir": str(ROOT / "contracts"),
           "auth": {"verifier_file": str(tmp_path / "agent.sha256"), "snapshot_verifier_file": str(tmp_path / "presence.sha256")},
           "whisper": {"enabled": False}, "yolo": {"enabled": False},
           "sources": {"livingroom": {"kind": "folder", "path": str(folder)}}}
    (tmp_path / "node.json").write_text(json.dumps(cfg))
    svc = ROOT / "services" / "vision-node"
    proc = subprocess.Popen([sys.executable, "-m", "vision_node", "--mock", "--config", str(tmp_path / "node.json")], cwd=svc,
                            env={**os.environ, "PYTHONPATH": str(svc)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
    yield {"url": url, "folder": folder, "proc": proc}
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=10)


def test_swapping_the_photo_flips_presence_and_trouble_means_unknown(vision):
    clock = ManualClock()
    bus = MemoryBus()
    node = PresenceNode(NODE, 45, 105, MemoryTransport(NODE, bus, clock, f"{PREFIX}{NODE}/status"),
                        Validator(ROOT / "contracts"), clock)
    node.t.start()
    probe = VisionProbe(vision["url"], PRESENCE_KEY, "livingroom", "Is there a person visible?", 10.0)
    frame = vision["folder"] / "frame.png"

    def poll():
        time.sleep(1.1)                                   # the node allows 1 snapshot per source per second
        result = probe.read()
        node.apply(result)
        return result

    def last(suffix):
        raw = bus.raw(suffix)
        return raw[-1] if raw else None

    frame.write_bytes(photo(True))
    assert poll() == YES and last("status") == b"online" and json.loads(last("state"))["endpoints"]["presence"]["motion"] is True
    frame.write_bytes(photo(False))                       # swap the photo: presence flips
    assert poll() == NO and json.loads(last("state"))["endpoints"]["presence"]["motion"] is False
    states = len(bus.raw("state"))
    frame.unlink()                                        # no frame: unknown, not empty
    assert poll() == UNREACHABLE and last("status") == b"offline" and len(bus.raw("state")) == states
    frame.write_bytes(photo(True))
    assert poll() == YES and last("status") == b"online"
    vision["proc"].terminate()
    vision["proc"].wait(timeout=10)
    states = len(bus.raw("state"))
    assert poll() == UNREACHABLE and last("status") == b"offline" and len(bus.raw("state")) == states
    probe.close()


def test_the_presence_key_cannot_do_anything_else(vision):
    (vision["folder"] / "frame.png").write_bytes(photo(True))
    probe = VisionProbe(vision["url"], AGENT_KEY[:-1] + "x", "livingroom", "q?", 10.0)
    assert probe.read() == UNREACHABLE and probe.reason == "http_401"
    req = urllib.request.Request(vision["url"] + "/v1/vlm/snapshot", method="POST",
                                 data=json.dumps({"source_id": "livingroom", "mode": "short", "question": "What do you see?"}).encode(),
                                 headers={"Content-Type": "application/json", "X-Service-Secret": PRESENCE_KEY})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 401
