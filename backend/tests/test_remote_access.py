"""Run:  cd backend && python -m pytest tests/test_remote_access.py -q

Covers the Guacamole wire helpers and the whole browser<->guacd tunnel using a
fake guacd TCP server and an in-memory Supabase stand-in (no Docker needed).
"""
import asyncio
import threading
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import remote_access as ra
from utils import guacamole as g


# ── wire helpers ───────────────────────────────────────────────────────────
def test_encode_counts_code_points_not_bytes():
    assert g.encode("select", "rdp") == "6.select,3.rdp;"
    assert g.encode("timezone", "Asia/Kolkata") == "8.timezone,12.Asia/Kolkata;"
    assert g.encode("clipboard", "héllo") == "9.clipboard,5.héllo;"   # 5 code points, 6 bytes
    assert g.encode("audio") == "5.audio;"


def test_parse_roundtrip():
    ins = g.encode("args", "VERSION_1_5_0", "hostname", "", "a;b,c")
    assert g.parse_instruction(ins) == ["args", "VERSION_1_5_0", "hostname", "", "a;b,c"]


def test_split_keeps_partial_and_ignores_terminators_inside_values():
    a = g.encode("clipboard", "x;y,z")
    b = g.encode("sync", "1234567890123")
    done, rest = g.split_instructions(a + b[:7])
    assert done == [a] and rest == b[:7]
    done, rest = g.split_instructions(rest + b[7:])
    assert done == [b] and rest == ""


def test_stream_handles_split_multibyte_utf8():
    s = g.InstructionStream()
    raw = g.encode("clipboard", "é").encode()
    assert s.feed(raw[:-3]) == []          # splits the 2-byte é? -> must not corrupt
    assert s.feed(raw[-3:]) == [g.encode("clipboard", "é")]


def test_connect_args_follow_guacd_order_and_echo_version():
    vals = g.build_connect_args(["VERSION_1_5_0", "port", "hostname", "nope"], {"hostname": "h", "port": "3389"})
    assert vals == ["VERSION_1_5_0", "3389", "h", ""]


# ── fake supabase ──────────────────────────────────────────────────────────
class _Q:
    def __init__(self, sb, name):
        self.sb, self.name, self.f, self.op, self.payload = sb, name, {}, "select", None

    def select(self, *a, **k): return self
    def order(self, *a, **k): return self
    def limit(self, *a, **k): return self
    def eq(self, k, v): self.f[k] = v; return self
    def insert(self, row): self.op, self.payload = "insert", row; return self
    def update(self, row): self.op, self.payload = "update", row; return self
    def upsert(self, row, on_conflict=None): self.op, self.payload, self.key = "upsert", row, on_conflict; return self

    def execute(self):
        rows = self.sb.tables.setdefault(self.name, [])
        if self.op == "insert":
            row = {"id": f"sess-{len(rows) + 1}", **self.payload}
            rows.append(row)
            return types.SimpleNamespace(data=[row])
        if self.op == "upsert":
            hit = [r for r in rows if r.get(self.key) == self.payload.get(self.key)]
            if hit:
                hit[0].update(self.payload)
            else:
                rows.append(dict(self.payload))
            return types.SimpleNamespace(data=[dict(self.payload)])
        match = [r for r in rows if all(r.get(k) == v for k, v in self.f.items())]
        if self.op == "update":
            for r in match:
                r.update(self.payload)
        return types.SimpleNamespace(data=[dict(r) for r in match])


class FakeSB:
    def __init__(self):
        self.tables = {
            "profiles": [
                {"id": "u-hod", "email": "h@x", "role": "hod", "assigned_lab": None},
                {"id": "u-lab1", "email": "l@x", "role": "lab_incharge", "assigned_lab": "lab_1"},
                {"id": "u-lab2", "email": "m@x", "role": "lab_incharge", "assigned_lab": "lab_2"},
            ],
            "devices": [{
                "id": "11111111-1111-1111-1111-111111111111", "hostname": "lab-pc-1", "ip_address": "192.168.56.101",
                "os_type": "linux", "lab_id": "lab_1", "is_online": True, "remote_protocol": "vnc",
                "remote_port": 5900, "remote_enabled": True, "remote_last_checked": None, "remote_username": "vedant",
            }],
            "remote_access_sessions": [],
            "device_remote_credentials": [{"device_id": "11111111-1111-1111-1111-111111111111", "vnc_password": "Ab3dEf9h"}],
        }
        tokens = {"t-hod": "u-hod", "t-lab1": "u-lab1", "t-lab2": "u-lab2"}

        def get_user(token):
            if token not in tokens:
                raise Exception("bad jwt")
            return types.SimpleNamespace(user=types.SimpleNamespace(id=tokens[token]))

        self.auth = types.SimpleNamespace(get_user=get_user)

    def table(self, name): return _Q(self, name)


