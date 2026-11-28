"""
routers/remote_access.py — Browser-based remote desktop: VNC (RFB, TCP 5900)
through Apache Guacamole (guacd).

  GET  /api/remote-access/devices                 devices + live TCP reachability
  POST /api/remote-access/prepare/{device_id}     run setup_remote_access.yml (background)
  GET  /api/remote-access/prepare/{device_id}/status?since=N
  WS   /api/remote-access/ws/{device_id}?token=<jwt>&width=&height=&dpi=

Security model
  * server.py uses the Supabase SERVICE-ROLE key (RLS bypassed), so this module
    re-implements the same rule RLS gives the browser: HOD sees every device,
    lab_incharge only devices whose lab_id == profiles.assigned_lab.
  * Every call is authenticated with the caller's Supabase JWT.
  * The VNC password lives in device_remote_credentials (RLS on, no policies),
    is read only with the service-role key and is NEVER sent to the browser.
  * guacd has no authentication of its own — it must only be reachable from
    this backend (see docker-compose.yml: bound to 127.0.0.1).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import string
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, WebSocket, WebSocketDisconnect

from controllers import deployment_controller as dc
from utils import guacamole as guac

log = logging.getLogger("syntrix-remote")

router = APIRouter()

BACKEND_DIR = Path(__file__).resolve().parents[1]
PLAYBOOK = BACKEND_DIR / "ansible" / "remote_access" / "setup_remote_access.yml"

GUACD_HOST = os.environ.get("GUACD_HOST", "127.0.0.1")
GUACD_PORT = int(os.environ.get("GUACD_PORT", "4822"))
PORT_CHECK_TIMEOUT = 1.5
PREPARE_TIMEOUT = float(os.environ.get("REMOTE_PREPARE_TIMEOUT_SECONDS", "1800"))
GUAC_TIMEZONE = os.environ.get("REMOTE_ACCESS_TIMEZONE", "Asia/Kolkata")
HANDSHAKE_TIMEOUT = 15.0
ALLOWED_ROLES = ("hod", "lab_incharge")
VNC_PORT = 5900
VNC_PASSWORD_LEN = 8          # VNC authentication only uses the first 8 characters

_bg_tasks: set = set()   # strong refs so fire-and-forget tasks are not garbage-collected mid-run

_sb = None
_ping: Optional[Callable[..., bool]] = None
_rebuild: Optional[Callable[[], None]] = None


def configure(sb, ping_host, rebuild_hosts_ini) -> None:
    global _sb, _ping, _rebuild
    _sb, _ping, _rebuild = sb, ping_host, rebuild_hosts_ini


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Authentication / authorisation
# ---------------------------------------------------------------------------

def _verify_token(token: str) -> dict[str, Any]:
    """Validate a Supabase access token; return {id, email, role, assigned_lab}."""
    if not token:
        raise PermissionError("missing token")
    try:
        resp = _sb.auth.get_user(token)
        user = resp.user if resp else None
    except Exception as exc:  # invalid / expired token
        raise PermissionError("invalid token") from exc
    if not user:
        raise PermissionError("invalid token")
    prof = (
        _sb.table("profiles").select("id,email,role,assigned_lab")
        .eq("id", user.id).limit(1).execute().data or []
    )
    if not prof:
        raise PermissionError("no profile")
    return prof[0]


async def get_current_user(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    try:
        profile = await asyncio.to_thread(_verify_token, authorization[7:].strip())
    except PermissionError:
        raise HTTPException(401, "Invalid or expired session")
    if profile.get("role") not in ALLOWED_ROLES:
        raise HTTPException(403, "Remote access is limited to HOD and Lab In-Charge roles")
    return profile


def _can_access(profile: dict[str, Any], device: dict[str, Any]) -> bool:
    if profile.get("role") == "hod":
        return True
    lab = profile.get("assigned_lab")
    return bool(lab) and device.get("lab_id") == lab


# ---------------------------------------------------------------------------
# Device + credential helpers
# ---------------------------------------------------------------------------

_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
DEVICE_COLS = (
    "id,hostname,ip_address,os_type,lab_id,is_online,"
    "remote_protocol,remote_port,remote_enabled,remote_last_checked,remote_username"
)


def _get_device(device_id: str) -> Optional[dict[str, Any]]:
    try:
        uuid.UUID(device_id)
    except ValueError:
        return None
    rows = _sb.table("devices").select(DEVICE_COLS).eq("id", device_id).limit(1).execute().data or []
    return rows[0] if rows else None


def _remote_port(device: dict[str, Any]) -> int:
    try:
        port = int(device.get("remote_port") or VNC_PORT)
    except (TypeError, ValueError):
        return VNC_PORT
    return port if 1 <= port <= 65535 else VNC_PORT


def _linux_vnc_user(device: dict[str, Any]) -> str:
    """Only needed for the headless TigerVNC fallback (no X11 display :0)."""
    return (device.get("remote_username") or "").strip() or os.environ.get("REMOTE_ACCESS_LINUX_USERNAME", "").strip()


def _get_vnc_password(device_id: str) -> Optional[str]:
    rows = (
        _sb.table("device_remote_credentials").select("vnc_password")
        .eq("device_id", device_id).limit(1).execute().data or []
    )
    return rows[0]["vnc_password"] if rows else None


def _generate_vnc_password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(VNC_PASSWORD_LEN))


async def _port_open(ip: str, port: int) -> bool:
    if not _HOST_RE.match(ip or ""):
        return False
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), PORT_CHECK_TIMEOUT)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return True


def _public(device: dict[str, Any], is_open: bool) -> dict[str, Any]:
    d = {k: v for k, v in device.items()}
    d["remote_port"] = _remote_port(device)
    d["is_port_open"] = is_open
    return d


# ---------------------------------------------------------------------------
# GET /devices
# ---------------------------------------------------------------------------

@router.get("/devices")
async def list_devices(
    device_id: Optional[str] = Query(default=None),
    user: dict = Depends(get_current_user),
) -> list[dict[str, Any]]:
    def load() -> list[dict[str, Any]]:
        q = _sb.table("devices").select(DEVICE_COLS).order("hostname")
        if device_id:
            q = q.eq("id", device_id)
        return q.execute().data or []

    devices = [d for d in await asyncio.to_thread(load) if _can_access(user, d)]
    results = await asyncio.gather(*[_port_open(d["ip_address"], _remote_port(d)) for d in devices])

    stamp = _now()

    def touch() -> None:
        for d in devices:
            try:
                _sb.table("devices").update({"remote_last_checked": stamp}).eq("id", d["id"]).execute()
            except Exception:
                log.exception("could not update remote_last_checked for %s", d.get("hostname"))

    task = asyncio.create_task(asyncio.to_thread(touch))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return [_public(d, ok) for d, ok in zip(devices, results)]


# ---------------------------------------------------------------------------
# POST /prepare/{device_id}  — Ansible in the background
# ---------------------------------------------------------------------------

_runs: dict[str, dict[str, Any]] = {}
_runs_lock = threading.Lock()


def _host_in_inventory(hostname: str) -> Optional[bool]:
    """
    Is `hostname` known to the Ansible inventory the playbook will use?

    The inventory (backend/inventory/hosts.ini) is NOT regenerated from the
    `devices` table any more, so a PC added on the Inventory page but missing
    from hosts.ini would make ansible-playbook die with the unhelpful
    "Specified inventory, host pattern and/or --limit leaves us without hosts".
    Returns None when ansible-inventory itself cannot answer - never block on that.
    """
    try:
        proc = subprocess.run(
            ["ansible-inventory", "-i", dc._inventory(), "--list"],
            cwd=BACKEND_DIR, capture_output=True, text=True, timeout=30,
            env=dict(os.environ, ANSIBLE_NOCOLOR="1"),
        )
        if proc.returncode != 0:
            return None
        return hostname in (json.loads(proc.stdout).get("_meta", {}).get("hostvars") or {})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _run_prepare(device: dict[str, Any], run: dict[str, Any]) -> None:
    """Runs in a worker thread (blocking subprocess), like the deployments module."""
    hostname = device["hostname"]
    secrets_to_mask: list[str] = []
    try:
        if _host_in_inventory(hostname) is False:
            run["lines"].append(
                f"'{hostname}' is registered in Syntrix but is not in the Ansible inventory ({dc._inventory()})."
            )
            run["lines"].append(
                "Syntrix rebuilds the inventory from the devices table whenever a Telemetry job runs "
                "(Dashboard refresh), but only includes PCs that answer Ansible (SSH for Linux, WinRM for Windows). "
                "Check the PC is on and reachable, run a Telemetry refresh, then run Prepare Host again. "
                f"Or add it manually: '{hostname} ansible_host={device.get('ip_address')}' under "
                "[linux_hosts] / [windows_hosts] in backend/inventory/hosts.ini."
            )
            run.update(status="failed", rc=-1)
            return
        reachable = _ping(device["ip_address"], device.get("os_type", "linux"))
        if not reachable:
            run["lines"].append("Device is unreachable (ping/TCP check failed). Power it on and retry.")
            run.update(status="failed", rc=-1)
            return
        _sb.table("devices").update({"is_online": True}).eq("id", device["id"]).execute()
        _rebuild()

        # Reuse the stored password so a re-run never desynchronises DB and PC.
        # A NEW password is generated only when none exists; then Windows must
        # reinstall TightVNC because the MSI only sets the password at install time.
        existing = _get_vnc_password(device["id"])
        generated = existing is None
        password = existing or _generate_vnc_password()
        secrets_to_mask = [password]
        if generated:
            run["lines"].append("No VNC password stored yet - generating one for this PC.")

        is_windows = device.get("os_type") == "windows"
        variables = {
            "target_hosts": hostname,
            "remote_os": "windows" if is_windows else "linux",
            "vnc_password": password,
            "vnc_reinstall": bool(generated and is_windows),
            "vnc_user": "" if is_windows else _linux_vnc_user(device),
            "vnc_allowed_source": os.environ.get("REMOTE_ACCESS_VNC_ALLOWED_SOURCE", "").strip() or "any",
        }
        # Optional overrides (offline labs / pinned installer); only passed when set.
        if os.environ.get("TIGHTVNC_MSI_URL", "").strip():
            variables["tightvnc_msi_url"] = os.environ["TIGHTVNC_MSI_URL"].strip()
        if os.environ.get("TIGHTVNC_MSI_SHA256", "").strip():
            variables["tightvnc_msi_sha256"] = os.environ["TIGHTVNC_MSI_SHA256"].strip()

        secrets_to_mask += [s for s in (os.environ.get("ANSIBLE_BECOME_PASSWORD"), os.environ.get("ANSIBLE_WINDOWS_PASSWORD")) if s]

        def on_line(line: str) -> None:
            for secret in secrets_to_mask:
                line = line.replace(secret, "********")
            run["lines"].append(line)

        rc, _out, _err = dc._run_playbook(  # same execution engine as /deployments
            str(PLAYBOOK), variables, hostname,
            span=(0, 100), on_progress=None, timeout=PREPARE_TIMEOUT, on_line=on_line,
        )
        run["rc"] = rc
        if rc == 0:
            if generated:   # persist only once the PC really has this password
                _sb.table("device_remote_credentials").upsert(
                    {"device_id": device["id"], "vnc_password": password, "updated_at": _now()},
                    on_conflict="device_id",
                ).execute()
            _sb.table("devices").update({
                "remote_enabled": True, "remote_protocol": "vnc", "remote_port": VNC_PORT,
                "remote_last_checked": _now(),
            }).eq("id", device["id"]).execute()
            run["status"] = "success"
        else:
            run["status"] = "failed"
    except Exception as exc:
        log.exception("prepare failed for %s", hostname)
        msg = str(exc)
        for secret in secrets_to_mask:
            msg = msg.replace(secret, "********")
        run["lines"].append(f"Backend error: {msg}")
        run.update(status="failed", rc=-1)
    finally:
        run["finished_at"] = _now()


@router.post("/prepare/{device_id}", status_code=202)
async def prepare_device(device_id: str, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    device = await asyncio.to_thread(_get_device, device_id)
    if not device or not _can_access(user, device):
        raise HTTPException(404, "Device not found")
    with _runs_lock:
        existing = _runs.get(device_id)
        if existing and existing["status"] == "running":
            raise HTTPException(409, "Preparation is already running for this device")
        run = {"status": "running", "lines": [], "rc": None, "started_at": _now(), "finished_at": None,
               "hostname": device["hostname"]}
        _runs[device_id] = run
    asyncio.get_running_loop().run_in_executor(None, _run_prepare, device, run)
    return {"status": "running", "device_id": device_id}


@router.get("/prepare/{device_id}/status")
async def prepare_status(
    device_id: str, since: int = Query(default=0, ge=0), user: dict = Depends(get_current_user)
) -> dict[str, Any]:
    device = await asyncio.to_thread(_get_device, device_id)
    if not device or not _can_access(user, device):
        raise HTTPException(404, "Device not found")
    run = _runs.get(device_id)
    if not run:
        return {"status": "idle", "lines": [], "next": 0}
    lines = run["lines"]
    return {
        "status": run["status"], "rc": run["rc"], "lines": lines[since:], "next": len(lines),
        "started_at": run["started_at"], "finished_at": run["finished_at"],
    }


# ---------------------------------------------------------------------------
# WS /ws/{device_id}  — browser <-> guacd tunnel
# ---------------------------------------------------------------------------

def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def _build_params(device: dict[str, Any], password: str, width: int, height: int, dpi: int) -> dict[str, str]:
    """Named values for guacd's VNC `args` list (matched by name, so order never matters)."""
    return {
        "hostname": device["ip_address"],
        "port": str(_remote_port(device)),
        "password": password,
        "width": str(width), "height": str(height), "dpi": str(dpi),
        "color-depth": "24",
        "cursor": "remote",          # render the remote pointer locally
        "autoretry": "0",
    }


