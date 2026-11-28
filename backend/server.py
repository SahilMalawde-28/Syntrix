"""
Syntrix Cloud — Central Backend

- Polls Supabase `jobs` for `pending` rows, prioritizing non-telemetry jobs
  ahead of telemetry jobs.
- Runs main jobs sequentially (`MAX_CONCURRENT_JOBS = 1` by default) so jobs do
  not pile up in `running` and slow down commands like `user list`.
- For `telemetry` jobs:
  - Never marks offline hosts `queued_offline` or writes `queued_offline`
    rows into `job_host_status`.
  - Never marks a telemetry job `partial` (completes as `completed`, or
    `failed` only on error).
  - Keeps `is_online` consistent with live reachability / metrics and drains
    deduplicated `queued_offline` tasks sequentially for hosts that come
    back online.

Run standalone:
    uvicorn server:app --host 0.0.0.0 --port 8080
"""

import asyncio
import configparser
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from supabase import Client, create_client

load_dotenv()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

AUTOMATION_ROOT = os.environ.get("AUTOMATION_ROOT", "/app")
PYTHON_BIN = os.environ.get("AUTOMATION_PYTHON_BIN", "python3")

POLL_INTERVAL_SECONDS = float(os.environ.get("POLL_INTERVAL_SECONDS", "15"))
RETRY_INTERVAL_SECONDS = float(os.environ.get("RETRY_INTERVAL_SECONDS", "120"))
JOB_TIMEOUT_SECONDS = float(os.environ.get("JOB_TIMEOUT_SECONDS", "1800"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "1"))
HOST_WORKERS = int(os.environ.get("HOST_WORKERS", "6"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("syntrix-backend")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)

sys.path.insert(0, AUTOMATION_ROOT)

from utils.csv_store import ping_host  # noqa: E402
import deployment_runner  # noqa: E402


def _noop_rebuild_hosts_ini(*args: Any, **kwargs: Any) -> None:
    return None


deployment_runner.configure(
    supabase, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, ping_host, _noop_rebuild_hosts_ini
)

from routers import remote_access  # noqa: E402

remote_access.configure(supabase, ping_host, _noop_rebuild_hosts_ini)

_poll_now = asyncio.Event()
_job_lock = asyncio.Lock()
_recovery_lock = asyncio.Lock()

KNOWN_DOMAIN_FLAGS: dict[str, list[str]] = {
    "user": ["target", "username", "group", "command", "password", "password_hash"],
    "telemetry": ["target", "process_name"],
    "monitor": ["target", "process_name"],
    "provision": [
        "target", "username", "group", "hostname", "dns_server",
        "package_name", "config_src", "config_dest", "file_path",
        "file_content", "command",
    ],
}

LOCAL_HOSTNAMES = {"wsl_local", "win_local"}
LOCAL_IPS = {"wsl_local", "win_local", "localhost", "127.0.0.1"}


def is_local_pseudo_host(hostname: str, ip_address: str) -> bool:
    h = str(hostname or "").strip().lower()
    ip = str(ip_address or "").strip().lower()
    return h in LOCAL_HOSTNAMES or ip in LOCAL_IPS


def parse_hosts_ini(ini_path: str | None = None) -> list[dict[str, Any]]:
    path = ini_path or os.path.join(AUTOMATION_ROOT, "inventory", "hosts.ini")
    if not os.path.exists(path):
        return []

    parser = configparser.ConfigParser(allow_no_value=True, delimiters=("=",), strict=False)
    parser.optionxform = str

    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw_lines = []
            for line in fh:
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith(";"):
                    continue
                cleaned = re.split(r"\s+#|\s+;", line, maxsplit=1)[0]
                raw_lines.append(cleaned)
        parser.read_string("\n".join(raw_lines))
    except Exception:
        log.exception("Failed to parse hosts.ini at %s", path)
        return []

    entries_by_host: dict[str, dict[str, Any]] = {}

    def _add_host(hostname: str, group_name: str, kv_tokens: list[str]) -> None:
        host = hostname.strip()
        if not host or host.endswith(":vars") or host.endswith(":children"):
            return
        kv: dict[str, str] = {}
        for tok in kv_tokens:
            if "=" in tok:
                k, v = tok.split("=", 1)
                kv[k.strip()] = v.strip().strip('"').strip("'")

        ansible_host = kv.get("ansible_host") or host
        conn = kv.get("ansible_connection", "").lower()
        shell_type = kv.get("ansible_shell_type", "").lower()
        os_type = "windows" if ("winrm" in conn or "psrp" in conn or shell_type == "powershell") else "linux"

        item = entries_by_host.setdefault(
            host,
            {
                "hostname": host,
                "ip_address": ansible_host,
                "os_type": os_type,
                "groups": [],
            },
        )
        if ansible_host and item["ip_address"] == host:
            item["ip_address"] = ansible_host
        if os_type == "windows":
            item["os_type"] = "windows"
        if group_name and group_name not in ("all", "ungrouped") and group_name not in item["groups"]:
            item["groups"].append(group_name)

    with open(path, encoding="utf-8", errors="replace") as fh:
        current_section: str | None = None
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or s.startswith(";"):
                continue
            s = re.split(r"\s+#|\s+;", s, maxsplit=1)[0].strip()
            if not s:
                continue
            sec_match = re.match(r"^\[([^\]]+)\]$", s)
            if sec_match:
                current_section = sec_match.group(1).strip()
                continue
            if current_section and (current_section.endswith(":vars") or current_section.endswith(":children")):
                continue
            parts = shlex.split(s)
            if parts:
                _add_host(parts[0], current_section or "ungrouped", parts[1:])

    return list(entries_by_host.values())


def _flag_name(key: str) -> str:
    return "--" + key.replace("_", "-")


def build_cli_args(job: dict[str, Any]) -> list[str]:
    domain = job["domain"]
    action = job["action"]
    params: dict[str, Any] = dict(job.get("params") or {})

    if job.get("command") and "command" not in params:
        params["command"] = job["command"]

    params.setdefault("target", job.get("target") or "all")
    allowed_keys = KNOWN_DOMAIN_FLAGS.get(domain)

    args = [os.path.join(AUTOMATION_ROOT, "main.py"), domain, action]

    for key, value in params.items():
        if value is None or value == "":
            continue
        if allowed_keys is not None and key not in allowed_keys:
            continue
        args.append(_flag_name(key))
        args.append(str(value))

    return args


def build_cli_args_for_host(job: dict[str, Any], hostname: str) -> list[str]:
    job_for_host = dict(job)
    params = dict(job.get("params") or {})
    params["target"] = hostname
    job_for_host["params"] = params
    job_for_host["target"] = hostname
    return build_cli_args(job_for_host)


def _get_all_known_devices() -> list[dict[str, Any]]:
    db_devices = (supabase.table("devices").select("*").execute().data) or []
    db_by_host = {str(d.get("hostname") or "").strip(): d for d in db_devices if d.get("hostname")}

    ini_hosts = parse_hosts_ini()
    combined: list[dict[str, Any]] = []
    seen: set[str] = set()

    for ih in ini_hosts:
        h = ih["hostname"]
        if h in seen:
            continue
        seen.add(h)
        db_row = db_by_host.get(h)
        ip_val = (db_row.get("ip_address") if db_row else None) or ih.get("ip_address", h)
        local_default = is_local_pseudo_host(h, str(ip_val or ""))
        if db_row:
            merged = dict(db_row)
            if not merged.get("ip_address") and ih.get("ip_address"):
                merged["ip_address"] = ih["ip_address"]
            if not merged.get("os_type") and ih.get("os_type"):
                merged["os_type"] = ih["os_type"]
            if not merged.get("groups") and ih.get("groups"):
                merged["groups"] = ih["groups"]
            if local_default:
                merged["is_online"] = True
            combined.append(merged)
        else:
            combined.append(
                {
                    "hostname": h,
                    "ip_address": ip_val,
                    "os_type": ih.get("os_type", "linux"),
                    "groups": ih.get("groups", []),
                    "is_online": True if local_default else False,
                }
            )

    for d in db_devices:
        h = str(d.get("hostname") or "").strip()
        if h and h not in seen:
            seen.add(h)
            row = dict(d)
            if is_local_pseudo_host(h, str(row.get("ip_address") or "")):
                row["is_online"] = True
            combined.append(row)

    return combined


def resolve_target_devices(target: str) -> list[dict[str, Any]]:
    combined = _get_all_known_devices()
    raw_target = str(target or "").strip()
    if not raw_target or raw_target.lower() == "all":
        return combined

    tokens = [t.strip() for t in raw_target.split(",") if t.strip()]
    matched: list[dict[str, Any]] = []
    matched_hosts: set[str] = set()

    for d in combined:
        hostname = str(d.get("hostname") or "").strip()
        lab_id = str(d.get("lab_id") or "").strip()
        groups = [str(g).strip() for g in (d.get("groups") or [])]

        if any(tok == hostname or tok == lab_id or tok in groups for tok in tokens):
            if hostname and hostname not in matched_hosts:
                matched_hosts.add(hostname)
                matched.append(d)

    return matched


def _execute_subprocess(cli_args: list[str], timeout: float) -> tuple[str, int]:
    try:
        result = subprocess.run(
            [PYTHON_BIN, *cli_args],
            cwd=AUTOMATION_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
        return result.stdout.decode(errors="replace"), result.returncode
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or b"").decode(errors="replace")
        return partial + f"\nJob timed out after {timeout}s and was killed.", -1


def _extract_metric(text: str, patterns: list[str]) -> float | None:
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            try:
                val = float(m.group(1))
                if 0.0 <= val <= 100.0:
                    return round(val, 1)
            except ValueError:
                continue
    return None


def _parse_telemetry_metrics(raw_output: str, hostname: str) -> dict[str, float | None]:
    cpu: float | None = None
    ram: float | None = None
    disk: float | None = None

    unescaped = (
        raw_output.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace('\\"', '"')
    )

    telemetry_match = re.search(
        r"SYNTRIX_TELEMETRY\b([^\n]*)",
        unescaped,
        flags=re.IGNORECASE,
    )
    if telemetry_match:
        kv_str = telemetry_match.group(1)
        m_cpu = re.search(r"\bcpu=([0-9]+(?:\.[0-9]+)?)", kv_str, flags=re.IGNORECASE)
        m_ram = re.search(r"\b(?:ram|mem|memory)=([0-9]+(?:\.[0-9]+)?)", kv_str, flags=re.IGNORECASE)
        m_disk = re.search(r"\bdisk=([0-9]+(?:\.[0-9]+)?)", kv_str, flags=re.IGNORECASE)
        if m_cpu:
            cpu = round(float(m_cpu.group(1)), 1)
        if m_ram:
            ram = round(float(m_ram.group(1)), 1)
        if m_disk:
            disk = round(float(m_disk.group(1)), 1)

    first_brace = raw_output.find("{")
    last_brace = raw_output.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        try:
            payload = json.loads(raw_output[first_brace : last_brace + 1])
            host_obj = (payload.get("hosts") or {}).get(hostname) or payload
            if isinstance(host_obj, dict):
                if cpu is None:
                    for key in ("cpu_percent", "cpu", "cpu_usage"):
                        if host_obj.get(key) is not None:
                            cpu = round(float(host_obj[key]), 1)
                            break
                if ram is None:
                    for key in ("ram_percent", "ram", "memory_percent", "mem_percent", "memory"):
                        if host_obj.get(key) is not None:
                            ram = round(float(host_obj[key]), 1)
                            break
                if disk is None:
                    for key in ("disk_percent", "disk", "disk_usage"):
                        if host_obj.get(key) is not None:
                            disk = round(float(host_obj[key]), 1)
                            break
        except Exception:
            pass

    if cpu is None:
        cpu = _extract_metric(
            unescaped,
            [
                r"\bcpu(?:_percent|_usage)?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)",
                r"cpu[^0-9\n]{0,15}([0-9]+(?:\.[0-9]+)?)\s*%",
            ],
        )
    if ram is None:
        ram = _extract_metric(
            unescaped,
            [
                r"\b(?:ram|mem|memory)(?:_percent|_usage)?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)",
                r"(?:ram|mem|memory)[^0-9\n]{0,15}([0-9]+(?:\.[0-9]+)?)\s*%",
            ],
        )
    if disk is None:
        disk = _extract_metric(
            unescaped,
            [
                r"\bdisk(?:_percent|_usage)?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)",
                r"disk[^0-9\n]{0,15}([0-9]+(?:\.[0-9]+)?)\s*%",
                r"\s([0-9]{1,3})%\s+/(?:\s|$)",
            ],
        )

    return {"cpu_percent": cpu, "ram_percent": ram, "disk_percent": disk}


def _update_device_state(
    device: dict[str, Any],
    is_online: bool,
    metrics: dict[str, float | None] | None = None,
) -> None:
    hostname = str(device.get("hostname") or "").strip()
    if not hostname:
        return

    ip_address = str(device.get("ip_address") or "").strip()
    effective_online = True if is_local_pseudo_host(hostname, ip_address) else bool(is_online)

    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "hostname": hostname,
        "is_online": effective_online,
    }
    if effective_online:
        payload["last_seen"] = now_iso
    if ip_address:
        payload["ip_address"] = ip_address
    if device.get("os_type"):
        payload["os_type"] = device["os_type"]
    if device.get("groups"):
        payload["groups"] = device["groups"]

    if metrics:
        if metrics.get("cpu_percent") is not None:
            payload["cpu_percent"] = metrics["cpu_percent"]
        if metrics.get("ram_percent") is not None:
            payload["ram_percent"] = metrics["ram_percent"]
        if metrics.get("disk_percent") is not None:
            payload["disk_percent"] = metrics["disk_percent"]

    if device.get("id"):
        supabase.table("devices").update(payload).eq("id", device["id"]).execute()
    else:
        existing = supabase.table("devices").select("id").eq("hostname", hostname).execute().data or []
        if existing:
            supabase.table("devices").update(payload).eq("hostname", hostname).execute()
        else:
            supabase.table("devices").insert(payload).execute()