# ── fake guacd ─────────────────────────────────────────────────────────────
class FakeGuacd:
    def __init__(self):
        self.received = []
        self.port = None
        self._loop = asyncio.new_event_loop()
        started = threading.Event()

        def run():
            asyncio.set_event_loop(self._loop)
            srv = self._loop.run_until_complete(asyncio.start_server(self._handle, "127.0.0.1", 0))
            self.port = srv.sockets[0].getsockname()[1]
            started.set()
            self._loop.run_forever()

        threading.Thread(target=run, daemon=True).start()
        started.wait(5)

    async def _handle(self, reader, writer):
        buf = b""
        sent_args = False                       # per connection
        while b"connect" not in buf or not buf.endswith(b";"):
            buf += await reader.read(4096)
            if b".select," in buf and not sent_args:
                sent_args = True
                writer.write(g.encode("args", "VERSION_1_5_0", "hostname", "port", "password",
                                      "color-depth", "cursor", "read-only").encode())
                await writer.drain()
        self.handshake = buf.decode()
        writer.write(g.encode("ready", "$conn-1").encode())
        await writer.drain()
        sync = g.encode("sync", "1234567890123").encode()
        writer.write(sync[:6]); await writer.drain(); await asyncio.sleep(0.05)   # split frame
        writer.write(sync[6:]); await writer.drain()
        data = await reader.read(4096)          # whatever the browser sends next (mouse)
        self.received.append(data)
        writer.close()


@pytest.fixture()
def env(monkeypatch):
    sb, guacd = FakeSB(), FakeGuacd()
    monkeypatch.setattr(ra, "_sb", sb)
    monkeypatch.setattr(ra, "GUACD_HOST", "127.0.0.1")
    monkeypatch.setattr(ra, "GUACD_PORT", guacd.port)
    app = FastAPI()
    app.include_router(ra.router, prefix="/api/remote-access")
    return TestClient(app), sb, guacd


DEV = "11111111-1111-1111-1111-111111111111"


def _close_reason(exc_info):
    ev = exc_info.value
    return ev.code, ev.reason


def test_full_tunnel_handshake_and_proxy(env):
    client, sb, guacd = env
    url = f"/api/remote-access/ws/{DEV}?token=t-lab1&width=1024&height=768&dpi=96"
    with client.websocket_connect(url, subprotocols=["guacamole"]) as ws:
        assert ws.accepted_subprotocol == "guacamole"           # browsers abort without this
        first = ws.receive_text()
        assert first.startswith("0.,36.")                       # tunnel-open (internal) frame
        assert ws.receive_text() == g.encode("ready", "$conn-1")
        assert ws.receive_text() == g.encode("sync", "1234567890123")   # reassembled, never split
        ws.send_text("0.,4.ping,13.1234567890123;")             # tunnel-internal ping: must be dropped
        ws.send_text(g.encode("mouse", "10", "20", "1"))
        # fake guacd closes after reading -> tunnel ends
        with pytest.raises(Exception):
            ws.receive_text()

    # Handshake content
    hs = guacd.handshake
    assert hs.startswith("6.select,3.vnc;")                      # VNC, not RDP
    for expected in ("4.size,4.1024,3.768,2.96;", "5.audio;", "5.video;",
                     "5.image,9.image/png,10.image/jpeg,10.image/webp;", "8.timezone,12.Asia/Kolkata;"):
        assert expected in hs
    connect = g.parse_instruction(hs[hs.index("7.connect"):])
    # exactly the order guacd asked for: VERSION, hostname, port, password, color-depth, cursor, read-only
    assert connect[1:] == ["VERSION_1_5_0", "192.168.56.101", "5900", "Ab3dEf9h", "24", "remote", ""]
    assert guacd.received[-1] == g.encode("mouse", "10", "20", "1").encode()   # ping NOT forwarded

    sess = sb.tables["remote_access_sessions"][0]
    assert sess["user_id"] == "u-lab1" and sess["protocol"] == "vnc"
    assert sess["status"] == "closed" and sess["ended_at"]