def _audit_insert(device_id: str, user_id: str, protocol: str) -> Optional[str]:
    try:
        row = _sb.table("remote_access_sessions").insert(
            {"device_id": device_id, "user_id": user_id, "protocol": protocol, "status": "connecting"}
        ).execute().data
        return row[0]["id"] if row else None
    except Exception:
        log.exception("could not write remote_access_sessions row")
        return None


def _audit_update(session_id: Optional[str], **fields: Any) -> None:
    if not session_id:
        return
    try:
        _sb.table("remote_access_sessions").update(fields).eq("id", session_id).execute()
    except Exception:
        log.exception("could not update remote_access_sessions row")


async def _read_instruction(reader: asyncio.StreamReader, stream: guac.InstructionStream) -> str:
    """Block until guacd has sent one complete instruction (handshake phase)."""
    while not stream.queue:
        data = await reader.read(65536)
        if not data:
            raise ConnectionError("guacd closed the connection during handshake")
        stream.queue.extend(stream.feed(data))
    return stream.queue.pop(0)


async def _guacd_handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, stream: guac.InstructionStream,
    protocol: str, width: int, height: int, dpi: int, params: dict[str, str],
) -> None:
    writer.write(guac.encode("select", protocol).encode())
    await writer.drain()

    args = guac.parse_instruction(await _read_instruction(reader, stream))
    if args[0] != "args":
        raise ConnectionError(f"unexpected handshake reply from guacd: {args[0]!r}")

    for ins in (
        guac.encode("size", str(width), str(height), str(dpi)),
        guac.encode("audio"),
        guac.encode("video"),
        guac.encode("image", "image/png", "image/jpeg", "image/webp"),
        guac.encode("timezone", GUAC_TIMEZONE),
        guac.encode("connect", *guac.build_connect_args(args[1:], params)),
    ):
        writer.write(ins.encode())
    await writer.drain()


