#!/usr/bin/env python3
"""Backups of the brain (pi-brain). Standard library only; runs as root from edge-backup.service.

    edge_backup.py run            daily job: a backup, then a restore test when the last good one is a week old
    edge_backup.py backup         one backup now
    edge_backup.py restore-test   restore the newest backup to a temporary directory and check it
    edge_backup.py list           the kept backups
    edge_backup.py export --to DIR [--owner USER] [--count N]
                                  copy the newest backups where USER can scp them (tools/backup/pull-backups.ps1)
    edge_backup.py plan           dry run: what a backup would read; writes nothing

One backup is one tar.gz holding: a consistent copy of the three SQLite databases (online backup API, never a file copy of
a live database), /etc/edge-agent/config/*.json, the Mosquitto certificates and dynamic-security state, and a manifest with
checksums and row counts. NOT included: /etc/edge-agent/secrets and the gateway's key files (jwt.key, wifi.key).
File contents are never printed.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from pathlib import Path

DATABASES = {                                   # name in the archive -> path below the data root
    "agent.sqlite": "agent/agent.sqlite",
    "device-hub.sqlite": "device-hub/device-hub.sqlite",
    "gateway.db": "gateway/gateway.db",
}
CERTS = ("ca.crt", "server.crt", "server.key")
DYNSEC = "mosquitto/data/dynamic-security.json"          # below the etc root
PREFIX, SUFFIX = "edge-", ".tar.gz"
KEEP_DAYS = 7
TEST_EVERY_S = int(6.5 * 86400)                          # "weekly" from a daily timer with a random delay
STATUS_NAME = "ops-backup.json"                          # read by the gateway (GET /system/health, admin)


class BackupError(Exception):
    pass


# ------------------------------------------------------------------ small helpers
def say(msg: str, level: int = 6) -> None:
    """One journal line; <N> is the syslog priority systemd understands."""
    stream = sys.stderr if level <= 4 else sys.stdout
    print(f"<{level}>edge-backup: {msg}" if os.environ.get("JOURNAL_STREAM") else f"edge-backup: {msg}", file=stream, flush=True)


def _open_new(path: Path, mode: int = 0o600) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.open(path, flags, mode)


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    """A new temporary file next to `path`, then rename: a reader sees the old file or the new one, and a symlink placed at
    `path` is replaced, never followed."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def read_json(path: Path) -> dict:
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def regular_file(path: Path) -> Path:
    if path.is_symlink() or not path.is_file():
        raise BackupError(f"missing or not a regular file: {path}")
    return path


