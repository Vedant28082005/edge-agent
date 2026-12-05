"""The Admin tab: PIN, lockout, auto-lock, token drop, the screens and their actions, and the two setup commands."""
import logging
import secrets
from pathlib import Path

import pytest

import panel_admin as pa
import panel_bridge as pb
from fake_uno_v2 import FakeUnoV2
from gateway_v2 import ADMIN_PASSWORD, AdminGateway
from test_panel_bridge import PASSWORD, Clock, backend

PIN = "".join(secrets.choice("0123456789") for _ in range(6))
WRONG = PIN[:-1] + str((int(PIN[-1]) + 1) % 10)
HASH = pa.hash_pin(PIN)


@pytest.fixture(autouse=True)
def fixed_clock_text(monkeypatch):
    monkeypatch.setattr(pb.time, "strftime", lambda *_: "12:00")


@pytest.fixture
def gw():
    g = AdminGateway()
    yield g
    g.close()


@pytest.fixture
def clock():
    return Clock()


def run(bridge, clock, seconds=1.0, step_s=0.05):
    for _ in range(int(round(seconds / step_s))):
        clock.t += step_s
        bridge.step()


class Rig:
    def __init__(self, gw, clock, tmp_path, admin_password=ADMIN_PASSWORD, pin_hash=HASH, setup=True):
        self.gw, self.clock = gw, clock
        if setup:
            (tmp_path / pa.PIN_FILE).write_text(pin_hash)
            (tmp_path / pa.PASSWORD_FILE).write_text(admin_password)
        self.dir = tmp_path
        self.admin = pb.make_admin(gw.url, str(tmp_path), str(tmp_path), clock=clock, timeout=3.0)
        self.bridge = pb.Bridge(backend(gw, clock), clock=clock, gen=0, sleep=clock.sleep, admin=self.admin)
        self.uno = FakeUnoV2(clock)
        self.bridge.attach(self.uno)
        self.bridge.step()
        clock.t += pb.SYNC_MIN_S
        self.uno.boot()
        self.run()

    def run(self, seconds=1.0):
        run(self.bridge, self.clock, seconds)

    def open(self):
        self.uno.open_admin()
        self.run()

    def enter(self, pin):
        self.uno.keys(pin + ">")
        self.run()

    def unlock(self):
        self.open()
        self.enter(PIN)
        assert self.uno.admin_list, self.uno.admin_msg

    def row(self, text):
        """Scroll until a row with `text` shows; -> its slot."""
        for off in range(0, 60, 3):
            self.uno.say(f"W A {off}")
            self.run()
            for slot, (_, t) in sorted(self.uno.admin_rows.items()):
                if text in t:
                    return slot
        raise AssertionError(f"no row {text!r}: {self.uno.admin_rows}")

    def tap(self, text):
        self.uno.press(self.row(text))
        self.run()

    def hold(self, text):
        self.uno.press(self.row(text), hold=True)
        self.run()

    def screen(self):
        return " | ".join(t for _, (_, t) in sorted(self.uno.admin_rows.items()))

    def writes(self):
        return [(m, p, b, u) for m, p, b, u in self.gw.bodies if m != "GET" and not p.startswith("/auth")]

    def admin_logins(self):
        return sum(1 for m, p, b, u in self.gw.bodies if p == "/auth/login" and b.get("username") == "panel-admin")


@pytest.fixture
def rig(gw, clock, tmp_path):
    return Rig(gw, clock, tmp_path)


# ---- PIN ----
def test_hash_is_salted_and_checks():
    assert pa.hash_pin(PIN) != pa.hash_pin(PIN) and PIN not in HASH
    assert pa.check_pin(PIN, HASH) and not pa.check_pin(WRONG, HASH)
    for bad in ("", "scrypt$1$2", "md5$1$1$1$00$00", "scrypt$999999999$8$1$00$" + "00" * 32, "scrypt$16384$8$1$zz$zz"):
        assert not pa.check_pin(PIN, bad)


@pytest.mark.parametrize("pin,ok", [("1234", True), ("12345678", True), ("123", False), ("123456789", False),
                                    ("12a4", False), ("١٢٣٤", False)])
def test_pin_rules(pin, ok):
    assert pa.valid_pin(pin) is ok


def test_locked_tab_shows_a_keypad_and_asks_the_gateway_nothing(rig, gw):
    rig.open()
    assert not rig.uno.admin_list and rig.uno.admin_msg == "Enter PIN" and rig.admin_logins() == 0


