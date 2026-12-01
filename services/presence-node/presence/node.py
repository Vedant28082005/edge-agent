"""The hub node: one endpoint `presence` (type sensor) with one capability `motion` (bool, sensor). No actuator, so there is
nothing an automation or the assistant could set.

"Unknown" has no bool value, so it is said with the node status:
  * we know       -> status `online`, state {motion: true|false}
  * we do not     -> status `offline`, NO state is published (never a made-up false), the announce is still published
The hub then shows the sensor offline and the readers (rule conditions, chat) treat an offline sensor as unknown.
This is the one deliberate departure from the connect lifecycle in contracts/mqtt.md ("publish status online"): a connected
node with nothing to say reports offline. Process death or broker loss sends the LWT `offline` as for any node."""
from __future__ import annotations

from . import __version__
from .engine import Clock, Node, Validator, _node
from .vision import NO, NO_NEWS, UNREACHABLE, YES

ENDPOINT, CAPABILITY = "presence", "motion"
HW, FW = "vision-node", f"presence-{__version__}"          # never mistaken for a real board


def node_config(node_id: str, poll_s: int):
    """Announce through the engine's loader, which applies the hub's cross-field rules. interval_s = the poll period, so the
    hub flags the value stale after 3 missed polls."""
    return _node({"node_id": node_id, "hw": HW, "fw": FW, "failsafe_after_s": 0, "heartbeat_s": 86400,
                  "endpoints": [{"local_id": ENDPOINT, "type": "sensor",
                                 "capabilities": [{"id": CAPABILITY, "interval_s": poll_s}]}]}, 0)


class PresenceNode(Node):
    def __init__(self, node_id: str, poll_s: int, stale_after_s: float, transport, validator: Validator, clock: Clock | None = None):
        super().__init__(node_config(node_id, poll_s), transport, validator, clock)
        self.stale_after_s = stale_after_s
        self.reading: bool | None = None          # None = unknown
        self.read_at: float | None = None         # monotonic time of the last real answer
        self.boot()
        self.next_sample.clear()                  # the engine's random sensor generator must never produce a value
        self.gens.clear()
        self.values[ENDPOINT] = {}

    # ------------------------------------------------------------------------------------------------ knowledge
    @property
    def known(self) -> bool:
        return self.reading is not None

    def apply(self, result: str) -> None:
        """Feed one VisionProbe result."""
        with self.lock:
            now = self.clock.monotonic()
            if result in (YES, NO):
                self.read_at = now
                self._become(result == YES)
            elif result == UNREACHABLE:
                self._become(None)
            elif result == NO_NEWS:               # busy / unsure: keep the last answer, but not for ever
                self.expire()

    def expire(self) -> None:
        with self.lock:
            if self.known and (self.read_at is None or self.clock.monotonic() - self.read_at > self.stale_after_s):
                self._become(None)

    def _become(self, value: bool | None) -> None:
        was_known = self.known
        if value != self.reading:
            self.log.info("presence %s", "unknown" if value is None else ("yes" if value else "no"))
        self.reading = value
        self.values[ENDPOINT] = {} if value is None else {CAPABILITY: value}
        if not self.link_up:
            return
        if value is None:
            if was_known:
                self._publish_status("offline")
            return
        self._publish_state()                     # state BEFORE online: the hub must never show an old value as current
        if not was_known:
            self._publish_status("online")

    # ------------------------------------------------------------------------------------------------ engine overrides
    def on_connect(self):
        if self.stopped:
            return
        with self.lock:
            if self.stopped:
                return
            self.link_up = True
            self.lost_since = None
            self.connected_at = self.clock.monotonic()
            self.expire()
            if self.known:
                self._publish_state()
            self._publish_status("online" if self.known else "offline")
            self._publish_announce()
            self.t.subscribe(self.base + "cmd", 1)

    def _publish_state(self):
        if self.known:                            # unknown never reaches the state topic
            super()._publish_state()

    def tick(self):
        super().tick()
        self.expire()
