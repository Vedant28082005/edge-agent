"""Gateway WebSocket for the panel bridge (gateway.yaml /ws, /ws/ticket). Standard library only: nothing to install.

`EventStream.poll()` is called from the bridge's one thread. It mints the ticket there (so the bridge's tokens are only
ever used by one thread), then a reader thread connects and queues what arrives. The ticket goes in the
Sec-WebSocket-Protocol header, never in the URL, and neither it nor a message body is logged.
"""
import base64
import hashlib
import json
import logging
import os
import queue
import socket
import ssl
import struct
import threading
import time
import urllib.parse

log = logging.getLogger("panel")

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 1_000_000
CONNECT_TIMEOUT_S = 6.0
IDLE_TIMEOUT_S = 45.0          # the gateway's server pings every 20 s: this long with nothing means a dead link
STABLE_S = 30.0                # a connection that lasted this long resets the back-off
BACKOFF_MIN_S, BACKOFF_MAX_S, LIMITED_MIN_S = 1.0, 60.0, 5.0
EXPIRY_RECONNECT_S = 0.2       # 4401 after a stable connection is the access token expiring: come straight back


class WsClosed(Exception):
    def __init__(self, code=None):
        super().__init__(f"closed ({code})")
        self.code = code


class RateLimited(Exception):
    """POST /ws/ticket answered 429."""

    def __init__(self, retry_after=None):
        super().__init__("rate limited")
        self.retry_after = retry_after


class WsClient:
    """Client side of RFC 6455: text messages in, pings answered. Nothing but pong and close is ever sent."""

    def __init__(self, base_url, ticket, timeout=CONNECT_TIMEOUT_S, idle=IDLE_TIMEOUT_S):
        u = urllib.parse.urlsplit(base_url)
        secure = u.scheme == "https"
        port = u.port or (443 if secure else 80)
        sock = socket.create_connection((u.hostname, port), timeout=timeout)
        try:
            if secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((f"GET {u.path.rstrip('/')}/ws HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                          f"Sec-WebSocket-Protocol: edge-ticket.{ticket}\r\n\r\n").encode("ascii"))
            self.sock, self.buf = sock, b""
            head = self._until(b"\r\n\r\n", 16384).decode("latin-1").split("\r\n")
            status = head[0].split()
            if len(status) < 2 or status[1] != "101":
                raise OSError(f"websocket upgrade refused ({status[1] if len(status) > 1 else '?'})")
            headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in head[1:] if h)}
            want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            if headers.get("sec-websocket-accept") != want:
                raise OSError("websocket upgrade: bad accept key")
            sock.settimeout(idle)
        except BaseException:
            sock.close()
            raise

    def _fill(self):
        data = self.sock.recv(4096)
        if not data:
            raise WsClosed(None)
        self.buf += data

    def _until(self, mark, limit):
        while mark not in self.buf:
            if len(self.buf) > limit:
                raise OSError("websocket upgrade: header too long")
            self._fill()
        head, self.buf = self.buf.split(mark, 1)
        return head

    def _exact(self, n):
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, opcode, payload=b""):
        payload = payload[:125]
        mask = os.urandom(4)
        self.sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask
                          + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self):
        """-> the next text message. Raises WsClosed (with the close code) or OSError."""
        parts, kind = [], None
        while True:
            first, second = self._exact(2)
            fin, opcode, length = first & 0x80, first & 0x0F, second & 0x7F
            if second & 0x80:
                raise OSError("websocket: the server masked a frame")
            if length == 126:
                length = struct.unpack(">H", self._exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._exact(8))[0]
            if length + sum(map(len, parts)) > MAX_MESSAGE:
                raise OSError("websocket: message too large")
            data = self._exact(length)
            if opcode == 0x8:
                code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else None
                try:
                    self._send(0x8, data[:2])
                except OSError:
                    pass
                raise WsClosed(code)
            if opcode == 0x9:
                self._send(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                parts, kind = [data], opcode
            elif opcode == 0x0 and kind is not None:
                parts.append(data)
            else:
                raise OSError("websocket: unexpected frame")
            if fin:
                if kind == 0x1:
                    return b"".join(parts).decode("utf-8", "replace")
                parts, kind = [], None

    def close(self):
        for step in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.sock.close):
            try:
                step()
            except OSError:
                pass


class EventStream:
    """One socket at a time, reconnected with back-off. `live` is true between "open" and "closed"."""

    def __init__(self, base_url, ticket, clock=time.monotonic, connect=WsClient, down=(Exception,)):
        self.base, self.ticket, self.clock, self.connect = base_url, ticket, clock, connect
        self.down = down                       # what ticket() may raise when the gateway is unavailable
        self.q = queue.Queue()
        self.live = False
        self.delay = 0.0
        self.next_try = clock()
        self.opened_at = None
        self.generation = 0
        self.busy = False                      # a reader thread exists
        self.client = None

    def _reader(self, generation, ticket):
        client, code = None, None
        try:
            client = self.connect(self.base, ticket)
            if generation != self.generation:
                return
            self.client = client
            self.q.put((generation, "open", None, None))
            while generation == self.generation:
                text = client.recv()
                at = self.clock()
                try:
                    msg = json.loads(text)
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict):
                    self.q.put((generation, "message", at, msg))
        except WsClosed as e:
            code = e.code
        except (OSError, ValueError) as e:
            log.debug("websocket: %s", type(e).__name__)
        finally:
            if client is not None:
                client.close()
            self.q.put((generation, "closed", None, code))

    def _wait(self, code, retry_after=None):
        stable = self.opened_at is not None and self.clock() - self.opened_at >= STABLE_S
        if stable:
            self.delay = 0.0
        if code == 4429:
            self.delay = min(max(LIMITED_MIN_S, self.delay * 2, retry_after or 0), BACKOFF_MAX_S)
        elif code == 4401 and stable:
            self.next_try = self.clock() + EXPIRY_RECONNECT_S
            return
        else:
            self.delay = min(max(BACKOFF_MIN_S, self.delay * 2), BACKOFF_MAX_S)
        self.next_try = self.clock() + self.delay

    def poll(self):
        """-> [("open", None, None) | ("message", received_at, dict) | ("closed", None, close code)]"""
        if not self.busy and self.clock() >= self.next_try:
            try:
                ticket = self.ticket()
            except RateLimited as e:
                self.opened_at = None
                self._wait(4429, e.retry_after)
            except self.down as e:
                log.debug("no websocket ticket: %s", type(e).__name__)
                self.opened_at = None
                self._wait(None)
            else:
                self.busy, self.opened_at = True, None
                self.generation += 1
                threading.Thread(target=self._reader, args=(self.generation, ticket), daemon=True).start()
        out = []
        while True:
            try:
                generation, what, at, data = self.q.get_nowait()
            except queue.Empty:
                return out
            if generation != self.generation:
                continue
            if what == "open":
                self.live, self.opened_at = True, self.clock()
                log.info("websocket open: live updates")
            elif what == "closed":
                if self.live:
                    log.warning("websocket closed (%s): polling until it is back", data)
                self.live, self.busy, self.client = False, False, None
                self._wait(data)
            out.append((what, at, data))

    def close(self):
        self.generation += 1
        if self.client is not None:
            self.client.close()
        self.live, self.busy, self.client = False, False, None
        self.next_try = self.clock()
