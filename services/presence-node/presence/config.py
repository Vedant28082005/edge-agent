"""Non-secret JSON configuration. The vision secret and the MQTT password are files; only their paths are config."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

_LABEL = re.compile(r"[A-Za-z0-9._-]{1,48}")
_SOURCE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_HOST = re.compile(r"[A-Za-z0-9.:-]{1,253}")

DEFAULT_POLL_S = 45
DEFAULT_QUESTION = "Is there a person visible in the image?"


def node_id_for(label: str) -> str:
    """esp32-<first 12 hex of sha256(label)>: the same rule as tools/sim-node/provision-sim.ps1, so both sides agree."""
    return "esp32-" + hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class Config:
    label: str
    broker_host: str
    vision_secret_file: str
    creds_dir: str                      # holds ca.pem and <node_id>.cred (written by provision-sim.ps1)
    broker_port: int = 8883
    vision_url: str = "http://127.0.0.1:8300"
    source_id: str = "livingroom"
    poll_s: int = DEFAULT_POLL_S
    max_age_s: int = 0                  # 0 = 2 * poll_s + 15: how long "busy"/"unsure" may keep the last reading
    timeout_s: float = 30.0
    question: str = DEFAULT_QUESTION
    contracts_dir: str | None = None

    @property
    def node_id(self) -> str:
        return node_id_for(self.label)

    @property
    def stale_after_s(self) -> int:
        return self.max_age_s or 2 * self.poll_s + 15


class ConfigError(Exception):
    pass


def parse(raw: object) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    unknown = set(raw) - set(Config.__dataclass_fields__)
    if unknown:
        raise ConfigError(f"unknown config keys: {sorted(unknown)}")
    missing = {"label", "broker_host", "vision_secret_file", "creds_dir"} - set(raw)
    if missing:
        raise ConfigError(f"missing config keys: {sorted(missing)}")
    c = Config(**raw)

    def check(ok: bool, what: str) -> None:
        if not ok:
            raise ConfigError(f"bad {what}")

    check(isinstance(c.label, str) and bool(_LABEL.fullmatch(c.label)), "label")
    check(isinstance(c.broker_host, str) and bool(_HOST.fullmatch(c.broker_host)), "broker_host")
    check(type(c.broker_port) is int and 0 < c.broker_port < 65536, "broker_port")
    u = urlsplit(c.vision_url) if isinstance(c.vision_url, str) else None
    check(u is not None and u.scheme in ("http", "https") and bool(u.hostname) and not (u.username or u.password or u.query), "vision_url")
    check(isinstance(c.source_id, str) and bool(_SOURCE.fullmatch(c.source_id)), "source_id")
    check(type(c.poll_s) is int and 10 <= c.poll_s <= 3600, "poll_s (10..3600 seconds)")
    check(type(c.max_age_s) is int and (c.max_age_s == 0 or c.poll_s <= c.max_age_s <= 86400), "max_age_s")
    check(isinstance(c.timeout_s, (int, float)) and 2 <= c.timeout_s <= 60, "timeout_s")
    check(isinstance(c.question, str) and 0 < len(c.question) <= 300, "question")
    for name in ("vision_secret_file", "creds_dir"):
        check(isinstance(getattr(c, name), str) and bool(getattr(c, name)), name)
    return c


def load(path: str) -> Config:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read the config: {type(e).__name__}") from None
    return parse(raw)
