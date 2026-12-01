"""Runs ON the brain with sudo: copies `sched.nodes.vision` from the shipped deploy/config/agent.json into the live agent.json.

    sudo python3 merge_vision_config.py ~/edge-agent/deploy/config/agent.json [LIVE]

Every other key of the live file is kept (in particular the S15 `sched` flags). The first run saves LIVE.pre-v23 and later
runs never overwrite it. LIVE is rewritten in place (same inode, owner and mode: it is a single-file bind mount). The file
holds no secret; only the path of one."""
from __future__ import annotations

import json
import os
import shutil
import sys


def main() -> None:
    shipped = sys.argv[1]
    live = sys.argv[2] if len(sys.argv) > 2 else "/etc/edge-agent/config/agent.json"
    with open(shipped, encoding="utf-8") as f:
        vision = json.load(f)["sched"]["nodes"]["vision"]
    with open(live, encoding="utf-8") as f:
        cfg = json.load(f)
    backup = live + ".pre-v23"
    if not os.path.exists(backup):
        shutil.copy2(live, backup)
    sched = cfg.setdefault("sched", {})
    sched.setdefault("nodes", {})["vision"] = vision
    text = json.dumps(cfg, indent=2) + "\n"
    with open(live, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"backup: {backup}")
    print("sched.nodes.vision:", json.dumps(vision))
    print("other sched keys kept:", json.dumps({k: v for k, v in sched.items() if k != "nodes"}))


if __name__ == "__main__":
    main()
