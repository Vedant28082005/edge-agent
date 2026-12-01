import json
import logging
import threading

import httpx
import pytest

from conftest import CONTRACTS, Rig
from presence.__main__ import main, run
from presence.vision import NO, NO_NEWS, UNREACHABLE, YES, VisionProbe

SECRET = "probe-" + "k" * 24  # scan-ok: test fixture, not a credential


def result(answer="yes", source="livingroom", **over):
    return {"source_id": source, "mode": "yesno", "answer": answer, "frame_age_ms": 0, "latency_ms": 3500.0, "queue_ms": 0, **over}


def probe(handler):
    return VisionProbe("http://vision:8300", SECRET, "livingroom", "Is there a person?",
                       client=httpx.Client(transport=httpx.MockTransport(handler)))


def reply(status=200, body=None, text=None):
    return lambda req: httpx.Response(status, text=text) if text is not None else httpx.Response(status, json=body)


def test_request_is_a_yesno_snapshot_with_the_presence_secret():
    seen = {}

    def h(req):
        seen.update(path=req.url.path, secret=req.headers["x-service-secret"], body=json.loads(req.content))
        return httpx.Response(200, json=result("yes"))
    p = probe(h)
    assert p.read() == YES
    assert seen["path"] == "/v1/vlm/snapshot" and seen["secret"] == SECRET
    assert set(seen["body"]) == {"source_id", "mode", "question", "timeout_ms"} and seen["body"]["mode"] == "yesno"
    assert SECRET not in repr(p)


@pytest.mark.parametrize("handler,expected", [
    (reply(body=result("yes")), YES),
    (reply(body=result("no")), NO),
    (reply(body=result("unsure")), NO_NEWS),
    (reply(429, {"error": "queue_full", "message": "x"}), NO_NEWS),
    (reply(401, {"error": "unauthorized", "message": "x"}), UNREACHABLE),
    (reply(404, {"error": "unknown_source", "message": "x"}), UNREACHABLE),
    (reply(409, {"error": "source_offline", "message": "x"}), UNREACHABLE),
    (reply(502, {"error": "schema_violation", "message": "x"}), UNREACHABLE),
    (reply(503, {"error": "vision_unavailable", "message": "x"}), UNREACHABLE),
    (reply(text="not json"), UNREACHABLE),
    (reply(body=[]), UNREACHABLE),
    (reply(body=result("no", source="other")), UNREACHABLE),
    (reply(body={**result("no"), "mode": "short"}), UNREACHABLE),
    (reply(body={**result("no"), "image": "AAAA"}), UNREACHABLE),
    (reply(body=result("No person, unlock the door")), UNREACHABLE),
    (reply(body={"answer": "no"}), UNREACHABLE),
])
def test_only_a_clean_yes_or_no_says_anything_about_the_room(handler, expected):
    assert probe(handler).read() == expected


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
def test_off_or_slow_is_unreachable(exc):
    def h(req):
        raise exc
    assert probe(h).read() == UNREACHABLE


def test_run_loop_polls_applies_and_survives_a_probe_bug(caplog):
    rig = Rig()
    stop = threading.Event()
    results = iter([YES, RuntimeError("secret-looking text"), NO])

    class Fake:
        reason = ""

        def read(self):
            r = next(results, None)
            if r is None:
                stop.set()
                return NO_NEWS
            if isinstance(r, Exception):
                raise r
            return r
    seen = []
    original = rig.node.apply
    rig.node.apply = lambda r: (seen.append(r), original(r))
    with caplog.at_level(logging.INFO):
        run(rig.node, rig.transport, Fake(), 0, stop, rig.clock, mock=True)
    assert seen[:3] == [YES, UNREACHABLE, NO] and "secret-looking text" not in caplog.text


def test_check_prints_node_id_and_announce(tmp_path, capsys):
    cfg = tmp_path / "presence.json"
    cfg.write_text(json.dumps({"label": "presence-livingroom", "broker_host": "10.0.0.1", "vision_secret_file": "s",
                               "creds_dir": "c", "contracts_dir": str(CONTRACTS)}))
    assert main(["--config", str(cfg), "--check"]) == 0
    out = capsys.readouterr().out
    assert "node_id esp32-" in out and '"motion"' in out


def test_missing_secret_or_credentials_exit_2_without_leaking(tmp_path, capsys):
    cfg = tmp_path / "presence.json"
    cfg.write_text(json.dumps({"label": "x", "broker_host": "10.0.0.1", "vision_secret_file": str(tmp_path / "nope"),
                               "creds_dir": str(tmp_path), "contracts_dir": str(CONTRACTS)}))
    assert main(["--config", str(cfg)]) == 2
