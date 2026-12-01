"""Runs ON the Pi (python3, stdlib only). Reads a COPY of the agent's sqlite file and writes the last N turn traces as JSON.

    python3 dump_traces.py DB_COPY OUT.json [N]

The trace table holds no user text by design, so each trace is joined with the chat history (`messages`) by `req_id`.
A turn with no stored message under its req_id (guests are never persisted; turns from before v24 carry no req_id) shows
"(not stored)": nothing is matched by time. Nothing here prints a secret: traces carry route, ids, counts and timings,
and the model's raw reply truncated to 300 characters."""
from __future__ import annotations

import json
import sqlite3
import sys
import time

KEEP = ("route", "decision", "s15", "chat_raw", "source", "fast_reason", "confidence", "outcome", "llm_raw", "steps", "text_source", "say_verdict",
        "roster_hash", "prompt_eval_tokens", "cache_hit_tokens", "prompt_tokens", "cached_tokens", "generated_tokens", "llm_calls",
        "latency_ms", "stage_ms", "planned_calls", "executed", "stripped_writes", "fallbacks", "candidates", "flags", "route_mode",
        "constrained", "cache_hit", "prefix_hash")


def main() -> None:
    db, out = sys.argv[1], sys.argv[2]
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 15
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM turn_traces ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    has_req_id = "req_id" in {c["name"] for c in con.execute("PRAGMA table_info(messages)")}
    result = []
    for r in rows:
        d = json.loads(r["detail"])
        texts = {}
        if has_req_id and r["req_id"] and r["user_id"]:
            for m in con.execute("SELECT role, text FROM messages WHERE req_id=? AND user_id=? ORDER BY id", (r["req_id"], r["user_id"])):
                texts.setdefault(m["role"], m["text"])
        user_text, reply = texts.get("user", "(not stored)"), texts.get("assistant", "")
        row = {"id": r["id"], "req_id": r["req_id"], "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), "user_id": r["user_id"],
               "user_text": user_text, "reply": reply}
        row.update({k: d.get(k) for k in KEEP if k in d})
        result.append(row)
    result.reverse()                                   # oldest first: reads like the conversation
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
    print(f"{len(result)} traces -> {out}")


if __name__ == "__main__":
    main()
