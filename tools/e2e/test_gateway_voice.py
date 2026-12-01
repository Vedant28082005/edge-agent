"""Dashboard voice end to end: the gateway's real POST /voice (mock hub and agent) calls the REAL vision-node process
(mock speech model) with the gateway's own key. Proves the multipart shape passes the node's strict parser and that the key
is accepted for speech and for nothing else.

    .venv/Scripts/python.exe -m pytest tools/e2e/test_gateway_voice.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "gateway"))

from gateway.app import create_public_app  # noqa: E402
from gateway.mock import build_mock  # noqa: E402
from gateway.upstream import JsonClient  # noqa: E402

AGENT_KEY = "e2e-agent-" + "a" * 24  # scan-ok: test fixture, not a credential
GATEWAY_KEY = "e2e-gateway-" + "g" * 24  # scan-ok: test fixture, not a credential


def clip(seconds: float = 1.0) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x10\x00" * int(16000 * seconds))
    return b.getvalue()


@pytest.fixture
def node(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "agent.sha256").write_text(hashlib.sha256(AGENT_KEY.encode()).hexdigest())
    (tmp_path / "gateway.sha256").write_text(hashlib.sha256(GATEWAY_KEY.encode()).hexdigest())
    cfg = {"node": "vlmpi", "http": {"host": "127.0.0.1", "port": port}, "contracts_dir": str(ROOT / "contracts"),
           "auth": {"verifier_file": str(tmp_path / "agent.sha256"), "stt_verifier_file": str(tmp_path / "gateway.sha256")}}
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
    yield url
    proc.terminate()
    proc.wait(timeout=10)


def test_voice_reaches_the_real_node_and_returns_a_transcript(node):
    m = build_mock()
    m.ctx.vision = JsonClient("vision-node", node, 20.0)              # the real process instead of the in-process fake
    m.ctx.vision_secret = GATEWAY_KEY
    with TestClient(create_public_app(m.ctx)) as pub:
        login = pub.post("/auth/login", json={"username": "member", "password": m.passwords["member"]}).json()
        hdr = {"Authorization": "Bearer " + login["access_token"]}
        r = pub.post("/voice", files={"audio": ("speech.wav", clip(), "audio/wav")}, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json()["text"] == "turn on the kitchen light" and r.json()["audio_ref"]
        r = pub.post("/voice", files={"audio": ("long.wav", clip(61), "audio/wav")}, headers=hdr)      # node limit: 60 s
        assert r.status_code == 415 and r.json()["error"] == "unsupported_media_type", r.text
        m.ctx.vision_secret = "wrong-" + "x" * 24  # scan-ok: test fixture
        r = pub.post("/voice", files={"audio": ("speech.wav", clip(), "audio/wav")}, headers=hdr)
        assert r.status_code == 502 and r.json()["error"] == "vision_unavailable"


def test_gateway_key_is_good_for_speech_only(node):
    req = urllib.request.Request(node + "/v1/vlm/snapshot", method="POST",
                                 data=json.dumps({"source_id": "livingroom", "mode": "yesno", "question": "q?"}).encode(),
                                 headers={"Content-Type": "application/json", "X-Service-Secret": GATEWAY_KEY})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 401