def test_right_pin_logs_in_as_panel_admin(rig):
    rig.unlock()
    assert rig.admin_logins() == 1 and rig.admin.be.access and "AUTOMATIONS ON" in rig.screen()


def test_wrong_pin_never_logs_in(rig):
    rig.open()
    rig.enter(WRONG)
    assert rig.uno.admin_msg == "Wrong PIN (4 left)" and rig.admin_logins() == 0 and rig.admin.be.access is None


def test_short_entry_is_not_a_try(rig):
    rig.open()
    for _ in range(7):
        rig.enter("12")
    assert rig.uno.admin_msg == "4 to 8 digits" and rig.admin.lockout.fails == 0


def test_backspace(rig):
    rig.open()
    rig.uno.keys(PIN[:3] + "9<" + PIN[3:] + ">")
    rig.run()
    assert rig.uno.admin_list


def test_five_wrong_lock_for_5_minutes_then_10(rig, clock):
    rig.open()
    for _ in range(5):
        rig.enter(WRONG)
    assert rig.uno.admin_msg.startswith("Locked ") and rig.admin.lockout.remaining() == pytest.approx(300, abs=3)
    rig.enter(PIN)                                          # even the right one is refused while locked
    assert not rig.uno.admin_list and rig.admin_logins() == 0
    before = rig.uno.admin_msg
    rig.run(3)
    assert rig.uno.admin_msg != before                      # it counts down
    clock.t += 300
    rig.run()
    assert rig.uno.admin_msg == "Enter PIN"
    for _ in range(5):
        rig.enter(WRONG)
    assert rig.admin.lockout.remaining() == pytest.approx(600, abs=3)
    clock.t += 600
    rig.enter(PIN)
    assert rig.uno.admin_list and rig.admin.lockout.level == 0


def test_lockout_survives_a_restart(tmp_path, clock):
    path = str(tmp_path / "lockout.json")
    first = pa.Lockout(path, clock)
    for _ in range(3):
        first.failed()
    second = pa.Lockout(path, clock)
    assert second.tries_left() == 2
    second.failed()
    second.failed()
    clock.t += 100
    third = pa.Lockout(path, clock)                         # a restart starts the lockout again, never shortens it
    assert third.remaining() == pytest.approx(300) and third.level == 1


def test_broken_lockout_file_is_not_fatal(tmp_path):
    path = tmp_path / "lockout.json"
    path.write_text("[1")
    assert pa.Lockout(str(path)).tries_left() == 5


# ---- locking ----
@pytest.mark.parametrize("how", ["idle", "leave", "tile tap", "scroll", "button", "uno reboot", "replug"])
def test_lock_drops_the_token(rig, gw, clock, how):
    rig.unlock()
    token = rig.admin.be.access
    assert token
    if how == "idle":
        clock.t += pa.IDLE_LOCK_S
    elif how == "leave":
        rig.uno.leave_admin()
    elif how == "tile tap":
        rig.uno.say(f"A T 0 {rig.uno.gen}")                 # the X was lost, but a tap on a tile means another tab
    elif how == "scroll":
        rig.uno.say("W D 0")
    elif how == "button":
        rig.uno.say("Q")
    elif how == "uno reboot":
        rig.uno.boot()
    else:
        rig.bridge.attach(rig.uno)
    rig.run()
    be = rig.admin.be
    assert not rig.admin.unlocked and be.access is None and be.refresh_tok is None
    if how in ("idle", "button"):
        assert not rig.uno.admin_list and rig.uno.admin_msg == "Enter PIN"
    rig.uno.say(f"H 0 {rig.uno.admin_gen}")                 # a late hold does nothing
    rig.run()
    assert gw.enabled is True


def test_activity_keeps_it_unlocked(rig, clock):
    rig.unlock()
    for _ in range(4):
        clock.t += pa.IDLE_LOCK_S - 5
        rig.uno.say("W A 0")
        rig.run()
    assert rig.admin.unlocked


def test_half_typed_pin_is_forgotten_after_a_minute(rig, clock):
    rig.open()
    rig.uno.keys(PIN[:3])
    rig.run()
    clock.t += pa.IDLE_LOCK_S
    rig.run()
    rig.uno.keys(PIN[3:] + ">")
    rig.run()
    assert not rig.admin.unlocked


def test_locked_ignores_rows_and_scrolls(rig, gw):
    rig.open()
    rig.uno.say("H 0 0")
    rig.uno.say("R 2 0")
    rig.uno.say("W A 3")
    rig.run()
    assert not rig.writes() and rig.admin_logins() == 0


