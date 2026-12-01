"""Smoke test of a running vision-node (contract vision-node-internal.yaml) with a REAL image. Standard library only.

    python vision-node-smoke.py --url http://100.122.169.70:8300 --secret-file SECRET --image photo.jpg [--question "..."]

The secret is read from a file and sent only in X-Service-Secret; it is never printed or logged. Answers are untrusted model
text (already restricted to a safe alphabet by the node) and are shown as data. Timings:
  wall   = what this client measured (network + queue + model)
  node   = latency_ms the node reports (queue wait included)
Expected on the vlmpi, from the benchmark (224 px, -c 1024, -np 1, -t 4) [measured by the owner]: yes/no about 2.3 s,
trimmed JSON about 7 s. Short free text has no measurement yet [est ~5.5 s]. The first call after a restart is slower
(model pages in). The node answers repeats of the same image+question from a 30 s cache (cached=true, ~0 ms): the script
varies the question text to measure real work.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

EXPECTED_MS = {"yesno": 2300, "json": 7000, "short": 5500, "stt": 2500}      # short and stt are estimates


def multipart(params: dict, image: bytes) -> tuple[bytes, str]:
    b = "----smoke" + uuid.uuid4().hex
    out = bytearray()
    out += (f"--{b}\r\nContent-Disposition: form-data; name=\"params\"\r\nContent-Type: application/json\r\n\r\n").encode()
    out += json.dumps(params).encode() + b"\r\n"
    ctype = "image/png" if image[:4] == b"\x89PNG" else "image/webp" if image[8:12] == b"WEBP" else "image/jpeg"
    out += (f"--{b}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"frame\"\r\nContent-Type: {ctype}\r\n\r\n").encode()
    out += image + f"\r\n--{b}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={b}"


def call(url: str, secret: str, path: str, params: dict, image: bytes, timeout: float) -> tuple[int, dict, int]:
    body, ctype = multipart(params, image)
    req = urllib.request.Request(url + path, data=body, method="POST",
                                 headers={"Content-Type": ctype, "X-Service-Secret": secret})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, {"error": type(e).__name__}, int((time.monotonic() - t0) * 1000)
    try:
        data = json.loads(raw)
    except ValueError:
        data = {"error": "not_json"}
    return code, data if isinstance(data, dict) else {"error": "not_object"}, int((time.monotonic() - t0) * 1000)


def transcribe(url: str, secret: str, audio: bytes, timeout: float) -> tuple[int, dict, int]:
    b = "----smoke" + uuid.uuid4().hex
    out = bytearray()
    out += f"--{b}\r\nContent-Disposition: form-data; name=\"params\"\r\nContent-Type: application/json\r\n\r\n{{}}\r\n".encode()
    out += f"--{b}\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"clip\"\r\nContent-Type: audio/wav\r\n\r\n".encode()
    out += audio + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(url + "/v1/stt", data=bytes(out), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}", "X-Service-Secret": secret})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, {"error": type(e).__name__}, int((time.monotonic() - t0) * 1000)
    try:
        data = json.loads(raw)
    except ValueError:
        data = {"error": "not_json"}
    return code, data, int((time.monotonic() - t0) * 1000)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://100.122.169.70:8300")
    ap.add_argument("--secret-file", required=True)
    ap.add_argument("--image", action="append", default=[], help="jpg/png/webp (max 5 MiB); repeatable. Optional with --source")
    ap.add_argument("--question", default="Is there a person in the image?")
    ap.add_argument("--source", help="also test POST /v1/vlm/snapshot against this node-owned frame source (vision-node >= 1.1.0)")
    ap.add_argument("--audio", help="also test POST /v1/stt with this wav file")
    ap.add_argument("--timeout", type=float, default=60.0)
    a = ap.parse_args()
    if not a.image and not a.source and not a.audio:
        ap.error("give --image, --source, --audio or several")
    with open(a.secret_file, encoding="utf-8") as f:
        secret = f.read().strip()
    if not secret:
        print("secret file is empty")
        return 2
    url = a.url.rstrip("/")

    try:
        with urllib.request.urlopen(url + "/health", timeout=10) as r:
            h = json.loads(r.read())
        models = ", ".join(f"{m.get('name')}={'loaded' if m.get('loaded') else 'NOT loaded'}" for m in h.get("models", []))
        print(f"health: ok={h.get('ok')} mem_available_mb={h.get('mem_available_mb')} temp_c={h.get('temp_c')} models: {models}")
    except Exception as e:
        print("health: FAILED", type(e).__name__)
        return 1

    run = uuid.uuid4().hex[:6]                        # defeats the 30 s answer cache so timings are real work
    bad = 0
    for img_path in a.image:
        with open(img_path, "rb") as f:
            img = f.read()
        print(f"\nimage {img_path} ({len(img) // 1024} KiB)")
        schema = {"type": "object", "properties": {"person": {"type": "boolean"}, "note": {"type": "string", "maxLength": 40}},
                  "required": ["person"]}
        steps = [
            ("yesno", "/v1/vlm/yesno", {"question": f"{a.question} ({run})"}),
            ("short", "/v1/vlm/short", {"question": f"Describe the scene in one short sentence. ({run})", "max_tokens": 40}),
            ("json", "/v1/vlm/json", {"question": f"Is a person visible? ({run})", "schema": schema, "max_tokens": 64,
                                        "timeout_ms": 25000}),
        ]
        for name, path, params in steps:
            code, data, wall = call(url, secret, path, params, img, a.timeout)
            if code == 200:
                shown = data.get("answer") if name == "yesno" else data.get("text") if name == "short" else data.get("data", data.get("result"))
                note = "" if wall <= 3 * EXPECTED_MS[name] else "  SLOW (>3x expected)"
                print(f"  {name:5} 200  wall {wall:6d} ms  node {data.get('latency_ms')} ms (queue {data.get('queue_ms')})"
                      f"  expected ~{EXPECTED_MS[name]} ms{'[est]' if name == 'short' else ''}  cached={data.get('cached')}{note}")
                print(f"        -> {shown!r}")
            else:
                bad += 1
                reason = data.get("error", "?")
                print(f"  {name:5} {code or 'ERR'}  wall {wall} ms  error={reason}")
    if a.audio:
        with open(a.audio, "rb") as f:
            clip = f.read()
        print(f"\nspeech to text: {a.audio} ({len(clip) // 1024} KiB)")
        code, data, wall = transcribe(url, secret, clip, a.timeout)
        if code == 200:
            note = "" if wall <= 3 * EXPECTED_MS["stt"] else "  SLOW (>3x expected)"
            print(f"  stt   200  wall {wall:6d} ms  node {data.get('latency_ms')} ms (queue {data.get('queue_ms')})  audio {data.get('duration_ms')} ms"
                  f"  expected ~{EXPECTED_MS['stt']} ms[est]{note}")
            print(f"        -> {data.get('text')!r}")
        else:
            bad += 1
            print(f"  stt   {code or 'ERR'}  wall {wall} ms  error={data.get('error', '?')}")
    if a.source:
        print(f"\nsnapshot source {a.source!r} (the node reads its own frame; nothing is uploaded)")
        for mode, params in (("yesno", {"question": f"Is anyone in the picture? ({run})"}),
                             ("short", {"question": f"What do you see? ({run})", "max_tokens": 40})):
            time.sleep(1.1)                                       # the node allows 1 snapshot per source per second
            body = json.dumps({"source_id": a.source, "mode": mode, **params}).encode()
            req = urllib.request.Request(url + "/v1/vlm/snapshot", data=body, method="POST",
                                         headers={"Content-Type": "application/json", "X-Service-Secret": secret})
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=a.timeout) as r:
                    code, data = r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                code, data = e.code, (json.loads(e.read() or b"{}"))
            wall = int((time.monotonic() - t0) * 1000)
            if code == 200:
                print(f"  snap-{mode:5} 200  wall {wall:6d} ms  node {data.get('latency_ms')} ms  frame_age {data.get('frame_age_ms')} ms")
                print(f"        -> {data.get('answer', data.get('text'))!r}")
            else:
                bad += 1
                print(f"  snap-{mode:5} {code}  wall {wall} ms  error={data.get('error', '?')}")
    print("\nSMOKE", "PASSED" if bad == 0 else f"FAILED ({bad} call(s))")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
