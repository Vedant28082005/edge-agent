"""edge_backup.py against a fake brain in a temporary directory. No network, no root."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import edge_backup as eb  # noqa: E402

MARK = "do-not-print-this-value"                 # scan-ok: test data, stands for any file content
DAY = 86400
T0 = 1_800_000_000


class Brain:
    def __init__(self, root: Path) -> None:
        self.data, self.etc, self.dest = root / "data", root / "etc", root / "backups"
        self.live: list[sqlite3.Connection] = []
        for below in eb.DATABASES.values():
            p = self.data / below
            p.parent.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(p, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA wal_autocheckpoint=0")        # the rows stay in the -wal file: a plain copy would miss them
            c.execute("CREATE TABLE things(id INTEGER PRIMARY KEY, v TEXT)")
            c.executemany("INSERT INTO things(v) VALUES(?)", [(MARK,)] * 25)
            self.live.append(c)
        for rel, text in {
            "config/gateway.json": '{"data_dir": "/var/lib/edge-agent"}', "config/agent.json": "{}",
            "mosquitto/certs/ca.crt": "CA", "mosquitto/certs/server.crt": "CRT", "mosquitto/certs/server.key": MARK,
            "mosquitto/data/dynamic-security.json": '{"clients": []}', "secrets/gateway.secret": MARK,
        }.items():
            p = self.etc / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        (self.data / "gateway" / "jwt.key").write_text(MARK)
        (self.data / "gateway" / "wifi.key").write_text(MARK)

    def args(self, *cmd: str) -> list[str]:
        return ["--data-root", str(self.data), "--etc", str(self.etc), "--dest", str(self.dest), *cmd]

    def close(self) -> None:
        for c in self.live:
            c.close()


@pytest.fixture
def brain(tmp_path):
    b = Brain(tmp_path)
    yield b
    b.close()


def names(path: Path) -> list[str]:
    with tarfile.open(path) as t:
        return sorted(t.getnames())


def test_backup_contains_what_a_restore_needs_and_no_secret(brain):
    assert eb.main(brain.args("backup")) == 0
    [archive] = eb.archives(brain.dest)
    got = names(archive)
    assert got == sorted([
        "manifest.json", "db/agent.sqlite", "db/device-hub.sqlite", "db/gateway.db", "config/agent.json", "config/gateway.json",
        "mosquitto/certs/ca.crt", "mosquitto/certs/server.crt", "mosquitto/certs/server.key", "mosquitto/data/dynamic-security.json"])
    assert not any("secret" in n or n.endswith(("jwt.key", "wifi.key")) for n in got)


def test_rows_still_in_the_wal_are_in_the_copy(brain):
    assert eb.main(brain.args("backup")) == 0
    [archive] = eb.archives(brain.dest)
    with tarfile.open(archive) as t:
        manifest = json.load(t.extractfile("manifest.json"))
    for name in eb.DATABASES:
        assert manifest["files"][f"db/{name}"]["rows"] == {"things": 25}


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_files_are_private(brain):
    assert eb.main(brain.args("backup")) == 0
    [archive] = eb.archives(brain.dest)
    assert archive.stat().st_mode & 0o777 == 0o600
    assert brain.dest.stat().st_mode & 0o777 == 0o700
    assert (brain.data / "gateway" / eb.STATUS_NAME).stat().st_mode & 0o777 == 0o644


def test_run_backs_up_tests_once_a_week_and_tells_the_gateway(brain, monkeypatch, capsys):
    clock = [float(T0)]
    monkeypatch.setattr(eb.time, "time", lambda: clock[0])
    calls = []
    real = eb.restore_test
    monkeypatch.setattr(eb, "restore_test", lambda *a: calls.append(1) or real(*a))
    for _ in range(9):
        assert eb.main(brain.args("run")) == 0
        clock[0] += DAY
    assert len(calls) == 2                                   # day 0 and day 7
    status = json.loads((brain.data / "gateway" / eb.STATUS_NAME).read_text())
    assert status["last_ok"] is True and status["last_ok_ts"] == T0 + 8 * DAY and status["restore_test_ok"] is True
    assert len(eb.archives(brain.dest)) == eb.KEEP_DAYS
    out = capsys.readouterr()
    assert MARK not in out.out + out.err


def test_retention_keeps_the_newest_of_each_day(brain, monkeypatch):
    clock = [float(T0 - T0 % DAY)]
    monkeypatch.setattr(eb.time, "time", lambda: clock[0])
    for day in range(10):
        for hour in (1, 5):
            clock[0] = T0 - T0 % DAY + day * DAY + hour * 3600
            assert eb.main(brain.args("backup")) == 0
    kept = [p.name for p in eb.archives(brain.dest)]
    assert len(kept) == 7 and len({n[5:13] for n in kept}) == 7 and all(n[14:16] == "05" for n in kept)


def test_a_missing_database_fails_and_keeps_the_old_backups(brain, monkeypatch, capsys):
    clock = [float(T0)]
    monkeypatch.setattr(eb.time, "time", lambda: clock[0])
    assert eb.main(brain.args("backup")) == 0
    brain.close()
    (brain.data / eb.DATABASES["agent.sqlite"]).unlink()
    clock[0] += DAY
    assert eb.main(brain.args("run")) == 1
    assert "FAILED: missing or not a regular file" in capsys.readouterr().err
    assert len(eb.archives(brain.dest)) == 1
    status = json.loads((brain.data / "gateway" / eb.STATUS_NAME).read_text())
    assert status["last_ok"] is False and status["last_ok_ts"] == T0      # the age shown keeps counting from the good one
    assert not (brain.data / eb.DATABASES["agent.sqlite"]).exists()       # never creates a database
    assert not list(brain.dest.glob(".work-*")) and not list(brain.dest.glob(".partial-*"))


def test_pruned_history_does_not_fail_the_restore_test(brain, monkeypatch):
    """The agent deletes rows older than 30 days. A backup is checked against its own manifest, never against the live count."""
    clock = [float(T0)]
    monkeypatch.setattr(eb.time, "time", lambda: clock[0])
    assert eb.main(brain.args("backup")) == 0
    for c in brain.live:
        c.execute("DELETE FROM things WHERE id > 5")
    assert eb.main(brain.args("restore-test")) == 0              # the older backup, with more rows than live
    clock[0] += 8 * DAY
    assert eb.main(brain.args("run")) == 0                       # a newer one with fewer rows than the one before
    with tarfile.open(eb.archives(brain.dest)[0]) as t:
        assert json.load(t.extractfile("manifest.json"))["files"]["db/agent.sqlite"]["rows"] == {"things": 5}


def test_plan_reads_only(brain, capsys):
    assert eb.main(brain.args("plan")) == 0
    out = capsys.readouterr().out
    assert "db/agent.sqlite" not in out and "agent.sqlite" in out and "dynamic-security.json" in out
    assert MARK not in out and "secret" not in out and not brain.dest.exists()
    (brain.etc / "mosquitto" / "certs" / "server.key").unlink()
    assert eb.main(brain.args("plan")) == 1 and not brain.dest.exists()


def test_overlapping_runs_are_refused(brain, capsys):
    eb.private_dir(brain.dest)
    with eb.lock(brain.dest):
        assert eb.main(brain.args("backup")) == 1
    assert "holds the lock" in capsys.readouterr().err
    assert eb.main(brain.args("backup")) == 0


def _rewrite(archive: Path, change) -> None:
    with tarfile.open(archive) as t:
        entries = {m.name: t.extractfile(m).read() for m in t.getmembers()}
    change(entries)
    with tarfile.open(archive, "w:gz") as t:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))


def _wrong_rows(e):
    m = json.loads(e["manifest.json"])
    m["files"]["db/agent.sqlite"]["rows"]["things"] = 26
    e["manifest.json"] = json.dumps(m).encode()


@pytest.mark.parametrize("change,message", [
    (_wrong_rows, "row counts differ"),
    (lambda e: e.__setitem__("db/gateway.db", e["db/gateway.db"][:-1] + b"x"), "checksum mismatch"),
    (lambda e: e.pop("mosquitto/data/dynamic-security.json"), "different files"),
    (lambda e: e.__setitem__("../escape", b"x"), "different files"),
])
def test_restore_test_catches_a_bad_backup(brain, capsys, change, message):
    assert eb.main(brain.args("backup")) == 0
    [archive] = eb.archives(brain.dest)
    _rewrite(archive, change)
    assert eb.main(brain.args("restore-test")) == 1
    assert message in capsys.readouterr().err
    assert json.loads((brain.dest / "state.json").read_text())["restore_test_ok"] is False
    assert not list(brain.dest.glob(".work-*"))


def test_restore_test_rejects_a_truncated_archive(brain, capsys):
    assert eb.main(brain.args("backup")) == 0
    [archive] = eb.archives(brain.dest)
    archive.write_bytes(archive.read_bytes()[:200])
    assert eb.main(brain.args("restore-test")) == 1
    assert "cannot read the archive" in capsys.readouterr().err


def test_export_copies_the_newest_with_a_checksum(brain, tmp_path):
    assert eb.main(brain.args("backup")) == 0
    to = tmp_path / "export"
    assert eb.main(brain.args("export", "--to", str(to))) == 0
    [archive] = eb.archives(brain.dest)
    assert (to / archive.name).read_bytes() == archive.read_bytes()
    assert (to / (archive.name + ".sha256")).read_text().split()[0] == eb.sha256(archive)