# ---- what it does ----
def test_kill_switch_needs_a_hold(rig, gw):
    rig.unlock()
    rig.tap("AUTOMATIONS ON")
    assert gw.enabled is True and rig.uno.toasts[-1] == "Hold to confirm"
    rig.hold("AUTOMATIONS ON")
    assert gw.enabled is False and "AUTOMATIONS OFF" in rig.screen()
    assert rig.writes() == [("PUT", "/admin/automations/kill-switch", {"automations_enabled": False}, "panel-admin")]


def test_stale_row_generation_does_nothing(rig, gw):
    rig.unlock()
    rig.uno.say(f"H 0 {(rig.uno.admin_gen - 1) % 256}")
    rig.run()
    assert gw.enabled is True and rig.uno.toasts[-1] == "Refreshed" and not rig.writes()


def test_rules_show_the_last_outcome_and_pause(rig, gw):
    rig.unlock()
    rig.tap("Automations")
    assert "fired" in rig.screen() and "never ran" in rig.screen()
    rig.tap("Night light")
    assert "When: at 22:00" in rig.screen() and "Do: Bedroom light on" in rig.screen()
    rig.hold("Hold: Pause")
    assert gw.rules[0]["status"] == "disabled" and "Hold: Resume" in rig.screen()
    rig.hold("Hold: Resume")
    assert gw.rules[0]["status"] == "approved"
    assert [p for _, p, _, _ in rig.writes()] == ["/automations/ru_00000001/disable", "/automations/ru_00000001/approve"]


def test_a_proposed_rule_cannot_be_approved_on_the_panel(rig, gw):
    rig.unlock()
    rig.tap("Automations")
    rig.tap("From chat")
    assert "Review in dashboard" in rig.screen() and "Resume" not in rig.screen()
    rig.tap("Review in dashboard")
    assert rig.uno.toasts[-1] == "Use dashboard" and not rig.writes()


def test_back(rig):
    rig.unlock()
    rig.tap("Automations")
    rig.uno.say("G")
    rig.run()
    assert "AUTOMATIONS ON" in rig.screen()


def test_approve_a_pending_device_with_a_generated_name(rig, gw):
    gw.devices.append({"endpoint_id": "ep_00000005", "name": "Fan", "type": "fan", "room": "Bedroom", "online": True})
    rig.unlock()
    rig.tap("Pending devices (2)")
    rig.tap("Fan (power)")
    rig.hold("Hold: Find")
    rig.tap("Approve: pick a room")
    rig.tap("Bedroom")
    assert "Name: Fan 2" in rig.screen() and "Room: Bedroom" in rig.screen()
    rig.tap("Hold: Approve")
    assert not [p for _, p, _, _ in rig.writes() if p.endswith("approve")]
    rig.hold("Hold: Approve")
    approve = next(b for _, p, b, _ in rig.writes() if p == "/admin/nodes/esp32-bbbbbbbbbbbb/approve")
    assert approve == {"endpoints": [{"local_id": "ch1", "name": "Fan 2", "room": "Bedroom"}]}
    assert rig.uno.admin_title == "Pending" and "Fan (power)" not in rig.screen()
    assert ("POST", "/admin/nodes/esp32-bbbbbbbbbbbb/identify") in [(m, p) for m, p, _, _ in rig.writes()]


def test_a_pending_lock_is_for_the_dashboard(rig, gw):
    rig.unlock()
    rig.tap("Pending devices")
    rig.tap("Lock (lock)")
    assert "Lock: use dashboard" in rig.screen() and "Approve" not in rig.screen()


def test_find_a_device(rig, gw):
    rig.unlock()
    rig.tap("Devices")
    rig.hold("Bedroom light")
    assert [p for _, p, _, _ in rig.writes()] == ["/admin/nodes/esp32-aaaaaaaaaaaa/identify"]


def test_users_pause_and_resume_only(rig, gw):
    rig.unlock()
    rig.tap("Users")
    rig.hold("alice")
    assert gw.users[1]["disabled"] is True and "paused" in rig.screen()
    rig.hold("alice")
    assert gw.users[1]["disabled"] is False
    for name in ("owner", "panel ", "panel-admin"):
        rig.hold(name)
        rig.tap(name)
        assert rig.uno.toasts[-1] == "Use dashboard"
    assert [(m, p, b) for m, p, b, _ in rig.writes()] == [("PATCH", "/admin/users/u2", {"disabled": True}),
                                                          ("PATCH", "/admin/users/u2", {"disabled": False})]


