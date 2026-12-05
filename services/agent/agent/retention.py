"""Retention settings for agent.sqlite (`retention` in agent.json). The pruning itself is `Store.prune_batch`, driven by a
background task in service.py. Only chat history (messages, summaries) and turn traces are pruned: never memories, rules or
the action log, and never the schema.

The database file does not shrink when rows are deleted; SQLite reuses the freed pages, so it stops growing instead."""
from __future__ import annotations

DEFAULTS = {"enabled": True, "days": 30, "max_messages": 20000, "max_traces": 5000, "batch": 200, "interval_s": 3600}
_RANGES = {"days": (1, 3650), "max_messages": (1, 1_000_000), "max_traces": (1, 1_000_000), "batch": (1, 1000),
           "interval_s": (60, 86400)}


def retention_settings(data: object) -> dict:
    """The defaults overridden by `data`; ValueError on an unknown key or a value out of range."""
    if not isinstance(data, dict):
        raise ValueError("retention must be an object")
    out = dict(DEFAULTS)
    for k, v in data.items():
        if k not in out:
            raise ValueError(f"unknown retention key: {k}")
        if k == "enabled":
            if not isinstance(v, bool):
                raise ValueError("retention.enabled must be true or false")
        else:
            lo, hi = _RANGES[k]
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                raise ValueError(f"retention.{k} must be a whole number from {lo} to {hi}")
        out[k] = v
    return out
