"""The sim-esp32 in-memory broker harness (MemoryBus + ManualClock) around the presence node."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from presence.engine import PREFIX, MemoryBus, MemoryTransport, Validator  # noqa: E402
from presence.node import PresenceNode  # noqa: E402
from simesp32.clock import ManualClock  # noqa: E402

NODE_ID = "esp32-0123456789ab"
CONTRACTS = Path(__file__).resolve().parents[3] / "contracts"


class Rig:
    def __init__(self, poll_s=45, stale_after_s=105):
        self.clock = ManualClock()
        self.bus = MemoryBus()
        self.transport = MemoryTransport(NODE_ID, self.bus, self.clock, f"{PREFIX}{NODE_ID}/status")
        self.node = PresenceNode(NODE_ID, poll_s, stale_after_s, self.transport, Validator(CONTRACTS), self.clock)
        self.transport.start()

    def log(self, since=0):
        """[(suffix, payload)] of everything published, status as text, others as JSON."""
        out = []
        for _nid, topic, payload, _qos, _retain in self.bus.published[since:]:
            suffix = topic.rsplit("/", 1)[1]
            out.append((suffix, payload.decode() if suffix == "status" else json.loads(payload)))
        return out

    def mark(self):
        return len(self.bus.published)

    def states(self):
        return [p["endpoints"]["presence"]["motion"] for s, p in self.log() if s == "state"]

    def status(self):
        return [p for s, p in self.log() if s == "status"][-1]

    def advance(self, seconds):
        self.clock.advance(seconds)
        self.transport.poll()
        self.node.tick()


@pytest.fixture
def rig():
    return Rig()
