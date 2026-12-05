# Disk guard, journal limits, cache cleanup

- `brain/`: `disk_guard.py` every 15 minutes writes the disk use of `/`, database and Docker log sizes to
  `/var/lib/edge-agent/gateway/ops-disk.json`; the gateway shows it to admins and warns at 80% and 90%. Plus journal limits.
- `vlmpi/`: journal limits and a weekly clear of the apt and pip caches. The vision Pi's disk use reaches the brain through
  vision-node itself (`GET /health?disk=1`), so there is no separate guard there.

Each `install.sh` is re-runnable and has `--dry-run`. Install: `deploy/runbooks/v27.md`. Docker log limits are in
`deploy/compose.yml` (5 MB, 3 files per service).

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:asyncio tools\ops\tests
```

```text
python disk_guard.py --data-root <dir> --docker-root <dir> --print
```
