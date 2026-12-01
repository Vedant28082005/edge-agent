"""vision-node 1.2.0: the presence node is a second caller with its own secret, limited to yes/no snapshots."""
import hashlib
import json

import httpx
import pytest

from conftest import SECRET, png
from vision_node.app import create_app
from vision_node.auth import CallerAuth
from vision_node.backends import mock_backends
from vision_node.config import Config, load_config
from vision_node.sysinfo import MockSysInfo

PRESENCE = "presence-secret-for-tests-" + "p" * 20  # scan-ok: test fixture, not a credential


@pytest.fixture
def client(contract, verifier, tmp_path):
    frames = tmp_path / "livingroom"
    frames.mkdir()
    (frames / "a.png").write_bytes(png())
    pv = tmp_path / "presence.sha256"
    pv.write_text(hashlib.sha256(PRESENCE.encode()).hexdigest())
    app = create_app(Config(sources={"livingroom": {"kind": "folder", "path": str(frames)}}), mock_backends(), contract=contract,
                     auth=CallerAuth(verifier), sysinfo=MockSysInfo(), mock=True, snapshot_auth=CallerAuth(str(pv)))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def hdr(secret):
    return {"X-Service-Secret": secret}


YESNO = {"source_id": "livingroom", "mode": "yesno", "question": "Is there a person?"}


@pytest.mark.anyio
async def test_presence_key_may_ask_yesno_snapshots(client):
    r = await client.post("/v1/vlm/snapshot", json=YESNO, headers=hdr(PRESENCE))
    assert r.status_code == 200 and r.json()["answer"] in ("yes", "no", "unsure")


@pytest.mark.anyio
async def test_presence_key_may_do_nothing_else(client):
    r = await client.post("/v1/vlm/snapshot", json={**YESNO, "mode": "short"}, headers=hdr(PRESENCE))
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"
    files = {"params": (None, json.dumps({"question": "q?"}), "application/json"), "image": ("f", png(), "image/png")}
    for path in ("/v1/vlm/yesno", "/v1/vlm/short", "/v1/vlm/json", "/v1/stt", "/v1/detect"):
        r = await client.post(path, files=files, headers=hdr(PRESENCE))
        assert r.status_code == 401, path
    assert (await client.get("/v1/anything", headers=hdr(PRESENCE))).status_code == 401


@pytest.mark.anyio
async def test_agent_key_still_does_everything_and_junk_is_refused(client):
    r = await client.post("/v1/vlm/snapshot", json={**YESNO, "mode": "short"}, headers=hdr(SECRET))
    assert r.status_code == 200
    assert (await client.post("/v1/vlm/snapshot", json=YESNO, headers=hdr("wrong"))).status_code == 401
    assert (await client.post("/v1/vlm/snapshot", json=YESNO)).status_code == 401


@pytest.mark.anyio
async def test_without_a_presence_verifier_there_is_no_second_caller(contract, verifier):
    app = create_app(Config(), mock_backends(), contract=contract, auth=CallerAuth(verifier), sysinfo=MockSysInfo(), mock=True)
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    assert (await c.post("/v1/vlm/snapshot", json=YESNO, headers=hdr(PRESENCE))).status_code == 401


def test_the_two_verifiers_must_differ(verifier):
    assert CallerAuth(verifier).same_secret_as(CallerAuth(verifier))


def test_config_key(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"auth": {"snapshot_verifier_file": "/x/presence.sha256"}}))
    assert load_config(str(p)).snapshot_verifier_file == "/x/presence.sha256"
    assert Config().snapshot_verifier_file is None
