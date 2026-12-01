"""Runs ON the brain (python3, stdlib): does llama-server free its single slot when the client hangs up on a non-streamed
chat completion, as the agent does at the request deadline?

    python3 llama_slot_check.py [HOST] [PORT]

1. starts a long generation, closes the connection after 3 s; 2. times a one-token request. A freed slot answers within
seconds; a slot still generating the first request keeps it waiting for minutes. This overwrites the cached prompt prefix:
restart the agent afterwards so it warms the cache again."""
import http.client
import json
import socket
import sys
import time

HOST = sys.argv[1] if len(sys.argv) > 1 else "172.29.0.1"
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8080
LIMIT_S = 90


def send(prompt: str, n: int, timeout: float) -> http.client.HTTPConnection:
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    body = json.dumps({"messages": [{"role": "user", "content": prompt}], "max_tokens": n, "temperature": 0,
                       "stream": False, "cache_prompt": False, "id_slot": 0, "ignore_eos": True})
    conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
    return conn


long_one = send("Count slowly from one to one thousand.", 800, 3.0)
try:
    long_one.getresponse()
    sys.exit("INCONCLUSIVE: the long request finished within 3 s")
except socket.timeout:
    pass
long_one.close()
print("long request: hung up after 3 s")

t0 = time.monotonic()
try:
    conn = send("Say ok.", 1, LIMIT_S)
    status = conn.getresponse().status
except socket.timeout:
    sys.exit(f"FAIL: no answer in {LIMIT_S} s: the slot is still busy with the abandoned request")
took = time.monotonic() - t0
print(f"{'PASS' if took < 30 else 'FAIL'}: one-token request answered HTTP {status} after {took:.1f} s")
