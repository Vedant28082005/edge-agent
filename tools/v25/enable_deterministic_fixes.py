"""Runs ON the brain with sudo, before the v25 agent starts: makes sure sched.deterministic_fixes is on in agent.json.

    sudo python3 enable_deterministic_fixes.py --check [AGENT_JSON]     only report, change nothing
    sudo python3 enable_deterministic_fixes.py [AGENT_JSON]             turn it on if it is not

A changed file is saved once as FILE.pre-v25 and rewritten in place (same inode, owner and mode: it is a single-file bind
mount). Nothing else in it is touched. Only scheduler settings are printed; the file holds no secret."""
from __future__ import annotations

import json
import os
import shutil
import sys

AGENT = "/etc/edge-agent/config/agent.json"
FLAGS = ("deterministic_fixes", "generated_prompt", "chat_route", "compact_json")
FAST_NEEDED = ("set_value", "compound", "identity")          # the eval expects these without the model


def report(cfg: dict) -> None:
    sched = cfg.get("sched") or {}
    print("  " + "  ".join(f"{k}={json.dumps(sched.get(k, False))}" for k in FLAGS))
    print(f"  route_mode={json.dumps(sched.get('route_mode', 'hybrid'))}  fast_intents="
          + (json.dumps(sched["fast_intents"]) if "fast_intents" in sched else "default"))
    if not all(sched.get(k) is True for k in ("generated_prompt", "chat_route")):
        print("  NOTE: eval label 'new' expects generated_prompt and chat_route true (not changed by this script)")
    if sched.get("route_mode", "hybrid") == "llm_first" or (
            "fast_intents" in sched and not set(FAST_NEEDED) <= set(sched["fast_intents"])):
        print("  NOTE: with these route settings some eval cases will call the model (not changed by this script)")


def main(argv: list) -> int:
    check = "--check" in argv
    rest = [a for a in argv if a != "--check"]
    path = rest[0] if rest else AGENT
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    print(f"{path}:")
    report(cfg)
    sched = cfg.get("sched")
    if not isinstance(sched, dict):
        print("  NOTE: no sched block")
        sched = cfg["sched"] = {}
    if sched.get("deterministic_fixes") is True:
        print("  deterministic_fixes is already on: nothing to change")
        return 0
    if check:
        print("  deterministic_fixes is OFF")
        return 0
    backup = path + ".pre-v25"
    if not os.path.exists(backup):
        shutil.copy2(path, backup)
    sched["deterministic_fixes"] = True
    text = json.dumps(cfg, indent=2) + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"  changed: sched.deterministic_fixes=true (backup {backup})")
    report(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
