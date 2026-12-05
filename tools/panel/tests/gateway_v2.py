"""Mock gateway for the v2 tests: the HTTP mock of test_panel_bridge plus the admin routes, and a WebSocket server made
with the `websockets` library (the one the real gateway serves with)."""
import json
import queue
import secrets
import threading

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from test_panel_bridge import PASSWORD, MockGateway

ADMIN_PASSWORD = secrets.token_urlsafe(16)


class AdminGateway(MockGateway):
    def __init__(self):
        super().__init__()
        handler = self.server.RequestHandlerClass
        handler.do_PUT = lambda h: h._handle("PUT")
        handler.do_PATCH = lambda h: h._handle("PATCH")
        for d in self.devices:
            d["room"] = "Bedroom"
        self.bodies = []                                  # (method, path, body, user)
        self.admin_tokens = set()
        self.admin_password = ADMIN_PASSWORD
        self.enabled = True
        self.tickets = []
        self.ticket_answer = None
        self.rules = [
            {"rule_id": "ru_00000001", "name": "Night light", "status": "approved", "updated_at": 1,
             "trigger": {"type": "time_of_day", "at": "22:00"},
             "action": {"type": "set_state", "endpoint_id": "ep_00000001", "capability": "power", "value": True}},
            {"rule_id": "ru_00000002", "name": "Old rule", "status": "disabled", "updated_at": 1,
             "trigger": {"type": "schedule", "every_s": 600}, "action": {"type": "notify", "text": "hello"}},
            {"rule_id": "ru_00000003", "name": "From chat", "status": "proposed", "updated_at": 1,
             "trigger": {"type": "device_offline", "endpoint_id": "ep_00000003"},
             "action": {"type": "notify", "text": "offline"}},
        ]
        self.nodes = [
            {"node_id": "esp32-aaaaaaaaaaaa", "status": "online", "endpoints": [{"name": "Bedroom light"}]},
            {"node_id": "esp32-bbbbbbbbbbbb", "status": "pending", "endpoints": [],
             "pending_endpoints": [{"local_id": "ch1", "type": "fan", "capabilities": [{"id": "power"}]}]},
            {"node_id": "esp32-cccccccccccc", "status": "pending", "endpoints": [],
             "pending_endpoints": [{"local_id": "ch1", "type": "lock", "capabilities": [{"id": "lock"}]}]},
        ]
        self.users = [
            {"user_id": "u1", "username": "owner", "role": "admin", "disabled": False},
            {"user_id": "u2", "username": "alice", "role": "member", "disabled": False},
            {"user_id": "u3", "username": "panel", "role": "member", "disabled": False},
            {"user_id": "u4", "username": "panel-admin", "role": "admin", "disabled": False},
        ]
        self.log = [{"id": 7, "ts": 1_700_000_000, "user_id": "u2", "source": "direct", "kind": "set_state",
                     "endpoint_id": "ep_00000001", "capability": "power", "value": False, "status": "done"}]
        self.health = {"nodes": [{"name": "agent", "up": True}, {"name": "vision-node", "up": False}]}

    def answer(self, method, path, body, auth):
        token = auth.removeprefix("Bearer ")
        route, _, query = path.partition("?")
        self.bodies.append((method, path, body, "panel-admin" if token in self.admin_tokens else "other"))
        if route == "/auth/login" and body.get("username") != "panel":
            if body.get("username") in ("panel-admin", "owner") and body.get("password") == self.admin_password:
                status, j = self._tokens()
                self.admin_tokens.add(j["access_token"])
                return status, {**j, "role": "admin"}
            return 401, {"error": "unauthorized"}
        if route == "/auth/login" or route == "/auth/refresh" or token not in self.access:
            return super().answer(method, route, body, auth)
        if route == "/ws/ticket":
            if self.ticket_answer:
                return self.ticket_answer
            ticket = secrets.token_urlsafe(32)
            self.tickets.append(ticket)
            return 200, {"ticket": ticket, "expires_in_s": 30}
        if route == "/system/health":
            return 200, self.health
        if not (route.startswith("/admin") or route.startswith("/automations")):
            return super().answer(method, route, body, auth)
        if token not in self.admin_tokens:
            return 403, {"error": "forbidden"}
        parts = route.strip("/").split("/")
        if route == "/admin/automations/kill-switch":
            if method == "PUT":
                self.enabled = body["automations_enabled"]
            return 200, {"automations_enabled": self.enabled}
        if route == "/automations":
            return 200, self.rules
        if parts[0] == "automations":
            rule = next(r for r in self.rules if r["rule_id"] == parts[1])
            if len(parts) == 2:
                return 200, rule
            if parts[2] == "runs":
                runs = [{"run_id": 1, "rule_id": parts[1], "ts": 1_700_000_000, "outcome": "fired"}]
                return 200, {"items": runs if parts[1] == "ru_00000001" else [], "next_cursor": None}
            rule["status"] = {"disable": "disabled", "approve": "approved"}[parts[2]]
            return 200, rule
        if route == "/admin/nodes":
            return 200, self.nodes
        if parts[:2] == ["admin", "nodes"] and parts[-1] == "identify":
            return 202, {}
        if parts[:2] == ["admin", "nodes"] and parts[-1] == "approve":
            next(n for n in self.nodes if n["node_id"] == parts[2])["pending_endpoints"] = []
            return 200, []
        if route == "/admin/users":
            if method == "POST":
                if any(u["username"] == body["username"] for u in self.users):
                    return 409, {"error": "username_taken"}
                self.users.append({"user_id": "u9", "username": body["username"], "role": body["role"]})
                return 201, self.users[-1]
            return 200, self.users
        if parts[:2] == ["admin", "users"]:
            user = next(u for u in self.users if u["user_id"] == parts[2])
            user.update({k: v for k, v in body.items() if k != "password"})
            return 200, user
        if route == "/admin/action-log":
            return 200, {"items": self.log, "next_cursor": None}
        return 404, {"error": "not_found"}


class WsServer:
    def __init__(self):
        self.connections = []                             # (path, offered subprotocols)
        self.out = queue.Queue()                          # dict to send, ("close", code), ("ping", None)
        self.pongs = 0
        self.server = serve(self._handle, "127.0.0.1", 0, select_subprotocol=lambda c, subs: subs[0] if subs else None,
                            ping_interval=None)
        self.url = f"http://127.0.0.1:{self.server.socket.getsockname()[1]}"
        self.stopped = False
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _handle(self, ws):
        self.connections.append((ws.request.path, ws.request.headers.get("Sec-WebSocket-Protocol")))
        mine = len(self.connections)
        try:
            while not self.stopped and mine == len(self.connections):
                try:
                    item = self.out.get(timeout=0.02)
                except queue.Empty:
                    continue
                if isinstance(item, tuple) and item[0] == "close":
                    ws.close(item[1])
                    return
                if isinstance(item, tuple) and item[0] == "ping":
                    if ws.ping().wait(5):
                        self.pongs += 1
                    continue
                ws.send(json.dumps(item))
        except ConnectionClosed:
            pass

    def state(self, endpoint_id, **values):
        self.out.put({"type": "state", "endpoint_id": endpoint_id, "values": values, "ts": 1_700_000_000})

    def close(self):
        self.stopped = True
        self.server.shutdown()


assert PASSWORD != ADMIN_PASSWORD
