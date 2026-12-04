"""A serial port that behaves like the Uno running tft_panel.ino v1: a 64-byte receive buffer that nobody reads
while the TFT is being redrawn. Bytes that do not fit are lost, so lines vanish or run into each other.

Only what decides a device tile is modelled (DN, D, V, parsed like the sketch). Redraw times are estimates [est].
"""
RX_BUFFER = 64
TILE_S, BODY_S, HEADER_S = 0.040, 0.250, 0.015      # one tile, the whole body, the header [est]
MAXDEV = 12


class FakeUno:
    def __init__(self, clock):
        self.clock = clock
        self.rx, self.line = bytearray(), bytearray()
        self.busy_until = float("-inf")
        self.dropped = 0
        self.n, self.gen = 0, None
        self.state, self.value = {}, {}              # tile index -> state byte / value text
        self.incoming, self.closed = [], False

    # ---- the port as the bridge sees it ----
    @property
    def in_waiting(self):
        return len(self.incoming[0]) if self.incoming else 0

    def read(self, _n):
        return self.incoming.pop(0) if self.incoming else b""

    def write(self, data):
        self._run()
        for byte in data:
            if len(self.rx) < RX_BUFFER:
                self.rx.append(byte)
            else:
                self.dropped += 1
            self._run()

    def close(self):
        self.closed = True

    def settle(self):
        """Let the sketch finish whatever is buffered."""
        while self.rx:
            self.busy_until = float("-inf")
            self._run()

    # ---- the sketch ----
    def _run(self):
        if self.clock() < self.busy_until:
            return
        cost = 0.0
        while self.rx:                               # loop(): feed() everything, then redraw()
            byte = self.rx.pop(0)
            if byte != 10:
                if len(self.line) < 47:
                    self.line.append(byte)
                continue
            cost += self._handle(self.line.decode("ascii", "replace"))
            self.line.clear()
        if cost:
            self.busy_until = self.clock() + cost

    def _handle(self, text):
        """-> redraw time this line causes."""
        parts = text.split()
        if not parts:
            return 0.0

        def num(i):
            return int(parts[i]) if len(parts) > i and parts[i].isdigit() else 0

        if parts[0] == "DN":
            n, self.gen = min(num(1), MAXDEV), num(2)
            for i in range(n, MAXDEV):
                self.state.pop(i, None)
            if n != self.n:
                self.n = n
                return BODY_S
        elif parts[0] == "D" and len(parts) >= 5 and num(1) < self.n:
            i, new = num(1), parts[3][0]
            if self.state.get(i) != new:
                self.state[i] = new
                return TILE_S
        elif parts[0] == "V" and len(parts) >= 2 and num(1) < self.n:
            i, new = num(1), parts[2][:6] if len(parts) > 2 else ""
            if self.value.get(i, "") != new:
                self.value[i] = new
                return TILE_S
        elif parts[0] == "TOAST":
            return HEADER_S
        return 0.0

    def tiles(self):
        """What the screen shows: '1', '0' or 'OFFLINE' (the sketch draws OFFLINE for any other state byte)."""
        return [s if (s := self.state.get(i)) in ("0", "1") else "OFFLINE" for i in range(self.n)]