async def _close(ws: WebSocket, code: int, status: int) -> None:
    """Close with the Guacamole status code as the reason (guacamole-common-js parses it)."""
    try:
        await ws.close(code=code, reason=str(status))
    except Exception:
        pass


@router.websocket("/ws/{device_id}")
async def remote_ws(
    websocket: WebSocket,
    device_id: str,
    token: str = Query(default=""),
    width: int = Query(default=1280),
    height: int = Query(default=720),
    dpi: int = Query(default=96),
) -> None:
    # NOTE: We accept() and then close(4401/4403/...) instead of closing before
    # accept. A pre-accept close is answered with a bare HTTP 403 and the browser
    # only ever sees code 1006, so the UI could not tell "session expired" from
    # "network down". Nothing is proxied and guacd is not contacted until the
    # token AND the device-level permission check have both passed.
    # guacamole-common-js opens the socket with the "guacamole" subprotocol; the
    # server MUST select it or the browser aborts the handshake.
    wanted = "guacamole" if "guacamole" in websocket.scope.get("subprotocols", []) else None
    await websocket.accept(subprotocol=wanted)

    try:
        profile = await asyncio.to_thread(_verify_token, token)
    except PermissionError:
        return await _close(websocket, 4401, guac.STATUS_UNAUTHORIZED)
    if profile.get("role") not in ALLOWED_ROLES:
        return await _close(websocket, 4403, guac.STATUS_FORBIDDEN)

    device = await asyncio.to_thread(_get_device, device_id)
    if not device:
        return await _close(websocket, 4404, guac.STATUS_RESOURCE_NOT_FOUND)
    if not _can_access(profile, device):
        return await _close(websocket, 4403, guac.STATUS_FORBIDDEN)
    if not _HOST_RE.match(device.get("ip_address") or ""):
        return await _close(websocket, 4404, guac.STATUS_RESOURCE_NOT_FOUND)

    protocol = "vnc"      # unified: Windows Home/Pro and Linux all speak VNC
    width, height, dpi = _clamp(width, 320, 7680), _clamp(height, 240, 4320), _clamp(dpi, 48, 384)

    session_id = await asyncio.to_thread(_audit_insert, device["id"], profile["id"], protocol)
    state = {"status": "closed", "error": None}
    g_writer: Optional[asyncio.StreamWriter] = None

    try:
        # Tunnel-open frame: guacamole-common-js treats the first message as "tunnel is up".
        await websocket.send_text(guac.encode(guac.INTERNAL_OPCODE, str(uuid.uuid4())))

        password = await asyncio.to_thread(_get_vnc_password, device["id"])
        if not password:
            state.update(status="error", error="VNC is not set up on this device")
            await websocket.send_text(guac.error_instruction(
                "Remote access is not prepared for this PC yet. Run Prepare Host first.",
                guac.STATUS_UPSTREAM_NOT_FOUND))
            return

        try:
            g_reader, g_writer = await asyncio.wait_for(
                asyncio.open_connection(GUACD_HOST, GUACD_PORT), HANDSHAKE_TIMEOUT
            )
        except (OSError, asyncio.TimeoutError):
            state.update(status="error", error="guacd is not reachable")
            await websocket.send_text(guac.error_instruction("Remote desktop gateway (guacd) is unreachable", guac.STATUS_UPSTREAM_UNAVAILABLE))
            return

        stream = guac.InstructionStream()
        params = _build_params(device, password, width, height, dpi)
        try:
            await asyncio.wait_for(
                _guacd_handshake(g_reader, g_writer, stream, protocol, width, height, dpi, params),
                HANDSHAKE_TIMEOUT,
            )
        except (ConnectionError, ValueError, asyncio.TimeoutError, OSError) as exc:
            state.update(status="error", error=f"handshake failed: {exc}")
            await websocket.send_text(guac.error_instruction("Remote desktop handshake failed", guac.STATUS_SERVER_ERROR))
            return

        leftovers: list[str] = list(stream.queue)
        stream.queue.clear()

        async def guacd_to_browser() -> None:
            async def emit(instructions: list[str]) -> None:
                if not instructions:
                    return
                for ins in instructions:
                    op = guac.opcode_of(ins)
                    if op == "ready" and state["status"] != "active":
                        state["status"] = "active"
                        await asyncio.to_thread(_audit_update, session_id, status="active")
                    elif op == "error":
                        try:
                            state.update(status="error", error=guac.parse_instruction(ins)[1][:500])
                        except Exception:
                            state.update(status="error", error="guacd reported an error")
                # One WS message must hold only COMPLETE instructions (the JS tunnel parses per message).
                await websocket.send_text("".join(instructions))

            await emit(leftovers)
            while True:
                data = await g_reader.read(65536)
                if not data:
                    return
                await emit(stream.feed(data))

        async def browser_to_guacd() -> None:
            while True:
                msg = await websocket.receive_text()
                if msg.startswith("0.,"):       # tunnel-internal (ping) — not for guacd
                    continue
                g_writer.write(msg.encode())
                await g_writer.drain()

        tasks = [asyncio.create_task(guacd_to_browser()), asyncio.create_task(browser_to_guacd())]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc and not isinstance(exc, (WebSocketDisconnect, ConnectionError, asyncio.CancelledError)):
                state.update(status="error", error=str(exc)[:500])
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.exception("remote tunnel crashed for %s", device.get("hostname"))
        state.update(status="error", error=str(exc)[:500])
    finally:
        if g_writer is not None:
            try:
                g_writer.close()
            except Exception:
                pass
        # Persist the final audit state BEFORE closing the socket, so the
        # database is already correct by the time the browser sees the close.
        await asyncio.to_thread(
            _audit_update, session_id,
            status="error" if state["status"] == "error" else "closed",
            ended_at=_now(), error_message=state["error"],
        )
        try:
            await websocket.close(code=1000)
        except Exception:
            pass
