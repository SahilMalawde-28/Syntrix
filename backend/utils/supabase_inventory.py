import os
import subprocess
import tempfile
from datetime import datetime, timezone
from typing import Any


def _format_ini(
    linux_hosts: list[tuple[str, str]],
    windows_hosts: list[tuple[str, str]],
) -> str:
    parts: list[str] = []

    linux_entries = ["wsl_local ansible_host=localhost ansible_connection=local"]
    for hostname, ip in linux_hosts:
        if hostname != "wsl_local":
            linux_entries.append(f"{hostname:<9} ansible_host={ip}")

    parts.append(
        "[linux_hosts]\n"
        + "\n".join(linux_entries)
        + "\n\n[linux_hosts:vars]\n"
        + "ansible_user=ansible_user\n"
        + "ansible_ssh_common_args='-o StrictHostKeyChecking=no'\n"
        + "ansible_become=true\n"
        + "ansible_become_method=sudo\n"
        + "ansible_become_pass=PASS@123\n"
        + "ansible_python_interpreter=/usr/local/bin/python3"
    )

    win_entries = [f"{hostname:<9} ansible_host={ip}" for hostname, ip in windows_hosts]
    parts.append(
        "[windows_hosts]\n"
        + "\n".join(win_entries)
        + "\n\n[windows_hosts:vars]\n"
        + "ansible_user=ansible_user\n"
        + "ansible_password=PASS@123\n"
        + "ansible_connection=winrm\n"
        + "ansible_winrm_transport=basic\n"
        + "ansible_winrm_server_cert_validation=ignore\n"
        + "ansible_port=5985\n"
        + "# DISABLE Linux sudo for Windows targets\n"
        + "ansible_become=false"
    )

    parts.append("[all:children]\nlinux_hosts\nwindows_hosts")
    return "\n\n\n".join(parts) + "\n"


def _ansible_ping_host(ini_path: str, hostname: str, os_type: str, timeout: int = 15) -> bool:
    module_name = "win_ping" if str(os_type or "").strip().lower() == "windows" else "ping"
    cmd = ["ansible", hostname, "-i", ini_path, "-m", module_name, "-T", str(timeout)]
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_HOST_KEY_CHECKING="False")
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout + 5)
        return proc.returncode == 0
    except Exception:
        return False


def sync_inventory_from_supabase(
    supabase: Any,
    ini_path: str = "/app/inventory/hosts.ini",
) -> dict[str, list[str]]:
    rows = supabase.table("devices").select("*").execute().data or []
    os.makedirs(os.path.dirname(ini_path), exist_ok=True)

    all_linux: list[tuple[str, str]] = []
    all_windows: list[tuple[str, str]] = []
    host_os_map: dict[str, str] = {}

    for d in rows:
        hostname = str(d.get("hostname") or "").strip()
        ip = str(d.get("ip_address") or "").strip()
        os_type = str(d.get("os_type") or "linux").strip().lower()
        if not hostname:
            continue
        host_os_map[hostname] = os_type
        if os_type == "windows" and ip:
            all_windows.append((hostname, ip))
        elif hostname == "wsl_local":
            all_linux.append(("wsl_local", "localhost"))
        elif ip:
            all_linux.append((hostname, ip))

    # Write full candidate inventory first so ansible ping can target every host
    candidate_ini = _format_ini(all_linux, all_windows)
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", suffix=".ini") as tf:
        tf.write(candidate_ini)
        temp_ini = tf.name

    online_hosts: list[str] = []
    offline_hosts: list[str] = []
    online_set: set[str] = set()
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        for hostname, os_type in host_os_map.items():
            ok = _ansible_ping_host(temp_ini, hostname, os_type)
            supabase.table("devices").update({"is_online": ok, "last_seen": now_iso}).eq("hostname", hostname).execute()
            if ok:
                online_set.add(hostname)
                online_hosts.append(hostname)
            else:
                offline_hosts.append(hostname)

        reachable_linux = [(h, ip) for h, ip in all_linux if h == "wsl_local" or h in online_set]
        reachable_windows = [(h, ip) for h, ip in all_windows if h in online_set]

        final_ini = _format_ini(reachable_linux, reachable_windows)
        with open(ini_path, "w", encoding="utf-8") as fh:
            fh.write(final_ini)
    finally:
        if os.path.exists(temp_ini):
            os.remove(temp_ini)

    return {"online": online_hosts, "offline": offline_hosts}