"""Models of tft_panel.ino v2.0. These are Python copies of the sketch's rules, NOT the sketch itself: they test that the
bridge and the rules fit together. Redraw times are estimates [est].

FakeUnoV2   the serial side: 64-byte receive buffer that is not read while drawing, windowed lists, scrolling, probe.
Gesture     the touch state machine (press, drag, hold, tap); its constants are read from the sketch.
"""
import re
from pathlib import Path

from fake_uno import BODY_S, HEADER_S, RX_BUFFER, TILE_S

SKETCH = (Path(__file__).resolve().parents[1] / "firmware" / "tft_panel" / "tft_panel.ino").read_text(encoding="utf-8")
WIN, AROWS = 6, 5
BYTE_S = 10 / 115200


def constant(name):
    return int(re.search(rf"#define {name}\s+(\d+)", SKETCH).group(1))


def table(name):
    return [int(x) for x in re.search(rf"const uint8_t {name}\[\] = \{{([^}}]*)\}}", SKETCH).group(1).split(",")]


class FakeUnoV2:
    def __init__(self, clock):
        self.clock = clock
        self.rx, self.line = bytearray(), bytearray()
        self.busy_until = float("-inf")
        self.dropped, self.closed = 0, False
        self.out = []                                  # (ready at, bytes) from the Uno to the Pi
        self.received = []                             # every complete line it read
        self.screen = "D"                              # D home, S scenes, Y system, A admin
        self.n, self.off, self.gen = {"D": 0, "S": 0}, {"D": 0, "S": 0}, None
        self.rows = {"D": {}, "S": {}}                 # window slot -> (type, state, risk, name) / name
        self.values = {}
        self.wait = {"D": False, "S": False}
        self.admin_list, self.admin_msg, self.admin_title = False, "", ""
        self.admin_rows, self.admin_total, self.admin_off, self.admin_gen = {}, 0, 0, 0
        self.toasts = []
        self.live = None
        self.probe = None                              # (number, drawn)

    # ---- the port as the bridge sees it ----
    def _ready(self):
        return bool(self.out) and self.out[0][0] <= self.clock()

    @property
    def in_waiting(self):
        self._run()
        return len(self.out[0][1]) if self._ready() else 0

    def read(self, _n):
        self._run()
        return self.out.pop(0)[1] if self._ready() else b""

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
        while self.rx:
            self.busy_until = float("-inf")
            self._run()

    # ---- the Uno talking ----
    def say(self, line, after=0.0):
        at = max(self.clock(), self.busy_until) + after + (len(line) + 1) * BYTE_S
        self.out.append((at, (line + "\n").encode()))

    def boot(self):
        self.say("HELLO panel1 v2")
        self.say("SYNC")

    def tap(self, kind, slot):
        self.say(f"A {kind} {self.off['D' if kind == 'T' else 'S'] + slot} {self.gen}")

    def scroll(self, kind, step):
        """What scroll() does: shift the rows kept, blank the new ones, then ask."""
        total, old = self.n[kind], self.off[kind]
        new = min(max(0, old + step), (total + 2) // 3 * 3 - WIN)
        if total <= WIN or new == old:
            return
        by = new - old
        self.rows[kind] = {s - by: v for s, v in self.rows[kind].items() if 0 <= s - by < WIN}
        if kind == "D":
            self.values = {s - by: v for s, v in self.values.items() if 0 <= s - by < WIN}
        self.off[kind], self.wait[kind] = new, True
        self.busy_until = self.clock() + WIN * TILE_S
        self.say(f"W {kind} {new}")                    # only after drawing

    def open_admin(self):
        self.screen, self.admin_list, self.admin_msg = "A", False, "Wait..."
        self.say("N")

    def leave_admin(self, to="D"):
        self.screen, self.admin_list = to, False
        self.say("X")

    def keys(self, text):
        for k in text:
            self.say(f"K {k}")

    def press(self, slot, hold=False):
        self.say(f"{'H' if hold else 'R'} {slot} {self.admin_gen}")

    def find_row(self, text):
        """Admin: the slot whose row contains `text`, scrolling not included."""
        return next(s for s, (_, t) in sorted(self.admin_rows.items()) if text in t)

    # ---- the sketch reading ----
    def _run(self):
        if self.clock() < self.busy_until:
            return
        cost, drew = 0.0, False
        while self.rx:
            byte = self.rx.pop(0)
            if byte != 10:
                if len(self.line) < 47:
                    self.line.append(byte)
                continue
            text = self.line.decode("ascii", "replace")
            self.line.clear()
            self.received.append(text)
            c, d = self._handle(text)
            cost += c
            drew = drew or d
        if cost:
            self.busy_until = self.clock() + cost
        if self.probe is not None and drew:
            self.say(f"PONG {self.probe} 1")           # after the redraw
            self.probe = None

    def _handle(self, text):
        """-> (redraw time, a device tile was drawn)"""
        parts = text.split()
        if not parts:
            return 0.0, False
        cmd = parts[0]

        def num(i):
            return int(parts[i]) if len(parts) > i and parts[i].isdigit() else 0

        if cmd == "PING":
            if num(1):
                self.probe = num(1)
            else:
                self.say("PONG")
        elif cmd in ("DN", "SN"):
            kind = cmd[0]
            if cmd == "DN":
                self.gen = num(2)
            n, off = min(num(1), 255), num(3 if cmd == "DN" else 2)
            self.wait[kind] = False
            changed = off != self.off[kind] or n != self.n[kind]
            if off != self.off[kind]:
                self.rows[kind], self.off[kind] = {}, off
                if kind == "D":
                    self.values = {}
            if changed:
                self.n[kind] = n
                self.rows[kind] = {s: v for s, v in self.rows[kind].items() if off + s < n}
                return (BODY_S if self.screen == kind else 0.0), False
        elif cmd == "D" and len(parts) >= 5:
            slot = num(1)
            new = (parts[2], parts[3], parts[4], " ".join(parts[5:])[:11])
            if not self.wait["D"] and slot < WIN and self.rows["D"].get(slot) != new:
                self.rows["D"][slot] = new
                return (TILE_S, True) if self.screen == "D" else (0.0, False)
        elif cmd == "V":
            slot, new = num(1), parts[2][:6] if len(parts) > 2 else ""
            if not self.wait["D"] and slot < WIN and self.values.get(slot, "") != new:
                self.values[slot] = new
                return (TILE_S, True) if self.screen == "D" else (0.0, False)
        elif cmd == "S" and len(parts) >= 3:
            if not self.wait["S"] and num(1) < WIN:
                self.rows["S"][num(1)] = " ".join(parts[2:])[:11]
        elif cmd == "Y":
            self.live = None if len(parts) < 6 else parts[5] == "1"
        elif cmd == "TOAST":
            self.toasts.append(text[6:])
            return HEADER_S, False
        elif self.screen != "A":
            return 0.0, False
        elif cmd == "AK":
            self.admin_list, self.admin_msg, self.admin_rows = False, text[3:], {}
            return TILE_S, False
        elif cmd == "AS":
            if not self.admin_list:
                self.admin_list, self.admin_rows = True, {}
            self.admin_total, self.admin_off, self.admin_gen = num(1), num(2), num(3)
            self.admin_title = " ".join(parts[4:])
            return TILE_S, False
        elif cmd == "AR" and self.admin_list and len(parts) >= 3:
            self.admin_rows[num(1)] = (parts[2], text.split(" ", 3)[3] if len(parts) > 3 else "")
            return TILE_S, False
        return 0.0, False

    def tiles(self):
        """Names on the Home screen, slot order ('' = blank)."""
        return [self.rows["D"][s][3] if s in self.rows["D"] else "" for s in range(WIN)]


class Gesture:
    """pollTouch(): feed one reading at a time as (milliseconds, x, y) or (milliseconds, None, None)."""
    DRAG_PX, RELEASE_MS, HOLD_MS = constant("DRAG_PX"), constant("RELEASE_MS"), 1000

    def __init__(self, hit, scrollable=True, is_hold=lambda i: False):
        self.hit, self.scrollable, self.is_hold = hit, scrollable, is_hold
        self.down, self.pc, self.events = False, 0, []

    def read(self, now, x, y):
        if x is not None:
            self.seen = now
            if not self.down:
                self.pc += 1
                if self.pc < 2:
                    return
                self.down, self.id, self.at, self.held, self.drag, self.dragn = True, self.hit(x, y), now, False, False, 0
                self.px, self.py, self.y0 = x, y, y
                return
            self.px, self.py = x, y
            if not self.drag and not self.held and self.scrollable:
                if abs(y - self.y0) < self.DRAG_PX:
                    self.dragn = 0
                else:
                    self.dragn += 1
                    if self.dragn >= 2:
                        self.drag = True
            if (not self.drag and not self.held and self.is_hold(self.id) and now - self.at >= self.HOLD_MS
                    and self.hit(x, y) == self.id):
                self.held = True
                self.events.append(("hold", self.id))
        elif not self.down:
            self.pc = 0
        elif now - self.seen > self.RELEASE_MS:
            self.down, self.pc = False, 0
            if self.drag:
                dy = self.py - self.y0
                step = 6 if abs(dy) > 100 else 3
                self.events.append(("scroll", -step if dy > 0 else step))
            elif not self.held and self.id is not None and self.hit(self.px, self.py) == self.id and not self.is_hold(self.id):
                self.events.append(("tap", self.id))
