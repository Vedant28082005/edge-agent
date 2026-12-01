"""Non-secret JSON configuration (deploy/config/vision-node.json). Secrets and verifiers are files, never config values."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields
from pathlib import Path

_NODE = re.compile(r"[a-z0-9-]{1,32}")
_MODEL = re.compile(r"[A-Za-z0-9._-]{1,48}")


@dataclass
class Config:
    node: str = "pi-vision"
    host: str = "127.0.0.1"                 # production: the node's Tailscale address (never 0.0.0.0)
    port: int = 8300
    verifier_file: str = "/etc/edge-agent/secrets/verifiers/agent.sha256"
    snapshot_verifier_file: str | None = None   # optional second caller (presence node): yes/no snapshots only
    contracts_dir: str | None = None
    llama_url: str = "http://127.0.0.1:8081"
    llama_model_name: str = "qwen3-vl-2b-q4"
    whisper_url: str = "http://127.0.0.1:8082"
    whisper_model_name: str = "whisper-base.en"
    whisper_enabled: bool = True            # false: STT answers 503 vision_unavailable and is left out of /health
    yolo_model_path: str = "/var/lib/edge-agent/models/yolov8n.onnx"
    yolo_model_name: str = "yolov8n"
    yolo_enabled: bool = True               # false: /v1/detect answers 503 vision_unavailable and is left out of /health
    ffmpeg: str = "ffmpeg"
    min_mem_mb: int = 400
    max_waiting: int = 4
    node_cap_ms: int = 25000
    cache_ttl_s: float = 30.0
    sources: dict = field(default_factory=dict)   # frame sources for /v1/vlm/snapshot: {id: {"kind": "folder", "path": "/abs/dir"}}
    vlm_max_side: int = 0                   # >0: downscale the image to this many px (long side) before the VLM; 0 = as sent

    def validate(self, mock: bool) -> "Config":
        if not _NODE.fullmatch(self.node):
            raise SystemExit("vision-node: bad node name")
        for m in (self.llama_model_name, self.whisper_model_name, self.yolo_model_name):
            if not _MODEL.fullmatch(m):
                raise SystemExit("vision-node: bad model name")
        if not mock and self.host in ("", "0.0.0.0", "::", "[::]"):
            raise SystemExit("vision-node: refusing to bind a wildcard address; use the node's Tailscale address")
        from .frames import validate_sources
        validate_sources(self.sources)
        for flag in (self.whisper_enabled, self.yolo_enabled):
            if not isinstance(flag, bool):
                raise SystemExit("vision-node: whisper.enabled and yolo.enabled must be booleans")
        if isinstance(self.vlm_max_side, bool) or not isinstance(self.vlm_max_side, int) or not (
                self.vlm_max_side == 0 or 64 <= self.vlm_max_side <= 1024):
            raise SystemExit("vision-node: vlm_max_side must be 0 or 64..1024")
        if not 1 <= self.max_waiting <= 4 or not 1000 <= self.node_cap_ms <= 25000:
            raise SystemExit("vision-node: max_waiting must be 1..4 and node_cap_ms 1000..25000")
        return self


def load_config(path: str | None) -> Config:
    if not path:
        return Config()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    names = {f.name for f in fields(Config)}
    flat: dict = {}
    for k, v in raw.items():
        if isinstance(v, dict) and k in ("http", "auth", "llama", "whisper", "yolo", "limits"):
            for kk, vv in v.items():
                flat[{"http": "", "auth": "", "llama": "llama_", "whisper": "whisper_", "yolo": "yolo_", "limits": ""}[k] + kk] = vv
        else:
            flat[k] = v
    unknown = set(flat) - names
    if unknown:
        raise SystemExit(f"vision-node: unknown config keys: {sorted(unknown)}")
    return Config(**flat)
