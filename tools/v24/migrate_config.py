"""Runs ON the brain with sudo, before the v24 services start: removes config entries v24 no longer accepts (both loaders
reject unknown keys, so an old file would stop them).

    sudo python3 migrate_config.py [GATEWAY_JSON] [AGENT_JSON]

Each changed file is saved once as FILE.pre-v24 and rewritten in place (same inode, owner and mode: they are single-file bind
mounts). Nothing else in either file is touched. The files hold no secret; only paths of some."""
from __future__ import annotations

import json
import os
import shutil
import sys

GATEWAY = "/etc/edge-agent/config/gateway.json"
AGENT = "/etc/edge-agent/config/agent.json"
OLD_VISION_URL, VISION_URL = "http://pi-vision:8300", "http://100.122.169.70:8300"
GONE = "yolo"                                         # the removed upstream / scheduler node (v24 migration only)


def migrate_gateway(cfg: dict) -> list:
    changed = [GONE] if cfg.pop(GONE, None) is not None else []
    vision = cfg.get("vision")
    if isinstance(vision, dict) and vision.get("url") == OLD_VISION_URL:       # speech now goes to the vlmpi
        vision["url"] = VISION_URL
        changed.append(f"vision.url -> {VISION_URL}")
    return changed


def migrate_agent(cfg: dict) -> list:
    removed = []
    sched = cfg.get("sched")
    nodes = sched.get("nodes") if isinstance(sched, dict) else None
    if isinstance(nodes, dict):
        if nodes.pop(GONE, None) is not None:
            removed.append(f"sched.nodes.{GONE}")
        for name, node in nodes.items():
            if isinstance(node, dict) and node.pop("min_conf", None) is not None:
                removed.append(f"sched.nodes.{name}.min_conf")
    costs = sched.get("costs") if isinstance(sched, dict) else None
    if isinstance(costs, dict):
        for key in [k for k in costs if k.startswith(GONE)]:
            del costs[key]
            removed.append(f"sched.costs.{key}")
    return removed


def apply(path: str, change) -> None:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    removed = change(cfg)
    if not removed:
        print(f"{path}: nothing to change")
        return
    backup = path + ".pre-v24"
    if not os.path.exists(backup):
        shutil.copy2(path, backup)
    text = json.dumps(cfg, indent=2) + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"{path}: changed {', '.join(removed)} (backup {backup})")


if __name__ == "__main__":
    apply(sys.argv[1] if len(sys.argv) > 1 else GATEWAY, migrate_gateway)
    apply(sys.argv[2] if len(sys.argv) > 2 else AGENT, migrate_agent)