def _job_signature(job: dict[str, Any]) -> str:
    params_clean = {
        k: v for k, v in (job.get("params") or {}).items() if k != "target"
    }
    return json.dumps(
        {
            "domain": job.get("domain"),
            "action": job.get("action"),
            "command": job.get("command"),
            "params": params_clean,
        },
        sort_keys=True,
        default=str,
    )


async def drain_queued_offline_for_online_hosts(newly_online_hosts: list[str]) -> None:
    """
    When a telemetry sweep confirms hosts are online, fetch `queued_offline`
    rows for those hosts, merge duplicate identical tasks, and run them one
    by one per host.
    """
    unique_hosts = [h.strip() for h in dict.fromkeys(newly_online_hosts) if h and h.strip()]
    if not unique_hosts:
        return

    async with _recovery_lock:
        queued_rows = (
            supabase.table("job_host_status")
            .select("*")
            .eq("status", "queued_offline")
            .in_("hostname", unique_hosts)
            .order("updated_at")
            .execute()
            .data
            or []
        )
        if not queued_rows:
            return

        job_ids = list({r["job_id"] for r in queued_rows if r.get("job_id")})
        jobs_resp = supabase.table("jobs").select("*").in_("id", job_ids).execute().data or []
        jobs_by_id = {j["id"]: j for j in jobs_resp}

        by_host: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for row in queued_rows:
            job = jobs_by_id.get(row["job_id"])
            if not job or str(job.get("domain") or "").strip().lower() == "telemetry":
                continue
            by_host.setdefault(row["hostname"], []).append((row, job))

        for hostname, items in by_host.items():
            seen_sigs: set[str] = set()
            merged_items: list[tuple[dict[str, Any], dict[str, Any]]] = []
            duplicate_rows: list[dict[str, Any]] = []

            for row, job in items:
                sig = _job_signature(job)
                if sig in seen_sigs:
                    duplicate_rows.append(row)
                else:
                    seen_sigs.add(sig)
                    merged_items.append((row, job))

            for dup_row in duplicate_rows:
                supabase.table("job_host_status").update(
                    {
                        "status": "skipped",
                        "output": "Merged with an identical queued task on this device.",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                ).eq("id", dup_row["id"]).execute()
                _finalize_job_status(dup_row["job_id"], is_telemetry=False)

            for row, job in merged_items:
                cli_args = build_cli_args_for_host(job, hostname)
                log.info("Draining queued_offline task %s on %s", job["id"], hostname)
                output_log, exit_code = await asyncio.to_thread(_execute_subprocess, cli_args, JOB_TIMEOUT_SECONDS)
                status = "success" if exit_code == 0 else "failed"

                supabase.table("job_host_status").update(
                    {
                        "status": status,
                        "output": output_log,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                ).eq("id", row["id"]).execute()
                _finalize_job_status(job["id"], is_telemetry=False)


async def run_hosts_ini_telemetry_job(job: dict[str, Any]) -> None:
    """
    Run telemetry check across target hosts, mark online/offline in `devices`
    only after sweep completes without empty-output false offline flips, never
    add offline hosts to `queued_offline` or `job_host_status`, never mark
    the telemetry job `partial`, and drain any `queued_offline` tasks for
    hosts that came online.
    """
    job_id = job["id"]
    raw_target = str(job.get("target") or "all").strip()
    targets = await asyncio.to_thread(resolve_target_devices, raw_target)

    if not targets:
        supabase.table("jobs").update(
            {
                "status": "completed",
                "output_log": "No hosts found in inventory/hosts.ini or devices table.",
                "exit_code": 0,
                "finished_at": datetime.now(timezone.utc).isoformat(),
            }
        ).eq("id", job_id).execute()
        return

    sem = asyncio.Semaphore(HOST_WORKERS)
    results_by_host: dict[str, dict[str, Any]] = {}

    async def _check_one(dev: dict[str, Any]) -> None:
        hostname = str(dev.get("hostname") or "").strip()
        ip_address = str(dev.get("ip_address") or "").strip()
        prev_online = bool(dev.get("is_online"))
        is_local = is_local_pseudo_host(hostname, ip_address)

        async with sem:
            if is_local:
                reachable = True
            else:
                reachable = await asyncio.to_thread(
                    ping_host,
                    ip_address,
                    dev.get("os_type", "linux"),
                )

            if not reachable and not is_local:
                keep_online = bool(prev_online)
                results_by_host[hostname] = {
                    "dev": dev,
                    "reachable": keep_online,
                    "metrics": None,
                    "output": f"Host '{hostname}' ({ip_address}) ping check failed; keeping status={'online' if keep_online else 'offline'}.",
                }
                return

            cli_args = [
                os.path.join(AUTOMATION_ROOT, "main.py"),
                "telemetry",
                "get-stats",
                "--target",
                hostname,
            ]
            output_log, rc = await asyncio.to_thread(_execute_subprocess, cli_args, 60.0)
            metrics = _parse_telemetry_metrics(output_log, hostname)

            has_any_data = bool(output_log.strip()) or any(v is not None for v in metrics.values())
            is_online_now = True if (is_local or rc == 0 or has_any_data or prev_online) else False

            results_by_host[hostname] = {
                "dev": dev,
                "reachable": is_online_now,
                "metrics": metrics,
                "output": output_log,
            }

    await asyncio.gather(*[_check_one(t) for t in targets])

    newly_online_hosts: list[str] = []
    online_count = 0
    offline_count = 0
    log_sections: list[str] = []

    for dev in targets:
        hostname = str(dev.get("hostname") or "").strip()
        res = results_by_host.get(hostname)
        if not res:
            continue

        is_online_now = bool(res["reachable"])
        prev_online = bool(dev.get("is_online"))

        await asyncio.to_thread(_update_device_state, dev, is_online_now, res.get("metrics"))

        if is_online_now:
            online_count += 1
            if not prev_online:
                newly_online_hosts.append(hostname)
            supabase.table("job_host_status").upsert(
                {
                    "job_id": job_id,
                    "hostname": hostname,
                    "status": "online",
                    "output": res.get("output") or "Host online",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
                on_conflict="job_id,hostname",
            ).execute()
            log_sections.append(f"=== {hostname} [online] ===\n{res.get('output') or 'OK'}")
        else:
            offline_count += 1
            log_sections.append(f"=== {hostname} [offline] ===")

    supabase.table("jobs").update(
        {
            "status": "completed",
            "output_log": f"Telemetry sweep complete: {online_count} online, {offline_count} offline.\n\n" + "\n\n".join(log_sections),
            "exit_code": 0,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
    ).eq("id", job_id).execute()

    if newly_online_hosts:
        await drain_queued_offline_for_online_hosts(newly_online_hosts)


async def _dispatch_host(job: dict[str, Any], device: dict[str, Any]) -> None:
    job_id = job["id"]
    hostname = str(device.get("hostname", "")).strip()
    ip_address = str(device.get("ip_address", "")).strip()
    is_local = is_local_pseudo_host(hostname, ip_address)
    is_online = True if is_local else bool(device.get("is_online"))
    is_telemetry = str(job.get("domain") or "").strip().lower() == "telemetry"

    if not is_online:
        if is_telemetry:
            return

        supabase.table("job_host_status").upsert(
            {
                "job_id": job_id,
                "hostname": hostname,
                "status": "queued_offline",
                "output": "Device is offline. Queued in job_host_status until telemetry marks it online.",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="job_id,hostname",
        ).execute()
        log.info("Job %s: %s offline -> queued_offline in job_host_status", job_id, hostname)
        return

    cli_args = build_cli_args_for_host(job, hostname)
    log.info("Job %s -> %s [host=%s]", job_id, shlex.join([PYTHON_BIN, *cli_args]), hostname)
    output_log, exit_code = await asyncio.to_thread(_execute_subprocess, cli_args, JOB_TIMEOUT_SECONDS)
    status = "success" if exit_code == 0 else "failed"

    metrics = _parse_telemetry_metrics(output_log, hostname)
    dev_update: dict[str, Any] = {
        "is_online": True,
        "last_seen": datetime.now(timezone.utc).isoformat(),
    }
    if metrics["cpu_percent"] is not None:
        dev_update["cpu_percent"] = metrics["cpu_percent"]
    if metrics["ram_percent"] is not None:
        dev_update["ram_percent"] = metrics["ram_percent"]
    if metrics["disk_percent"] is not None:
        dev_update["disk_percent"] = metrics["disk_percent"]
    supabase.table("devices").update(dev_update).eq("hostname", hostname).execute()

    supabase.table("job_host_status").upsert(
        {
            "job_id": job_id,
            "hostname": hostname,
            "status": status,
            "output": output_log,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="job_id,hostname",
    ).execute()


def _finalize_job_status(job_id: str, is_telemetry: bool = False) -> None:
    rows = (
        supabase.table("job_host_status")
        .select("*")
        .eq("job_id", job_id)
        .execute()
        .data
        or []
    )
    if not rows:
        if is_telemetry:
            supabase.table("jobs").update(
                {
                    "status": "completed",
                    "exit_code": 0,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", job_id).execute()
        return

    statuses = [r["status"] for r in rows]
    if is_telemetry:
        overall = "completed"
    elif any(s == "failed" for s in statuses):
        overall = "failed"
    elif any(s == "queued_offline" for s in statuses):
        overall = "partial"
    else:
        overall = "completed"

    aggregated = "\n\n".join(
        f"=== {r['hostname']} [{r['status']}] ===\n{r.get('output') or ''}"
        for r in rows
    )

    update: dict[str, Any] = {
        "status": overall,
        "output_log": aggregated,
    }
    if overall in ("completed", "failed"):
        update["finished_at"] = datetime.now(timezone.utc).isoformat()
        update["exit_code"] = 0 if overall == "completed" else 1

    supabase.table("jobs").update(update).eq("id", job_id).execute()


async def run_job(job: dict[str, Any]) -> None:
    job_id = job["id"]
    domain_norm = str(job.get("domain") or "").strip().lower()
    action_norm = str(job.get("action") or "").strip().lower()
    is_telemetry = domain_norm == "telemetry"

    if domain_norm == "deploy":
        async with _job_lock:
            await deployment_runner.run_deploy_job(job)
        return

    async with _job_lock:
        try:
            supabase.table("jobs").update(
                {
                    "status": "running",
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", job_id).execute()

            if is_telemetry and action_norm in ("get-stats", "get_stats", ""):
                await run_hosts_ini_telemetry_job(job)
                return

            devices = await asyncio.to_thread(resolve_target_devices, job.get("target") or "all")

            if not devices:
                supabase.table("jobs").update(
                    {
                        "status": "failed" if not is_telemetry else "completed",
                        "output_log": f"No devices matched target '{job.get('target')}'.",
                        "exit_code": 1 if not is_telemetry else 0,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ).eq("id", job_id).execute()
                return

            online_devices = [
                d for d in devices
                if bool(d.get("is_online")) or is_local_pseudo_host(str(d.get("hostname") or ""), str(d.get("ip_address") or ""))
            ]
            offline_devices = [d for d in devices if d not in online_devices]

            if not is_telemetry:
                for d in devices:
                    supabase.table("job_host_status").upsert(
                        {
                            "job_id": job_id,
                            "hostname": d["hostname"],
                            "status": "pending",
                        },
                        on_conflict="job_id,hostname",
                    ).execute()

            sem = asyncio.Semaphore(HOST_WORKERS)

            async def _bounded_dispatch(dev: dict[str, Any]) -> None:
                async with sem:
                    await _dispatch_host(job, dev)

            await asyncio.gather(*[_bounded_dispatch(d) for d in (online_devices + offline_devices)])
            await asyncio.to_thread(_finalize_job_status, job_id, is_telemetry)

        except Exception as exc:
            log.exception("Job %s crashed", job_id)
            supabase.table("jobs").update(
                {
                    "status": "failed",
                    "output_log": f"Backend error: {exc}",
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", job_id).execute()


def _select_next_prioritized_job(pending_jobs: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not pending_jobs:
        return None
    non_telemetry = [j for j in pending_jobs if str(j.get("domain") or "").strip().lower() != "telemetry"]
    if non_telemetry:
        return non_telemetry[0]
    return pending_jobs[0]


async def poll_loop() -> None:
    log.info(
        "Polling Supabase jobs table every %.0fs (non-telemetry prioritized, sequential job execution)",
        POLL_INTERVAL_SECONDS,
    )
    while True:
        try:
            pending_jobs = (
                supabase.table("jobs")
                .select("*")
                .eq("status", "pending")
                .order("created_at")
                .limit(25)
                .execute()
                .data
                or []
            )
            next_job = _select_next_prioritized_job(pending_jobs)
            if next_job:
                await run_job(next_job)
        except Exception:
            log.exception("Error while polling jobs table")

        try:
            await asyncio.wait_for(_poll_now.wait(), timeout=POLL_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
        finally:
            _poll_now.clear()


@asynccontextmanager
async def lifespan(app: FastAPI):
    poll_task = asyncio.create_task(poll_loop())
    await asyncio.to_thread(deployment_runner.recover_interrupted)
    deploy_cleanup_task = asyncio.create_task(deployment_runner.cleanup_loop())

    yield

    poll_task.cancel()
    deploy_cleanup_task.cancel()


app = FastAPI(title="Syntrix Cloud Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Remote Desktop Access (REST + WebSocket tunnel to guacd)
# ---------------------------------------------------------------------------

app.include_router(remote_access.router, prefix="/api/remote-access", tags=["remote-access"])


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/sync-now")
async def sync_now() -> dict[str, str]:
    _poll_now.set()
    return {"status": "triggered"}


@app.post("/inventory/refresh")
async def inventory_refresh() -> dict[str, Any]:
    return {"status": "ok", "rebuilt": False}


@app.get("/inventory")
async def inventory_preview() -> dict[str, str]:
    path = os.path.join(AUTOMATION_ROOT, "inventory", "hosts.ini")
    try:
        with open(path) as fh:
            return {"path": path, "content": fh.read()}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="hosts.ini not found")


@app.post("/jobs/{job_id}/run-now")
async def run_now(job_id: str) -> dict[str, str]:
    job = supabase.table("jobs").select("*").eq("id", job_id).single().execute().data
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Job status is '{job['status']}', not 'pending'")

    asyncio.create_task(run_job(job))
    return {"status": "triggered"}


SECRET_KEY = os.getenv("GUAC_ENCRYPTION_KEY", Fernet.generate_key())
cipher = Fernet(SECRET_KEY)


class RemoteConnectionRequest(BaseModel):
    hostname: str
    protocol: str
    port: int = 3389
    username: str
    password: str


@app.post("/api/remote/token")
async def generate_remote_session_token(req: RemoteConnectionRequest):
    try:
        connection_params = {
            "connection": {
                "type": req.protocol,
                "settings": {
                    "hostname": req.hostname,
                    "port": str(req.port),
                    "username": req.username,
                    "password": req.password,
                    "ignore-cert": "true",
                    "security": "any",
                    "enable-wallpaper": "false",
                    "enable-theming": "true",
                },
            }
        }
        raw_json = json.dumps(connection_params)
        encrypted_token = cipher.encrypt(raw_json.encode()).decode()
        guac_url = f"http://localhost:8080/guacamole/#/client/{encrypted_token}"
        return {"status": "success", "session_url": guac_url, "hostname": req.hostname}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create session: {str(e)}")
