# Backups of the brain

`edge_backup.py` (standard library only) runs on pi-brain as root, daily from `edge-backup.timer`, and restore-tests the
newest backup once a week. 7 days are kept in `/var/backups/edge-agent` (0700, files 0600). Install: `deploy/runbooks/v27.md`.

**In a backup:** the agent, gateway and device-hub databases (SQLite online backup API), `/etc/edge-agent/config/*.json`,
the Mosquitto certificates (with `server.key`) and `dynamic-security.json` (hashed node passwords).
**Not in it:** `/etc/edge-agent/secrets`, the gateway's `jwt.key` and `wifi.key`, `deploy/.env`.

`pull-backups.ps1` copies the newest archives to the PC; nothing runs it automatically.

Try it on the PC against any copy of the layout (no root, no network):

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:asyncio tools\backup\tests
```

```text
python edge_backup.py --data-root <dir> --etc <dir> --dest <dir> plan | run | backup | restore-test | list
```