def private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise BackupError(f"{path} is a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


@contextlib.contextmanager
def lock(dest: Path):
    """One run at a time. The lock goes away with the process, so a killed run never blocks the next one."""
    fd = os.open(dest / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            if os.name == "nt":                          # tests on the PC
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BackupError("another edge-backup run holds the lock") from None
        yield
    finally:
        os.close(fd)


# ------------------------------------------------------------------ databases
def snapshot_db(src: Path, dst: Path) -> None:
    """SQLite online backup API. mode=rw never creates a database; as root, SQLite keeps the owner of -wal/-shm files."""
    regular_file(src)
    os.close(_open_new(dst))
    with contextlib.closing(sqlite3.connect(f"{src.resolve().as_uri()}?mode=rw", uri=True, timeout=30)) as a:
        with contextlib.closing(sqlite3.connect(dst)) as b:
            a.backup(b)                                  # all pages in one step: one consistent read transaction
            b.execute("PRAGMA journal_mode=DELETE")      # one self-contained file


def inspect_db(path: Path) -> dict:
    """integrity_check plus the row count of every table."""
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as c:
        result = [r[0] for r in c.execute("PRAGMA integrity_check")]
        if result != ["ok"]:
            raise BackupError(f"integrity_check failed for {path.name}")
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        quoted = {n: '"' + n.replace('"', '""') + '"' for n in names}
        return {n: c.execute(f"SELECT COUNT(*) FROM {quoted[n]}").fetchone()[0] for n in names}


def _copy_json(src: Path, dst: Path, attempts: int = 5) -> None:
    """A JSON file that another process rewrites: copy until what was read parses."""
    for i in range(attempts):
        data = regular_file(src).read_bytes()
        try:
            json.loads(data)
            break
        except ValueError:
            if i == attempts - 1:
                raise BackupError(f"not valid JSON: {src}") from None
            time.sleep(1)
    with os.fdopen(_open_new(dst), "wb") as f:
        f.write(data)


# ------------------------------------------------------------------ backup
def archives(dest: Path) -> list[Path]:
    """Finished backups, newest first (the name is the UTC time)."""
    return sorted((p for p in dest.glob(f"{PREFIX}*{SUFFIX}") if p.is_file() and not p.is_symlink()), key=lambda p: p.name, reverse=True)


def prune(dest: Path, keep_days: int = KEEP_DAYS) -> list[str]:
    """Keep the newest backup of each of the newest `keep_days` days that have one."""
    kept_days: list[str] = []
    removed = []
    for p in archives(dest):
        day = p.name[len(PREFIX):len(PREFIX) + 8]
        if day not in kept_days and len(kept_days) < keep_days:
            kept_days.append(day)
        else:
            p.unlink()
            removed.append(p.name)
    return removed


def _sweep(dest: Path) -> None:
    """Leftovers of a run that was killed (we hold the lock, so nothing is in use)."""
    for p in dest.glob(".work-*"):
        shutil.rmtree(p, ignore_errors=True)
    for p in dest.glob(".partial-*"):
        p.unlink(missing_ok=True)


def _stage(work: Path, data_root: Path, etc: Path) -> dict:
    files: dict[str, dict] = {}
    for sub in ("db", "config", "mosquitto/certs", "mosquitto/data"):
        (work / sub).mkdir(mode=0o700, parents=True, exist_ok=True)

    def add(rel: str, **extra) -> None:
        p = work / rel
        files[rel] = {"sha256": sha256(p), "bytes": p.stat().st_size, **extra}

    for name, below in DATABASES.items():
        rel = f"db/{name}"
        snapshot_db(data_root / below, work / rel)
        add(rel, rows=inspect_db(work / rel))
    configs = sorted((etc / "config").glob("*.json"))
    if not configs:
        raise BackupError(f"no *.json under {etc / 'config'}")
    for src in configs:
        rel = f"config/{src.name}"
        _copy_json(src, work / rel)
        add(rel)
    for name in CERTS:
        rel = f"mosquitto/certs/{name}"
        with os.fdopen(_open_new(work / rel), "wb") as f:
            f.write(regular_file(etc / "mosquitto" / "certs" / name).read_bytes())
        add(rel)
    _copy_json(etc / DYNSEC, work / DYNSEC)
    add(DYNSEC)
    return files


def check_space(dest: Path, data_root: Path) -> None:
    need = 0
    for below in DATABASES.values():
        for suffix in ("", "-wal"):
            with contextlib.suppress(OSError):
                need += (data_root / (below + suffix)).stat().st_size
    need = need * 2 + 50 * 1024 * 1024          # the staged copies, the archive, and a margin
    free = shutil.disk_usage(dest).free
    if free < need:
        raise BackupError(f"not enough free space: {free >> 20} MB free, about {need >> 20} MB needed")


def make_backup(data_root: Path, etc: Path, dest: Path, now: float) -> Path:
    private_dir(dest)
    _sweep(dest)
    check_space(dest, data_root)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
    final = dest / f"{PREFIX}{stamp}{SUFFIX}"
    if final.exists():
        raise BackupError(f"{final.name} already exists")
    work = Path(tempfile.mkdtemp(prefix=".work-", dir=dest))        # inside dest: never world-readable /tmp
    partial = dest / f".partial-{stamp}"
    try:
        files = _stage(work, data_root, etc)
        manifest = json.dumps({"version": 1, "created": int(now), "files": files}, indent=1, sort_keys=True).encode()
        with os.fdopen(_open_new(partial), "wb") as raw:
            with tarfile.open(fileobj=raw, mode="w:gz") as tar:
                info = tarfile.TarInfo("manifest.json")
                info.size, info.mode, info.mtime = len(manifest), 0o600, int(now)
                tar.addfile(info, io.BytesIO(manifest))
                for rel in sorted(files):
                    ti = tar.gettarinfo(str(work / rel), arcname=rel)
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = ""
                    ti.mode = 0o600
                    with open(work / rel, "rb") as f:
                        tar.addfile(ti, f)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(partial, final)
        return final
    finally:
        shutil.rmtree(work, ignore_errors=True)
        partial.unlink(missing_ok=True)


# ------------------------------------------------------------------ restore test
def restore_test(archive: Path, dest: Path) -> dict:
    """Restore into a temporary directory and check every file against the manifest; integrity_check and row counts for
    the databases. Nothing live is read or written."""
    work = Path(tempfile.mkdtemp(prefix=".work-", dir=dest))
    try:
        try:
            with tarfile.open(archive, "r:gz") as tar:
                members = {m.name: m for m in tar.getmembers()}
                if "manifest.json" not in members:
                    raise BackupError("no manifest in the archive")
                manifest = json.loads(tar.extractfile(members["manifest.json"]).read())
                files = manifest.get("files")
                if manifest.get("version") != 1 or not isinstance(files, dict):
                    raise BackupError("unknown manifest")
                if set(members) != set(files) | {"manifest.json"}:
                    raise BackupError("the archive and its manifest list different files")
                for rel in files:
                    parts = rel.split("/")
                    if not members[rel].isfile() or rel.startswith("/") or ".." in parts or "\\" in rel or ":" in rel:
                        raise BackupError("unsafe entry in the archive")
                    target = work.joinpath(*parts)
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tar.extractfile(members[rel]) as src, os.fdopen(_open_new(target), "wb") as out:
                        shutil.copyfileobj(src, out)
        except (tarfile.TarError, OSError, EOFError, ValueError) as e:
            raise BackupError(f"cannot read the archive ({type(e).__name__})") from None
        wanted = {f"db/{n}" for n in DATABASES} | {f"mosquitto/certs/{n}" for n in CERTS} | {DYNSEC}
        if not wanted <= set(files):
            raise BackupError("a required file is missing from the backup")
        if not any(r.startswith("config/") for r in files):
            raise BackupError("no config file in the backup")
        rows = 0
        for rel, meta in files.items():
            p = work.joinpath(*rel.split("/"))
            if sha256(p) != meta.get("sha256"):
                raise BackupError(f"checksum mismatch: {rel}")
            if rel.startswith("db/"):
                try:
                    got = inspect_db(p)
                except sqlite3.DatabaseError:
                    raise BackupError(f"not a readable database: {rel}") from None
                if got != meta.get("rows"):
                    raise BackupError(f"row counts differ from the manifest: {rel}")
                rows += sum(got.values())
            elif rel.endswith(".json"):
                try:
                    json.loads(p.read_bytes())
                except ValueError:
                    raise BackupError(f"not valid JSON: {rel}") from None
        return {"files": len(files), "databases": len(DATABASES), "rows": rows}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------ status, commands
def save_status(dest: Path, data_root: Path, **changes) -> None:
    """Our own state, and a copy the gateway can read (its data directory is the only host path it sees)."""
    state = read_json(dest / "state.json")
    state.update(changes)
    data = json.dumps(state, sort_keys=True).encode()
    write_atomic(dest / "state.json", data, 0o600)
    gw = data_root / "gateway"
    if gw.is_dir() and not gw.is_symlink():
        write_atomic(gw / STATUS_NAME, data, 0o644)      # times and a boolean only; the directory itself is 750


def cmd_backup(a) -> None:
    now = time.time()
    try:
        path = make_backup(a.data_root, a.etc, a.dest, now)
    except Exception:
        save_status(a.dest, a.data_root, last_attempt_ts=int(now), last_ok=False)
        raise
    save_status(a.dest, a.data_root, last_attempt_ts=int(now), last_ok=True, last_ok_ts=int(now), archive_bytes=path.stat().st_size)
    removed = prune(a.dest)
    say(f"wrote {path.name} ({path.stat().st_size >> 10} KB), kept {len(archives(a.dest))}, removed {len(removed)}")


def cmd_restore_test(a) -> None:
    found = archives(a.dest)
    if not found:
        raise BackupError("there is no backup to test")
    try:
        r = restore_test(found[0], a.dest)
    except Exception:
        save_status(a.dest, a.data_root, restore_test_ok=False)
        raise
    save_status(a.dest, a.data_root, restore_test_ok=True, restore_test_ts=int(time.time()))
    say(f"restore test ok: {found[0].name}: {r['files']} files, {r['databases']} databases, {r['rows']} rows")


def cmd_run(a) -> None:
    cmd_backup(a)
    state = read_json(a.dest / "state.json")
    last = state.get("restore_test_ts")
    if state.get("restore_test_ok") is not True or not isinstance(last, int) or time.time() - last >= TEST_EVERY_S:
        cmd_restore_test(a)


def cmd_plan(a) -> None:
    """What a backup would read, and whether it is all there. Writes nothing."""
    sources = [a.data_root / below for below in DATABASES.values()]
    configs = sorted((a.etc / "config").glob("*.json"))
    if not configs:
        raise BackupError(f"no *.json under {a.etc / 'config'}")
    sources += configs + [a.etc / "mosquitto" / "certs" / n for n in CERTS] + [a.etc / DYNSEC]
    for p in sources:
        print(f"would back up {regular_file(p)} ({p.stat().st_size >> 10} KB)")
    near = next(d for d in (a.dest, *a.dest.parents) if d.is_dir())
    check_space(near, a.data_root)
    print(f"to {a.dest}, keeping {KEEP_DAYS} days. Nothing was written.")


def cmd_list(a) -> None:
    for p in archives(a.dest):
        print(f"{p.name}  {p.stat().st_size >> 10} KB")


def cmd_export(a) -> None:
    to = Path(a.to)
    private_dir(to)
    found = archives(a.dest)[:a.count]
    if not found:
        raise BackupError("there is no backup to export")
    ids = None
    if a.owner:
        import pwd
        u = pwd.getpwnam(a.owner)
        ids = (u.pw_uid, u.pw_gid)
        os.chown(to, *ids, follow_symlinks=False)
    for p in found:
        for name, data in ((p.name, None), (p.name + ".sha256", f"{sha256(p)}  {p.name}\n".encode())):
            target = to / name
            target.unlink(missing_ok=True)
            with os.fdopen(_open_new(target), "wb") as out:
                if data is None:
                    with open(p, "rb") as src:
                        shutil.copyfileobj(src, out)
                else:
                    out.write(data)
                if ids:
                    os.fchown(out.fileno(), *ids)
        print(p.name)


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-root", type=Path, default=Path("/var/lib/edge-agent"))
    common.add_argument("--etc", type=Path, default=Path("/etc/edge-agent"))
    common.add_argument("--dest", type=Path, default=Path("/var/backups/edge-agent"))
    p = argparse.ArgumentParser(description="Backups of the brain.", parents=[common])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("run", cmd_run), ("backup", cmd_backup), ("restore-test", cmd_restore_test), ("list", cmd_list)):
        sub.add_parser(name).set_defaults(fn=fn)
    sub.add_parser("plan").set_defaults(fn=cmd_plan)
    x = sub.add_parser("export")
    x.add_argument("--to", required=True)
    x.add_argument("--owner")
    x.add_argument("--count", type=int, default=1, choices=range(1, KEEP_DAYS + 1))
    x.set_defaults(fn=cmd_export)
    a = p.parse_args(argv)
    os.umask(0o077)
    try:
        if a.fn is cmd_plan:                    # creates nothing, so it takes no lock either
            a.fn(a)
        else:
            private_dir(a.dest)
            with lock(a.dest):
                a.fn(a)
    except BackupError as e:
        say(f"FAILED: {e}", 3)
        return 1
    except Exception as e:                      # the type only: a message could quote file contents
        say(f"FAILED: {type(e).__name__}", 3)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