def test_activity_is_in_words(rig, gw):
    rig.unlock()
    rig.tap("Activity")
    assert f"{pa.hhmm(1_700_000_000)} Bedroom light turned off" in rig.screen()


def test_say_action():
    names, scenes = {"ep_1": "Test light"}, {"sc_1": "Night"}
    entry = {"kind": "set_state", "endpoint_id": "ep_1", "capability": "power", "value": False, "status": "done", "ts": 0}
    assert pa.say_action(entry, names, scenes).endswith("Test light turned off")
    assert pa.say_action({**entry, "status": "failed"}, names, scenes).endswith(" - failed")
    assert pa.say_action({"kind": "run_scene", "scene_id": "sc_1", "ts": 0}, names, scenes).endswith("Night scene run")
    long = pa.say_action({**entry, "status": "blocked"}, {"ep_1": "X" * 80}, scenes)
    assert len(long) == pa.SMALL_W and long.endswith(" - blocked")


def test_health_without_the_new_fields(rig):
    rig.unlock()
    rig.tap("System health")
    assert "agent" in rig.screen() and "DOWN" in rig.screen() and "LLM" not in rig.screen()


def test_health_with_the_3_1_0_fields(rig, gw):
    gw.health["admin"] = {"llm": {"ok": True, "latency_ms": 850}, "db": {"bytes": 12_000_000, "wal_bytes": 500_000},
                          "vision": {"ok": True}, "speech": {"ok": None},
                          "nodes": {"total": 4, "online": 3, "stale": ["Fan"]},
                          "disk": {"brain_pct": 41, "vlmpi_pct": None}, "backup": {"last_ok_ts": None, "age_hours": None},
                          "automations": {"enabled": True}}
    rig.unlock()
    rig.tap("System health")
    for text in ("OK, 850 ms", "3 of 4 online", "41% used", "none yet", "12.0 MB"):
        rig.row(text)


# ---- health colours ----
REPO = Path(__file__).resolve().parents[3]
GATEWAY_OPS = REPO / "services" / "gateway" / "gateway" / "ops.py"
DASHBOARD = REPO / "dashboard" / "src" / "views" / "System.tsx"


def colour(group, **values):
    """The colour of the single row that one health group gives: g green, o amber, r red."""
    rows = pa.AdminUI._health_admin({group: values}, lambda label, ok, text: ok)
    assert len(rows) == 1
    return rows[0]


def test_health_limits_are_pinned():
    assert (pa.WARN_PCT, pa.CRITICAL_PCT, pa.BACKUP_WARN_H, pa.BACKUP_CRITICAL_H) == (80, 90, 26, 50)


@pytest.mark.skipif(not GATEWAY_OPS.is_file(), reason="this checkout has no gateway/ops.py (before v27)")
def test_disk_limits_are_the_gateways():
    assert f"\nWARN_PCT, CRITICAL_PCT = {pa.WARN_PCT}, {pa.CRITICAL_PCT}\n" in GATEWAY_OPS.read_text(encoding="utf-8")


@pytest.mark.skipif(not DASHBOARD.is_file(), reason="this checkout has no dashboard System page (before v27)")
def test_limits_are_the_dashboards():
    text = DASHBOARD.read_text(encoding="utf-8")
    assert f"DISK_WARN = {pa.WARN_PCT}, DISK_CRITICAL = {pa.CRITICAL_PCT}" in text
    assert f'h <= {pa.BACKUP_WARN_H} ? "ok" : h <= {pa.BACKUP_CRITICAL_H} ? "warn" : "risk"' in text


@pytest.mark.parametrize("pct,want", [(0, "g"), (79, "g"), (80, "o"), (89, "o"), (90, "r"), (100, "r")])
def test_disk_colour(pct, want):
    assert colour("disk", brain_pct=pct) == colour("disk", vlmpi_pct=pct) == want


@pytest.mark.parametrize("age,want", [(0, "g"), (26, "g"), (26.1, "o"), (50, "o"), (50.1, "r"), (None, "o")])
def test_backup_colour(age, want):
    assert colour("backup", age_hours=age) == want


# (total, online, colour); None = the row is left out
@pytest.mark.parametrize("total,online,want", [(4, 4, "g"), (4, 3, "o"), (4, 1, "o"), (4, 0, "r"), (1, 0, "r"),
                                               (0, 0, "g"), (None, None, None), (4, None, None)])
