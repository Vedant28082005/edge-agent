"""Runs ON the brain as the database's owner, with the agent STOPPED: folds the write-ahead log into the database file, so
that a copy of that one file is complete. The v24 agent does not finish a clean shutdown (Docker kills it), so the log is
usually not empty after `docker compose stop agent`.

    python3 checkpoint_db.py /var/lib/edge-agent/agent/agent.sqlite
"""
import sqlite3
import sys
from pathlib import Path

db = Path(sys.argv[1])
con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=rw", uri=True, timeout=5)     # rw: never create a database
busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
con.close()
wal = db.with_name(db.name + "-wal")
left = wal.stat().st_size if wal.exists() else 0
ok = not busy and not left
print(f"{'checkpoint-ok' if ok else 'CHECKPOINT-FAILED'} busy={busy} wal_bytes={left}")
sys.exit(0 if ok else 1)