def test_invalid_token_closes_4401_before_any_proxying(env):
    client, sb, guacd = env
    with pytest.raises(Exception) as ei:
        with client.websocket_connect(f"/api/remote-access/ws/{DEV}?token=nope") as ws:
            ws.receive_text()
    assert getattr(ei.value, "code", None) == 4401
    assert sb.tables["remote_access_sessions"] == []            # nothing audited, guacd never contacted


def test_lab_scoping_blocks_other_lab(env):
    client, sb, _ = env
    with pytest.raises(Exception) as ei:
        with client.websocket_connect(f"/api/remote-access/ws/{DEV}?token=t-lab2") as ws:
            ws.receive_text()
    assert getattr(ei.value, "code", None) == 4403


def test_hod_can_reach_any_lab_and_http_auth(env):
    client, *_ = env
    assert client.get("/api/remote-access/devices").status_code == 401
    r = client.get("/api/remote-access/devices", headers={"Authorization": "Bearer t-lab2"})
    assert r.status_code == 200 and r.json() == []              # lab_2 sees no lab_1 devices
    r = client.get("/api/remote-access/devices", headers={"Authorization": "Bearer t-hod"})
    body = r.json()
    assert len(body) == 1 and body[0]["is_port_open"] is False  # nothing listens on 192.168.56.101 here
    assert "password" not in str(body).lower() and "Ab3dEf9h" not in str(body)


def test_guacd_down_sends_guac_error(monkeypatch, env):
    client, sb, guacd = env
    monkeypatch.setattr(ra, "GUACD_PORT", 1)                    # nothing listening
    with client.websocket_connect(f"/api/remote-access/ws/{DEV}?token=t-hod") as ws:
        ws.receive_text()                                       # tunnel-open
        err = g.parse_instruction(ws.receive_text())
        assert err[0] == "error" and err[2] == "520"
        with pytest.raises(Exception):          # the close frame is sent AFTER the audit row is final
            ws.receive_text()
    assert sb.tables["remote_access_sessions"][0]["status"] == "error"


def test_unknown_device_is_resource_not_found_516(env):
    client, *_ = env
    with pytest.raises(Exception) as ei:
        with client.websocket_connect("/api/remote-access/ws/22222222-2222-2222-2222-222222222222?token=t-hod") as ws:
            ws.receive_text()
    assert (ei.value.code, ei.value.reason) == (4404, "516")


def test_no_password_yet_tells_user_to_prepare_and_never_contacts_guacd(env):
    client, sb, guacd = env
    sb.tables["device_remote_credentials"].clear()
    with client.websocket_connect(f"/api/remote-access/ws/{DEV}?token=t-hod") as ws:
        ws.receive_text()                                       # tunnel-open
        err = g.parse_instruction(ws.receive_text())
        assert err[0] == "error" and err[2] == "519" and "Prepare Host" in err[1]
        with pytest.raises(Exception):
            ws.receive_text()
    assert guacd.received == []                                 # guacd was never touched
    assert sb.tables["remote_access_sessions"][0]["status"] == "error"


# ── Prepare Host ───────────────────────────────────────────────────────────
@pytest.fixture()
def prep(monkeypatch):
    sb = FakeSB()
    monkeypatch.setattr(ra, "_sb", sb)
    monkeypatch.setattr(ra, "_ping", lambda ip, os_type="linux": True)
    monkeypatch.setattr(ra, "_rebuild", lambda: None)
    monkeypatch.setattr(ra, "_host_in_inventory", lambda hostname: True)
    calls = []

    def fake_run(playbook, variables, hostname, span, on_progress, timeout, on_line=None):
        calls.append(dict(variables))
        on_line and on_line(f"TASK [Install] password={variables['vnc_password']} ok")
        return calls_rc[0], "", ""

    calls_rc = [0]
    monkeypatch.setattr(ra.dc, "_run_playbook", fake_run)
    return sb, calls, calls_rc


