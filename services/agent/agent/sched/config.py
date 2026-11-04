"""Scheduler configuration. Lives under `AgentConfig.sched` (a JSON object in agent.json); unknown keys are rejected.

The four ablation flags can be flipped at runtime (`POST /v1/runtime`) so S10 can run every combination without a
restart. Cost numbers are the seed of the router's cost table: `flag` is `est` or `measured` and is carried into every
trace and report line (CLAUDE.md rule 7)."""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field, fields
from urllib.parse import urlsplit

# source -> (latency_ms, flag). Seeds from the owner's brief. YOLOv8n 94 ms and VLM yes/no 2.4 s are [measured]; the
# VLM short-answer seed (5.5 s) is UNVERIFIED until the owner confirms it (kept as `est`); the LLM turn stays [est].
DEFAULT_COSTS: dict[str, tuple[float, str]] = {
    "sensor": (5.0, "est"),                 # read_sensor through the hub: milliseconds
    "yolo_jetson": (94.0, "measured"),      # YOLOv8n 94 ms [measured]
    "yolo_pi": (94.0, "measured"),          # YOLOv8n 94 ms [measured]
    "vlm_yesno": (2400.0, "measured"),       # VLM yes/no 2.4 s [measured]
    "vlm_short": (5500.0, "est"),            # UNVERIFIED seed: do not report as measured until the owner confirms
    "vlm_json": (13500.0, "est"),           # bounded JSON, 12-15 s
    "llm": (22500.0, "est"),                # one LLM turn, 15-30 s
}


# Perception nodes (sched/nodes.py). ALL DISABLED by default: perception is optional. `secret_file` is a path, never a secret;
# one secret per node (vision-node-api.secret / yolo-node-api.secret), different from the hub secret and from each other.
# The contracts specify plain HTTP over Tailscale (WireGuard); an https `base_url` plus `ca_file` is also accepted.
DEFAULT_NODES: dict[str, dict] = {
    "vision": {"enabled": False, "base_url": "http://pi-vision:8300",
               "secret_file": "/etc/edge-agent/secrets/vision-node-api.secret", "timeout_s": 30.0, "ca_file": None, "min_conf": 0.25,
               "snapshot_sources": []},                 # [{"source_id": "hall", "room": "Hall"}]: node-owned frame sources (vision-node 1.1.0)
    "yolo": {"enabled": False, "base_url": "http://jetson-yolo:8400",
             "secret_file": "/etc/edge-agent/secrets/yolo-node-api.secret", "timeout_s": 10.0, "ca_file": None, "min_conf": 0.25,
             "snapshot_sources": []},                 # [{"source_id": "cam0", "room": "Hall"}]: which room each camera watches
}
_SOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


def normalise_nodes(data: dict | None) -> dict:
    """Defaults merged with the user's per-node overrides; unknown nodes or keys and malformed values are rejected."""
    out = deepcopy(DEFAULT_NODES)
    if not isinstance(data, dict):
        raise ValueError("sched.nodes must be an object")
    for name, over in data.items():
        if name not in out or not isinstance(over, dict):
            raise ValueError(f"unknown sched node: {name}")
        for k, v in over.items():
            if k not in out[name]:
                raise ValueError(f"unknown sched.nodes.{name} key: {k}")
            out[name][k] = v
    for name, n in out.items():
        u = urlsplit(n["base_url"]) if isinstance(n["base_url"], str) else None
        if u is None or u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError(f"sched.nodes.{name}.base_url must be a plain http(s) URL without credentials")
        if not isinstance(n["enabled"], bool) or not isinstance(n["secret_file"], str) or not n["secret_file"]:
            raise ValueError(f"sched.nodes.{name}: bad enabled or secret_file")
        if isinstance(n["timeout_s"], bool) or not isinstance(n["timeout_s"], (int, float)) or not 1 <= n["timeout_s"] <= 60:
            raise ValueError(f"sched.nodes.{name}.timeout_s must be 1..60")
        if isinstance(n["min_conf"], bool) or not isinstance(n["min_conf"], (int, float)) or not 0.05 <= n["min_conf"] <= 1:
            raise ValueError(f"sched.nodes.{name}.min_conf must be 0.05..1")
        if n["ca_file"] is not None and not isinstance(n["ca_file"], str):
            raise ValueError(f"sched.nodes.{name}.ca_file must be a path or null")
        for s in n.get("snapshot_sources", []):
            if not (isinstance(s, dict) and set(s) == {"source_id", "room"} and isinstance(s["source_id"], str)
                    and _SOURCE_ID.fullmatch(s["source_id"]) and isinstance(s["room"], str) and s["room"].strip()):
                raise ValueError(f"bad sched.nodes.{name}.snapshot_sources entry")
        if len(n.get("snapshot_sources", [])) > 8:
            raise ValueError(f"sched.nodes.{name}.snapshot_sources: at most 8")
    return out