def test_node_colour(total, online, want):
    rows = pa.AdminUI._health_admin({"nodes": {"total": total, "online": online, "stale": []}},
                                    lambda label, ok, text: ok)
    assert rows == ([] if want is None else [want])


@pytest.mark.parametrize("online,want", [(2, "o"), (0, "r")])
def test_offline_names_have_the_colour_of_the_node_row(online, want):
    rows = pa.AdminUI._health_admin({"nodes": {"total": 3, "online": online, "stale": ["Fan"]}},
                                    lambda label, ok, text: ok)
    assert rows == [want, want]


@pytest.mark.skipif(not DASHBOARD.is_file(), reason="this checkout has no dashboard System page (before v27)")
def test_node_rule_is_the_dashboards():
    """test_node_colour is this rule in the panel's letters: if the dashboard changes it, both must change."""
    text = DASHBOARD.read_text(encoding="utf-8")
    assert 'if (n.total === null || n.online === null) return { label, tone: "off", value: "Unknown" };' in text
    assert 'const tone: Tone = n.online === n.total ? "ok" : n.online === 0 ? "risk" : "warn";' in text


def test_amber_reaches_the_panel(rig, gw):
    gw.health["admin"] = {"disk": {"brain_pct": 82, "vlmpi_pct": 93}, "backup": {"age_hours": 30}}
    rig.unlock()
    rig.tap("System health")
    for text, want in (("Disk brain", "so"), ("Disk vlmpi", "sr"), ("Backup", "so")):
        slot = rig.row(text)
        assert rig.uno.admin_rows[slot][0] == want


@pytest.mark.parametrize("odd", [None, [], "x", {"llm": 3}, {"backup": {"age_hours": "old"}}, {"nodes": {"stale": 5}}])
def test_health_with_odd_fields_still_shows(rig, gw, odd):
    gw.health["admin"] = odd
    rig.unlock()
    rig.tap("System health")
    assert "agent" in rig.screen()


def test_everything_else_is_one_dashboard_tile(rig, gw):
    rig.unlock()
    rig.tap("Use the dashboard")
    assert rig.uno.toasts[-1] == "Use dashboard" and not rig.writes()


def test_lines_fit_and_nothing_is_lost(rig, gw):
    gw.users += [{"user_id": f"x{i}", "username": "n" * 60, "role": "member", "disabled": False} for i in range(30)]
    rig.unlock()
    rig.tap("Users")
    rig.run(2)
    assert max(map(len, rig.uno.received)) <= 47 and rig.uno.dropped == 0
    assert max(len(t) for t in rig.uno.toasts or [""]) <= 16


def test_losing_admin_rights_locks(rig, gw):
    rig.unlock()
    gw.admin_tokens.clear()                                 # the account was demoted
    rig.tap("Users")
    assert not rig.admin.unlocked and rig.admin.be.access is None


def test_gateway_down_at_unlock(rig, gw):
    rig.admin.be.base = "http://127.0.0.1:9"
    rig.open()
    rig.enter(PIN)
    assert rig.uno.admin_msg == "No gateway" and not rig.admin.unlocked


def test_wrong_account_password(gw, clock, tmp_path):
    rig = Rig(gw, clock, tmp_path, admin_password="not-" + ADMIN_PASSWORD)
    rig.open()
    rig.enter(PIN)
    assert rig.uno.admin_msg == "Login refused" and not rig.admin.unlocked


def test_not_set_up(gw, clock, tmp_path):
    rig = Rig(gw, clock, tmp_path, setup=False)
    rig.open()
    rig.enter(PIN)
    assert rig.uno.admin_msg == "Not set up" and rig.admin_logins() == 0


def test_the_everyday_account_stays_the_everyday_account(rig, gw):
    rig.unlock()
    assert rig.bridge.be.user == "panel" and rig.admin.be.user == "panel-admin" and rig.admin.be is not rig.bridge.be
    rig.uno.leave_admin()
    rig.run()
    rig.uno.tap("T", 0)
    rig.run()
    assert [u for m, p, b, u in gw.bodies if p.endswith("/set")] == ["other"]


