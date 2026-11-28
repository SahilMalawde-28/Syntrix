import csv
import os
import re
import socket
import subprocess
import platform
import tempfile
from collections import defaultdict
from datetime import datetime
from functools import lru_cache

CSV_TELEMETRY_PATH = "telemetry_log.csv"
INI_HOSTS_PATH = "inventory/hosts.ini"

SSH_PRIVATE_KEY_PATH = os.environ.get(
    "ANSIBLE_SSH_PRIVATE_KEY_PATH", "/app/inventory/keys/id_ed25519_lab"
)
LINUX_BECOME_PASSWORD = os.environ.get("ANSIBLE_BECOME_PASSWORD", "")
WINDOWS_PASSWORD = os.environ.get("ANSIBLE_WINDOWS_PASSWORD", "")


@lru_cache(maxsize=1)
def _client():
    from supabase import create_client

    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    return create_client(url, key)


# ── 1. Telemetry Log Handler — UNCHANGED, still CSV ────────────────────────

def log_telemetry_event(primitive, target, status):
    file_exists = os.path.exists(CSV_TELEMETRY_PATH)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with open(CSV_TELEMETRY_PATH, mode="a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["timestamp", "primitive", "target", "status"])

        primitive_str = primitive if primitive else "unknown_primitive"
        target_str = target if target else "all"
        status_str = status if status else "error"

        writer.writerow([timestamp, primitive_str, target_str, status_str])


def read_recent_telemetry(limit=15):
    if not os.path.exists(CSV_TELEMETRY_PATH):
        return []

    records = []
    with open(CSV_TELEMETRY_PATH, mode="r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("timestamp"):
                records.append({
                    "timestamp": row.get("timestamp", "").strip(),
                    "primitive": row.get("primitive", "").strip(),
                    "target": row.get("target", "").strip(),
                    "status": row.get("status", "").strip()
                })

    return records[-limit:]


# ── 2. Hosts Inventory Handler — NOW SUPABASE-BACKED ───────────────────────

def _row_to_host_dict(row: dict) -> dict:
    groups = row.get("groups") or []
    group_str = ";".join(groups) if groups else ""
    return {
        "hostname": row["hostname"],
        "mac_address": row.get("mac_address") or "UNKNOWN",
        "ip": row.get("ip_address", "0.0.0.0"),
        "status": "online" if row.get("is_online") else "off",
        "os": "Windows" if row.get("os_type") == "windows" else "Linux",
        "group": group_str,
        "groups": groups,
    }


def read_stored_hosts():
    result = _client().table("devices").select("*").execute()
    return [_row_to_host_dict(r) for r in (result.data or [])]


def upsert_host(hostname, mac_address, current_ip, status, os_name="Linux", group=None):
    if isinstance(group, list):
        groups = [g for g in group if g]
    elif isinstance(group, str) and group:
        groups = [g.strip() for g in re.split(r"[;,]", group) if g.strip()]
    else:
        groups = None

    row = {
        "hostname": hostname,
        "ip_address": current_ip,
        "os_type": "windows" if os_name.lower() == "windows" else "linux",
        "is_online": str(status).lower() in ("online", "ok", "success"),
    }
    if mac_address and mac_address != "UNKNOWN":
        row["mac_address"] = mac_address
    if groups is not None:
        row["groups"] = groups
    else:
        existing = _client().table("devices").select("hostname").eq("hostname", hostname).execute()
        if not existing.data:
            row["groups"] = ["windows_hosts" if row["os_type"] == "windows" else "linux_hosts"]

    _client().table("devices").upsert(row, on_conflict="hostname").execute()
    rebuild_hosts_ini()


def update_host_telemetry(hostname, cpu_percent, ram_percent, disk_percent, uptime_sec):
    _client().table("devices").update(
        {
            "cpu_percent": cpu_percent,
            "ram_percent": ram_percent,
            "disk_percent": disk_percent,
            "uptime_sec": uptime_sec,
            "last_seen": datetime.now().astimezone().isoformat(),
        }
    ).eq("hostname", hostname).execute()


# ── 3. INI Builder + Pre-Flight Ansible Ping Check ────────────────────────

def _render_ini_from_hosts(hosts: list[dict], include_local_py: bool = True) -> str:
    groups = defaultdict(list)
    for h in hosts:
        host_groups = h.get("groups") or [
            "windows_hosts" if str(h.get("os", "")).lower() == "windows" else "linux_hosts"
        ]
        for g in host_groups:
            groups[g].append(h)

    ini_lines = []
    seen_groups = []
    for group_name, group_hosts in groups.items():
        if group_name not in seen_groups:
            seen_groups.append(group_name)
        ini_lines.append(f"[{group_name}]")
        seen_hosts = set()
        for h in group_hosts:
            hostname = str(h["hostname"]).strip()
            if not hostname or hostname in seen_hosts:
                continue
            seen_hosts.add(hostname)
            ip = str(h["ip"]).strip()
            if hostname in ("wsl_local", "win_local") or ip in ("127.0.0.1", "localhost", "wsl_local", "win_local"):
                py_interp = "/usr/local/bin/python3" if include_local_py else "/usr/bin/python3"
                ini_lines.append(
                    f"{hostname:<9} ansible_host=localhost ansible_connection=local "
                    f"ansible_python_interpreter={py_interp}"
                )
            else:
                ini_lines.append(f"{hostname:<9} ansible_host={ip}")
        ini_lines.append("")

    if any("linux" in g.lower() for g in seen_groups):
        ini_lines.append(
            "[linux_hosts:vars]\n"
            "ansible_user=ansible_user\n"
            "ansible_ssh_common_args='-o StrictHostKeyChecking=no'\n"
            f"ansible_ssh_private_key_file={SSH_PRIVATE_KEY_PATH}\n"
            "ansible_become=true\n"
            "ansible_become_method=sudo\n"
            f"ansible_become_pass={LINUX_BECOME_PASSWORD}\n"
            "ansible_python_interpreter=/usr/bin/python3\n"
        )
        if not LINUX_BECOME_PASSWORD:
            import sys
            print(
                "WARNING: ANSIBLE_BECOME_PASSWORD is not set — sudo/become "
                "tasks on Linux hosts will fail until it's set in .env",
                file=sys.stderr,
            )

    if any("win" in g.lower() for g in seen_groups):
        ini_lines.append(
            "[windows_hosts:vars]\n"
            "ansible_user=ansible_user\n"
            f"ansible_password={WINDOWS_PASSWORD}\n"
            "ansible_connection=winrm\n"
            "ansible_port=5985\n"
            "ansible_winrm_scheme=http\n"
            "ansible_winrm_server_cert_validation=ignore\n"
            "ansible_winrm_transport=ntlm\n"
            "# DISABLE Linux sudo for Windows targets\n"
            "ansible_become=false\n"
        )

    if seen_groups:
        ini_lines.append("[all:children]\n" + "\n".join(seen_groups) + "\n")

    return "\n".join(ini_lines).strip() + ("\n" if ini_lines else "")


def _ansible_ping_check(ini_path: str, hostname: str, os_name: str, timeout: int = 12) -> bool:
    module_name = "win_ping" if str(os_name).strip().lower() == "windows" else "ping"
    cmd = ["ansible", hostname, "-i", ini_path, "-m", module_name, "-T", str(timeout)]
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_HOST_KEY_CHECKING="False")
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout + 5)
        return proc.returncode == 0
    except Exception:
        return False


