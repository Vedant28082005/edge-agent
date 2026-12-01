"""vision-node 2.1.0: the gateway is a third caller with its own secret, limited to speech to text."""
import hashlib
import json

import httpx
import pytest

from conftest import SECRET, png, wav
from vision_node.app import create_app
from vision_node.auth import CallerAuth
from vision_node.backends import mock_backends
from vision_node.config import Config, load_config
from vision_node.sysinfo import MockSysInfo

GATEWAY = "gateway-secret-for-tests-" + "g" * 20  # scan-ok: test fixture, not a credential


def make(contract, verifier, tmp_path, with_gateway=True):
    gv = tmp_path / "gateway.sha256"
    gv.write_text(hashlib.sha256(GATEWAY.encode()).hexdigest())
    app = create_app(Config(), mock_backends(), contract=contract, auth=CallerAuth(verifier), sysinfo=MockSysInfo(), mock=True,
                     stt_auth=CallerAuth(str(gv)) if with_gateway else None)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def stt(client, secret):
    files = {"params": (None, "{}", "application/json"), "audio": ("a", wav(), "audio/wav")}
    return client.post("/v1/stt", files=files, headers={"X-Service-Secret": secret})


@pytest.mark.anyio
async def test_gateway_key_may_transcribe_and_the_agent_still_can(contract, verifier, tmp_path):
    c = make(contract, verifier, tmp_path)
    r = await stt(c, GATEWAY)
    assert r.status_code == 200 and not list(contract.validator("SttResult").iter_errors(r.json()))
    assert (await stt(c, SECRET)).status_code == 200


@pytest.mark.anyio
async def test_gateway_key_may_do_nothing_else(contract, verifier, tmp_path):
    c = make(contract, verifier, tmp_path)
    h = {"X-Service-Secret": GATEWAY}
    files = {"params": (None, json.dumps({"question": "q?"}), "application/json"), "image": ("f", png(), "image/png")}
    for path in ("/v1/vlm/yesno", "/v1/vlm/short", "/v1/vlm/json"):
        assert (await c.post(path, files=files, headers=h)).status_code == 401, path
    r = await c.post("/v1/vlm/snapshot", json={"source_id": "livingroom", "mode": "yesno", "question": "q?"}, headers=h)
    assert r.status_code == 401


@pytest.mark.anyio
async def test_without_the_verifier_there_is_no_gateway_caller(contract, verifier, tmp_path):
    assert (await stt(make(contract, verifier, tmp_path, with_gateway=False), GATEWAY)).status_code == 401


def test_config_key(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"auth": {"stt_verifier_file": "/x/gateway.sha256"}}))
    assert load_config(str(p)).stt_verifier_file == "/x/gateway.sha256" and Config().stt_verifier_file is None