def test_no_digits_passwords_or_tokens_in_logs_or_on_the_wire(rig, gw, caplog):
    caplog.set_level(logging.DEBUG)
    rig.open()
    rig.enter(WRONG)
    rig.enter(PIN)
    rig.hold("AUTOMATIONS ON")
    for junk in (f"K {PIN}", f"HK {PIN[0]}", f"K{PIN}", f"R {PIN} x", f"zz {PIN}"):    # garbled lines too
        rig.uno.say(junk)
    rig.run()
    text = caplog.text
    assert "admin: unlocked" in text
    for secret in [PIN, WRONG, ADMIN_PASSWORD, PASSWORD, HASH.split("$")[-1], *gw.issued]:
        assert secret not in text and not [x for x in rig.uno.received if secret in x]
    assert not [r for r in caplog.records if r.getMessage().startswith("<- ") and "K" in r.getMessage().split("'")[1][:1]]


# ---- setup commands ----
def answers(*values):
    queue = list(values)
    return lambda prompt="": queue.pop(0)


def test_set_pin(tmp_path):
    said = []
    drop = tmp_path / "unit.d"
    state = tmp_path / "lockout.json"
    state.write_text("{}")
    assert pa.set_pin(str(tmp_path), str(drop), str(state), answers(PIN, PIN), said.append) == 0
    stored = (tmp_path / pa.PIN_FILE).read_text()
    assert pa.check_pin(PIN, stored) and PIN not in stored + "".join(said) and not state.exists()
    unit = (drop / "50-admin.conf").read_text()
    assert f"LoadCredential={pa.PIN_FILE}:" in unit and pa.PASSWORD_FILE not in unit and "warning" not in said[0]


@pytest.mark.parametrize("first,second", [("123", "123"), ("123456789", "123456789"), ("abcd", "abcd"), ("1234", "1243")])
def test_set_pin_refuses(tmp_path, first, second):
    assert pa.set_pin(str(tmp_path), str(tmp_path / "d"), None, answers(first, second), lambda _: None) == 1
    assert not (tmp_path / pa.PIN_FILE).exists()


def test_set_pin_warns_below_6(tmp_path):
    said = []
    assert pa.set_pin(str(tmp_path), str(tmp_path / "d"), None, answers("4821", "4821"), said.append) == 0
    assert said[0].startswith("warning")


def setup(gw, tmp_path, *typed, name="owner"):
    said = []
    code = pa.setup_admin(lambda u, pw: pb.GatewayBackend(gw.url, u, pw), str(tmp_path), str(tmp_path / "d"),
                          ask=answers(*typed), ask_name=lambda _: name, say=said.append, down=(pb.GatewayDown,))
    return code, " ".join(said)


def test_setup_admin_creates_then_resets(gw, tmp_path):
    gw.users = gw.users[:3]
    new = secrets.token_urlsafe(12)
    code, said = setup(gw, tmp_path, ADMIN_PASSWORD, new, new)
    assert code == 0 and gw.users[-1]["username"] == "panel-admin" and gw.users[-1]["role"] == "admin"
    assert (tmp_path / pa.PASSWORD_FILE).read_text() == new
    assert new not in said and ADMIN_PASSWORD not in said
    gw.users[-1].update(role="member", disabled=True)
    again = secrets.token_urlsafe(12)
    assert setup(gw, tmp_path, ADMIN_PASSWORD, again, again)[0] == 0          # idempotent: password and role set again
    assert gw.users[-1]["role"] == "admin" and gw.users[-1]["disabled"] is False
    patch = [b for m, p, b, _ in gw.bodies if m == "PATCH"][-1]
    assert patch["password"] == again and (tmp_path / pa.PASSWORD_FILE).read_text() == again


@pytest.mark.parametrize("new", ["short", "12345678"])
def test_setup_admin_refuses_a_weak_password(gw, tmp_path, new):
    assert setup(gw, tmp_path, ADMIN_PASSWORD, new, new)[0] == 1
    assert not gw.bodies and not (tmp_path / pa.PASSWORD_FILE).exists()


def test_setup_admin_with_a_wrong_admin_password(gw, tmp_path):
    new = secrets.token_urlsafe(12)
    code, said = setup(gw, tmp_path, "nope-nope-nope", new, new)
    assert code == 1 and not (tmp_path / pa.PASSWORD_FILE).exists() and new not in said


def test_dropin_names_only_files_that_exist(tmp_path):
    (tmp_path / pa.PASSWORD_FILE).write_text("x")
    path = pa.write_dropin(str(tmp_path), str(tmp_path / "d"))
    text = open(path).read()
    assert text.startswith("[Service]\n") and pa.PASSWORD_FILE in text and pa.PIN_FILE not in text