def _run(device):
    run = {"status": "running", "lines": [], "rc": None, "started_at": "", "finished_at": None}
    ra._run_prepare(device, run)
    return run


def test_generated_password_is_8_alnum():
    for _ in range(50):
        pw = ra._generate_vnc_password()
        assert len(pw) == 8 and pw.isalnum() and pw.isascii()


def test_first_prepare_generates_masks_and_persists(prep):
    sb, calls, _ = prep
    sb.tables["device_remote_credentials"].clear()
    sb.tables["devices"][0].update(os_type="windows", remote_enabled=False)
    run = _run(sb.tables["devices"][0])
    assert run["status"] == "success"
    v = calls[0]
    assert v["remote_os"] == "windows" and v["vnc_reinstall"] is True       # new password => reinstall
    assert len(v["vnc_password"]) == 8
    saved = sb.tables["device_remote_credentials"][0]["vnc_password"]
    assert saved == v["vnc_password"]
    assert sb.tables["devices"][0]["remote_enabled"] is True and sb.tables["devices"][0]["remote_port"] == 5900
    assert saved not in "\n".join(run["lines"]) and "********" in "\n".join(run["lines"])   # masked in output


def test_reprepare_reuses_stored_password_and_does_not_reinstall(prep):
    sb, calls, _ = prep
    sb.tables["devices"][0]["os_type"] = "windows"
    run = _run(sb.tables["devices"][0])
    assert run["status"] == "success"
    assert calls[0]["vnc_password"] == "Ab3dEf9h" and calls[0]["vnc_reinstall"] is False
    assert sb.tables["device_remote_credentials"][0]["vnc_password"] == "Ab3dEf9h"


def test_failed_playbook_persists_nothing(prep):
    sb, calls, rc = prep
    sb.tables["device_remote_credentials"].clear()
    sb.tables["devices"][0]["remote_enabled"] = False
    rc[0] = 2
    run = _run(sb.tables["devices"][0])
    assert run["status"] == "failed"
    assert sb.tables["device_remote_credentials"] == []          # DB must not claim a password the PC lacks
    assert sb.tables["devices"][0]["remote_enabled"] is False


def test_linux_gets_fallback_user_and_unreachable_host_is_refused(prep, monkeypatch):
    sb, calls, _ = prep
    _run(sb.tables["devices"][0])
    assert calls[0]["remote_os"] == "linux" and calls[0]["vnc_user"] == "vedant"
    monkeypatch.setattr(ra, "_ping", lambda ip, os_type="linux": False)
    run = _run(sb.tables["devices"][0])
    assert run["status"] == "failed" and len(calls) == 1         # playbook not started


def test_device_missing_from_inventory_fails_with_actionable_message(prep, monkeypatch):
    sb, calls, rc = prep
    monkeypatch.setattr(ra, "_host_in_inventory", lambda hostname: False)
    run = _run(sb.tables["devices"][0])
    assert run["status"] == "failed" and run["rc"] == -1
    text = "\n".join(run["lines"])
    assert "hosts.ini" in text and "lab-pc-1" in text and "192.168.56.101" in text and "Telemetry" in text
    assert calls == []                                            # ansible never started
    assert sb.tables["device_remote_credentials"][0]["vnc_password"] == "Ab3dEf9h"


def test_inventory_check_that_cannot_run_never_blocks_prepare(prep, monkeypatch):
    sb, calls, rc = prep
    monkeypatch.setattr(ra, "_host_in_inventory", lambda hostname: None)
    assert _run(sb.tables["devices"][0])["status"] == "success"


def test_host_in_inventory_uses_real_ansible_inventory(tmp_path, monkeypatch):
    import shutil
    if not shutil.which("ansible-inventory"):
        pytest.skip("ansible-inventory not installed")
    ini = tmp_path / "hosts.ini"
    ini.write_text("[linux_hosts]\nlab-pc-1 ansible_host=10.0.0.5\n")
    monkeypatch.setenv("SYNTRIX_INVENTORY", str(ini))
    assert ra._host_in_inventory("lab-pc-1") is True
    assert ra._host_in_inventory("ghost-pc") is False
    monkeypatch.setenv("SYNTRIX_INVENTORY", str(tmp_path / "missing.ini"))
    assert ra._host_in_inventory("lab-pc-1") in (False, None)   # unreadable inventory must not raise
