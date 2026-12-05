"""The disk guard against a temporary tree, and the install scripts' dry runs (they need a POSIX sh: Git Bash on the PC)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parents[1]
TOOLS = OPS.parent
sys.path.insert(0, str(OPS / "brain"))
sys.path.insert(0, str(OPS.parent))

import disk_guard as dg  # noqa: E402

Usage = namedtuple("Usage", "total used free")
SH = shutil.which("sh")
SCRIPTS = [OPS / "brain" / "install.sh", OPS / "vlmpi" / "install.sh", TOOLS / "backup" / "install.sh"]


def tree(tmp_path: Path):
    data, docker = tmp_path / "data", tmp_path / "docker"
    for below, n in (("agent/agent.sqlite", 100), ("agent/agent.sqlite-wal", 7), ("device-hub/device-hub.sqlite", 50),
                     ("gateway/gateway.db", 20)):
        (data / below).parent.mkdir(parents=True, exist_ok=True)
        (data / below).write_bytes(b"x" * n)
    box = docker / "containers" / ("a" * 64)
    box.mkdir(parents=True)
    (box / "config.v2.json").write_text(json.dumps({"Name": "/deploy-agent-1", "Config": {"Env": ["unused"]}}))
    (box / f"{'a' * 64}-json.log").write_bytes(b"l" * 30)
    (box / f"{'a' * 64}-json.log.1").write_bytes(b"l" * 12)
    return data, docker


@pytest.mark.parametrize("used,free,pct,level", [
    (50, 50, 50, "ok"), (79, 21, 79, "ok"), (80, 20, 80, "warn"), (899, 101, 90, "critical"), (95, 5, 95, "critical")])
def test_percent_is_dfs_and_the_levels(monkeypatch, used, free, pct, level):
    monkeypatch.setattr(dg.shutil, "disk_usage", lambda _p: Usage(used + free + 5, used, free))    # 5 = root's reserve
    assert dg.used_pct("/") == pct and dg.level(pct) == level


def test_status_file_has_sizes(tmp_path, monkeypatch, capsys):
    data, docker = tree(tmp_path)
    monkeypatch.setattr(dg.shutil, "disk_usage", lambda _p: Usage(100, 85, 15))
    assert dg.main(["--data-root", str(data), "--docker-root", str(docker)]) == 0
    got = json.loads((data / "gateway" / dg.STATUS_NAME).read_text())
    assert got["used_pct"] == 85 and got["level"] == "warn" and got["ts"] > 0
    assert got["databases"]["agent"] == {"bytes": 100, "wal_bytes": 7}
    assert got["docker_logs"] == {"deploy-agent-1": 42}
    assert "warn: disk 85% used" in capsys.readouterr().out


def test_print_writes_nothing(tmp_path, capsys):
    data, docker = tree(tmp_path)
    assert dg.main(["--data-root", str(data), "--docker-root", str(docker), "--print"]) == 0
    assert not (data / "gateway" / dg.STATUS_NAME).exists()
    assert '"used_pct"' in capsys.readouterr().out


def test_missing_gateway_directory_is_an_error(tmp_path):
    assert dg.main(["--data-root", str(tmp_path / "none"), "--docker-root", str(tmp_path)]) == 1


@pytest.mark.skipif(SH is None, reason="needs sh")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.parent.name)
def test_install_scripts_dry_run_changes_nothing(script):
    env_user = {"SUDO_USER": "someone"}
    import os
    r = subprocess.run([SH, script.as_posix(), "--dry-run"], capture_output=True, text=True, env={**os.environ, **env_user}, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "dry run: nothing changed" in r.stdout and "would run: systemctl" in r.stdout


@pytest.mark.skipif(SH is None, reason="needs sh")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.parent.name)
def test_install_scripts_refuse_an_unknown_argument(script):
    assert subprocess.run([SH, script.as_posix(), "--yes"], capture_output=True, timeout=60).returncode == 2


@pytest.mark.parametrize("name,refused", [
    ("edge-20261205-032000.tar.gz", True), ("some/dir/edge-20261205-032000.tar.gz.sha256", True),
    ("edge-backups/anything.txt", True), ("docs/edge-agent.md", False), ("tools/backup/edge_backup.py", False)])
def test_a_pulled_backup_can_never_be_committed(name, refused):
    import secret_scan
    assert bool(secret_scan.BAD_NAME.search(name)) is refused
    git = shutil.which("git")
    if refused and git:
        assert subprocess.run([git, "-C", str(TOOLS.parent), "check-ignore", "-q", "--no-index", name], timeout=60).returncode == 0
