"""Runs INSIDE the agent container (piped to `python -`): can it reach vision-node on the vlmpi, and can it read its secret?
Prints the node's /health (unauthenticated) and the secret file's size only, never its content."""
import urllib.request

URL = "http://100.122.169.70:8300/health"
SECRET = "/etc/edge-agent/secrets/vision-node-api.secret"  # scan-ok: a file path, not a credential

with urllib.request.urlopen(URL, timeout=5) as r:
    print("health", r.status, r.read(600).decode("utf-8", "replace"))
with open(SECRET, "rb") as f:
    print("secret readable, bytes:", len(f.read().strip()))