ROUTE_MODES = ("hybrid", "llm_first", "rules_first")
FAST_INTENTS = ("command", "set_value", "compound", "relative", "status", "list", "identity", "ambient")
HYBRID_FAST_INTENTS = ("command", "set_value", "compound", "identity")


@dataclass
class SchedConfig:
    # who answers first (S14): hybrid = the fast path only for the `fast_intents`; llm_first = no fast path (the model
    # decides everything); rules_first = every fast-path intent, as before S14
    route_mode: str = "hybrid"
    fast_intents: list = field(default_factory=lambda: list(HYBRID_FAST_INTENTS))
    natural_read_replies: bool = False      # second, short LLM call that phrases a read-only answer from the read results
    say_in_plan: bool = False               # the plan array may carry a `say` string (per-model test; off = calls-only grammar)
    say_max_tokens: int = 25                # the model's optional `say` (grammar-bounded to ~4 chars per token)
    read_reply_max_tokens: int = 30
    # S15 flags (all default OFF = the behaviour before S15). deterministic_fixes: room/group scope commands, "ask which
    # one" on a singular ambiguous reference in every path, deterministic clarification answers, single-synonym
    # confidence (A1-A4)
    deterministic_fixes: bool = False
    # (S15 B) the planner prompt is a fixed template + a roster generated from the live registry (see roster.py). Config-only.
    generated_prompt: bool = False
    # (S15 C) the planner may answer [["chat"]] for a message that is not a device request; one short unconstrained reply then
    # follows on the SAME cached prefix. Needs generated_prompt. Config-only.
    chat_route: bool = False
    chat_max_tokens: int = 40
    # (S15 D) the plan grammar allows no optional whitespace, so the model decodes `[["s","e1","power",true]]`, not `[[ "s", "e1", ... ]]`
    # (about 8 tokens fewer on a two-call plan). llama.cpp's own json_schema converter always allows whitespace, so this sends our
    # GBNF in the `grammar` field (constraint_backend is forced to gbnf). The GBNF path is covered by tests/test_llama_real.py.
    compact_json: bool = False
    # ablation switches
    fast_path: bool = True
    router: bool = True
    constrained_decoding: bool = True
    prefix_cache: bool = True
    # fast path
    fast_threshold: float = 0.85            # minimum confidence for a plan; below it the LLM gets the turn
    fast_margin: float = 0.15               # the best candidate must beat the runner-up by this much
    fast_max_group: int = 8                 # "all lights in X" never expands beyond this many calls
    # router
    ewma_alpha: float = 0.3
    breaker_s: float = 30.0                 # a source that just failed is skipped this long
    min_vlm_mem_mb: float = 400.0           # ARCHITECTURE section 5: VLM rejected below 400 MB MemAvailable
    costs: dict = field(default_factory=lambda: {k: [v[0], v[1]] for k, v in DEFAULT_COSTS.items()})
    # constrained decoding
    constraint_backend: str = "json_schema"  # json_schema (response_format) | gbnf (grammar field)
    # prefix cache
    id_slot: int = 0
    # memory
    window_messages: int = 4                # the prompt builder keeps the last 4 messages (1-2 turns) at most
    window_tokens: int = 400                # recent turns (summary excluded), est tokens
    summary_tokens: int = 100
    # perception nodes (disabled by default)
    nodes: dict = field(default_factory=lambda: deepcopy(DEFAULT_NODES))

    @classmethod
    def from_dict(cls, data: dict | None) -> "SchedConfig":
        cfg = cls()
        known = {f.name for f in fields(cls)}
        for k, v in (data or {}).items():
            if k not in known:
                raise ValueError(f"unknown sched config key: {k}")
            setattr(cfg, k, v)
        if cfg.deterministic_fixes and "fast_intents" not in (data or {}):
            cfg.fast_intents = [*HYBRID_FAST_INTENTS, "status"]      # (S15) "which devices are on" answered from the registry, no LLM
        cfg.nodes = normalise_nodes(cfg.nodes)
        if cfg.route_mode not in ROUTE_MODES:
            raise ValueError(f"sched.route_mode must be one of {', '.join(ROUTE_MODES)}")
        if not isinstance(cfg.fast_intents, list) or not set(cfg.fast_intents) <= set(FAST_INTENTS):
            raise ValueError(f"sched.fast_intents must be a list drawn from {', '.join(FAST_INTENTS)}")
        if cfg.compact_json:
            cfg.constraint_backend = "gbnf"
        if cfg.chat_route and not cfg.generated_prompt:
            raise ValueError("sched.chat_route needs sched.generated_prompt (the chat call shares the generated prefix)")
        for k in ("say_max_tokens", "read_reply_max_tokens", "chat_max_tokens"):
            if isinstance(getattr(cfg, k), bool) or not isinstance(getattr(cfg, k), int) or not 1 <= getattr(cfg, k) <= 256:
                raise ValueError(f"sched.{k} must be an integer 1..256")
        for k in ("natural_read_replies", "say_in_plan", "deterministic_fixes", "generated_prompt", "chat_route", "compact_json"):
            if not isinstance(getattr(cfg, k), bool):
                raise ValueError(f"sched.{k} must be a boolean")
        if cfg.constraint_backend not in ("json_schema", "gbnf"):
            raise ValueError("sched.constraint_backend must be json_schema or gbnf")
        for k, v in cfg.costs.items():
            if k not in DEFAULT_COSTS or not (isinstance(v, (list, tuple)) and len(v) == 2 and v[1] in ("est", "measured")):
                raise ValueError(f"bad sched cost entry: {k}")
        return cfg

    def allows_fast(self, intent: str) -> bool:
        """May the no-LLM fast path answer an utterance of this intent? rules_first: any; llm_first: none; hybrid: only
        the configured `fast_intents`."""
        if self.route_mode == "rules_first":
            return True
        if self.route_mode == "llm_first":
            return False
        return intent in self.fast_intents

    @property
    def allow_say(self) -> bool:
        """The model may add a short `say` (grammar + prompt) when `say_in_plan` is on, in every mode but rules_first."""
        return self.say_in_plan and self.route_mode != "rules_first"

    ABLATION = ("fast_path", "router", "constrained_decoding", "prefix_cache")
    S15_TRACE_FLAGS = ("deterministic_fixes", "generated_prompt", "chat_route", "compact_json")     # recorded in every trace
    S15_FLAGS = ("deterministic_fixes",)           # runtime-switchable too (eval baseline vs new), kept out of `flags()`

    def flags(self) -> dict:
        return {k: getattr(self, k) for k in self.ABLATION}

    def s15_flags(self) -> dict:
        return {k: getattr(self, k) for k in self.S15_TRACE_FLAGS}