def rebuild_hosts_ini():
    hosts = read_stored_hosts()
    if not hosts:
        return

    candidate_ini = _render_ini_from_hosts(hosts, include_local_py=True)
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", suffix=".ini") as tf:
        tf.write(candidate_ini)
        temp_ini = tf.name

    reachable_hosts = []
    now_iso = datetime.now().astimezone().isoformat()

    try:
        for h in hosts:
            hostname = str(h["hostname"]).strip()
            if not hostname:
                continue
            ok = _ansible_ping_check(temp_ini, hostname, h.get("os", "Linux"))
            _client().table("devices").update(
                {"is_online": ok, "last_seen": now_iso}
            ).eq("hostname", hostname).execute()
            h["status"] = "online" if ok else "off"
            if ok:
                reachable_hosts.append(h)
    finally:
        if os.path.exists(temp_ini):
            os.remove(temp_ini)

    final_ini = _render_ini_from_hosts(reachable_hosts, include_local_py=True)
    os.makedirs(os.path.dirname(INI_HOSTS_PATH), exist_ok=True)
    with open(INI_HOSTS_PATH, mode="w", encoding="utf-8") as f:
        f.write(final_ini)


# ── 4. Network Discovery & Reachability Engine ─────────────────────────────

def check_tcp_port(ip, port, timeout=1):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


def ping_host(ip_address, os_type="Linux"):
    clean_ip = str(ip_address).strip()
    if clean_ip in ("127.0.0.1", "localhost", "wsl_local", "win_local"):
        return True

    if not re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", clean_ip):
        return False

    is_win = platform.system().lower() == "windows"
    param = "-n" if is_win else "-c"
    timeout_param = "-w" if is_win else "-W"
    timeout_val = "1000" if is_win else "1"

    cmd = ["ping", param, "1", timeout_param, timeout_val, clean_ip]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode == 0:
            return True
    except Exception:
        pass

    target_port = 5985 if os_type.lower() == "windows" else 22
    return check_tcp_port(clean_ip, target_port)


def sync_network_hosts():
    hosts = read_stored_hosts()
    if not hosts:
        return hosts
    rebuild_hosts_ini()
    return read_stored_hosts()


if __name__ == "__main__":
    sync_network_hosts()