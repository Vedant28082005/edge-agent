"""python -m presence --config presence.json [--check] [--mock]

Polls vision-node every `poll_s` seconds and keeps the hub node up to date. SIGTERM / Ctrl-C say `offline` and disconnect."""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from pathlib import Path

from .config import Config, ConfigError, load
from .engine import PREFIX, Clock, CredError, MemoryBus, MemoryTransport, PahoTransport, Validator, credentials_for
from .node import PresenceNode, node_config
from .vision import UNREACHABLE, VisionProbe

log = logging.getLogger("presence")
TICK_S = 0.2


def run(node: PresenceNode, transport, probe: VisionProbe, poll_s: int, stop: threading.Event, clock: Clock,
        mock: bool = False) -> None:
    """The loop: tick the node, poll when due. A poll blocks for at most probe.timeout_s; MQTT runs on its own thread."""
    next_poll = clock.monotonic()
    last_reason = None
    while not stop.is_set() and not node.stopped:
        if mock:
            transport.poll()
        node.tick()
        if clock.monotonic() >= next_poll:
            next_poll = clock.monotonic() + poll_s
            try:
                result = probe.read()
            except Exception as e:  # noqa: BLE001  a bug in the probe must read as unknown, never end the node
                log.error("probe failed: %s", type(e).__name__)
                result = UNREACHABLE
            if probe.reason != last_reason:
                last_reason = probe.reason
                if probe.reason:
                    log.warning("vision-node: %s", probe.reason)
            node.apply(result)
        stop.wait(TICK_S)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="presence")
    ap.add_argument("--config", required=True)
    ap.add_argument("--check", action="store_true", help="validate config and announce, print the node id, exit")
    ap.add_argument("--mock", action="store_true", help="no broker: in-memory bus, published messages printed")
    ap.add_argument("--log-level", default="INFO")
    a = ap.parse_args(argv)
    logging.basicConfig(level=getattr(logging, a.log_level.upper(), logging.INFO), format="%(asctime)s %(levelname)-7s %(message)s")
    try:
        cfg: Config = load(a.config)
        validator = Validator(Path(cfg.contracts_dir) if cfg.contracts_dir else None)
        announce = node_config(cfg.node_id, cfg.poll_s).announce()
        validator.validate("announce", announce)
    except (ConfigError, OSError, ValueError) as e:
        print(f"presence: {e}", file=sys.stderr)
        return 2
    if a.check:
        print(f"node_id {cfg.node_id} (label {cfg.label!r})")
        print(json.dumps(announce))
        return 0
    try:
        secret = Path(cfg.vision_secret_file).read_text(encoding="utf-8").strip()
        probe = VisionProbe(cfg.vision_url, secret, cfg.source_id, cfg.question, cfg.timeout_s)
        clock = Clock()
        will = f"{PREFIX}{cfg.node_id}/status"
        if a.mock:
            bus = MemoryBus(echo=print)
            transport = MemoryTransport(cfg.node_id, bus, clock, will)
        else:
            ca = Path(cfg.creds_dir) / "ca.pem"
            if not ca.is_file():
                raise CredError(f"CA file not found: {ca}")
            user, password = credentials_for(cfg.node_id, cfg.creds_dir, True, env={})     # from the file only, never env
            transport = PahoTransport(cfg.node_id, cfg.broker_host, cfg.broker_port, ca, user, password, will)
    except (OSError, ValueError, CredError) as e:
        print(f"presence: {e}", file=sys.stderr)
        return 2
    node = PresenceNode(cfg.node_id, cfg.poll_s, cfg.stale_after_s, transport, validator, clock)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    transport.start()                                 # connects and reconnects with 1..30 s backoff
    log.info("node %s, source %s, every %d s", cfg.node_id, cfg.source_id, cfg.poll_s)
    try:
        run(node, transport, probe, cfg.poll_s, stop, clock, mock=a.mock)
    finally:
        node.shutdown()                               # publishes `offline` before a clean disconnect
        probe.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
