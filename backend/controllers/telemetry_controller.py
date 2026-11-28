import sys
import json
import re
import os
import subprocess
import warnings
from datetime import datetime, timedelta

from utils.csv_store import (
    upsert_host,
    read_stored_hosts,
    log_telemetry_event,
    read_recent_telemetry,
    update_host_telemetry,
)

warnings.filterwarnings("ignore", message=".*urllib3.*match a supported version.*")


def _is_local_host(hostname, ip_addr=""):
    h = str(hostname or "").strip().lower()
    ip = str(ip_addr or "").strip().lower()
    return h in {"wsl_local", "win_local"} or ip in {"wsl_local", "win_local", "localhost", "127.0.0.1"}


def run_monitoring_primitive(primitive_name, target="all", extra_vars=None):
    target = target if target else "all"

    command = [
        "ansible-playbook",
        "-i", "inventory/hosts.ini",
        f"primitives/{primitive_name}.yml",
        "--limit", target
    ]

    if extra_vars:
        command.extend(["--extra-vars", extra_vars])

    try:
        result = subprocess.run(command, capture_output=True, text=True, env=os.environ)
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr
        }
    except Exception as e:
        return {"success": False, "stdout": "", "stderr": str(e)}


def parse_and_sync_inventory(raw_output):
    """
    Parse Ansible stdout and sync reachable state and collected metrics into
    the host registry without modifying hosts.ini or flipping online hosts to
    offline on empty/partial output.
    """
    nodes = []
    cleaned_output = raw_output.replace("\r\n", "\n").replace("\r", "\n")
    recap_pattern = re.compile(r'([\w\.\-]+)\s*:\s*ok=(\d+)\s*changed=(\d+)\s*unreachable=(\d+)\s*failed=(\d+)')
    stored_hosts = {h["hostname"]: h for h in read_stored_hosts()}

    for line in cleaned_output.splitlines():
        match = recap_pattern.search(line)
        if match:
            host, ok, changed, unreachable, failed = match.groups()
            is_unreachable = int(unreachable) > 0
            is_failed = int(failed) > 0
            has_ok = int(ok) > 0 or int(changed) > 0

            cached_host = stored_hosts.get(host, {})
            last_known_ip = cached_host.get("ip", host)
            mac_addr = cached_host.get("mac_address", "UNKNOWN")
            group_name = cached_host.get("group", "linux_hosts")
            prev_status = cached_host.get("status", "off")

            if _is_local_host(host, last_known_ip):
                status = "online"
            elif has_ok:
                status = "warn" if is_failed else "online"
            elif is_unreachable:
                status = "off"
            else:
                status = prev_status if prev_status == "online" else "off"

            upsert_host(
                hostname=host,
                mac_address=mac_addr,
                current_ip=last_known_ip,
                status=status,
                os_name=cached_host.get("os", "Linux"),
                group=group_name
            )

            nodes.append({
                "name": host,
                "ip": last_known_ip,
                "os": cached_host.get("os", "Linux"),
                "status": status,
                "cpu": None,
                "memory": None,
                "disk": None,
            })

    telemetry_pattern = re.compile(
        r"SYNTRIX_TELEMETRY\s+host=(?P<host>[^\s\"]+)\s+"
        r"cpu=(?P<cpu>\d+(?:[\.,]\d+)?)\s+"
        r"ram=(?P<ram>\d+(?:[\.,]\d+)?)\s+"
        r"disk=(?P<disk>\d+(?:[\.,]\d+)?)\s+"
        r"uptime=(?P<uptime>\d+)"
    )
    for match in telemetry_pattern.finditer(cleaned_output):
        metrics = match.groupdict()
        hostname = metrics["host"]
        cpu = float(metrics["cpu"].replace(",", "."))
        ram = float(metrics["ram"].replace(",", "."))
        disk = float(metrics["disk"].replace(",", "."))
        uptime = int(metrics["uptime"])
        update_host_telemetry(hostname, cpu, ram, disk, uptime)

        node = next((item for item in nodes if item["name"] == hostname), None)
        if node:
            node.update({"cpu": cpu, "memory": ram, "disk": disk, "status": "online"})

    for hostname, host_data in stored_hosts.items():
        if not any(n["name"] == hostname for n in nodes):
            ip_val = host_data.get("ip", "0.0.0.0")
            status_val = "online" if _is_local_host(hostname, ip_val) else host_data.get("status", "off")
            nodes.append({
                "name": hostname,
                "ip": ip_val,
                "os": host_data.get("os", "Linux"),
                "status": status_val,
                "cpu": None,
                "memory": None,
                "disk": None,
            })

    return nodes


def get_real_chart_data():
    days_map = {(datetime.now() - timedelta(days=i)).strftime("%a"): {"success": 0, "failed": 0} for i in range(6, -1, -1)}
    records = read_recent_telemetry(limit=200)

    for r in records:
        try:
            dt = datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S")
            day_name = dt.strftime("%a")
            if day_name in days_map:
                if r["status"] in ["ok", "success", "SUCCESS"]:
                    days_map[day_name]["success"] += 1
                else:
                    days_map[day_name]["failed"] += 1
        except (ValueError, KeyError):
            continue

    return [{"day": day, "success": data["success"], "failed": data["failed"]} for day, data in days_map.items()]


def run_telemetry_cli(args):
    action = args.action
    target = getattr(args, "target", "all")

    if action == "get-stats":
        health_res = run_monitoring_primitive("health_check", target=target)
        nodes = parse_and_sync_inventory(health_res["stdout"]) if health_res["stdout"] else []

        if not nodes:
            stored = read_stored_hosts()
            nodes = [
                {
                    "name": h["hostname"],
                    "ip": h["ip"],
                    "os": h.get("os", "Linux"),
                    "status": "online" if _is_local_host(h["hostname"], h.get("ip", "")) else h["status"],
                    "cpu": None, "memory": None, "disk": None,
                } for h in stored
            ]

        log_telemetry_event("health_check.yml", target, "ok" if health_res["success"] else "error")
        history = read_recent_telemetry(15)

        payload = {
            "nodes": nodes,
            "activity": [
                {
                    "type": "ok" if h.get("status") in ["ok", "success", "SUCCESS"] else "err",
                    "title": f"Executed {h.get('primitive') or 'Playbook'}",
                    "host": h.get("target") or "all",
                    "meta": f"Target: {h.get('target') or 'all'}",
                    "time": h.get("timestamp", "Just now")
                }
                for h in reversed(history)
            ],
            "pendingTasks": [],
            "chartData": get_real_chart_data()
        }

        print(json.dumps(payload))
        sys.exit(0)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Telemetry Controller")
    parser.add_argument("action", choices=["get-stats"])
    parser.add_argument("--target", default="all")

    args = parser.parse_args()
    run_telemetry_cli(args)
