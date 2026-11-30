"""
Syntrix Cloud — Central Backend

- Polls Supabase `jobs` for `pending` non-reachability jobs and runs them
  sequentially (`MAX_CONCURRENT_JOBS = 1` by default).
- Runs a background reachability loop (`win_ping` for Windows, `ping` for
  Linux) on the backend/Docker container itself so `devices.is_online` and
  `last_seen` stay current without manual frontend clicks.
- Replays any `job_host_status` rows stuck in `queued_offline` whenever the
  target host is confirmed online (both via background checks and manual
  `/api/reachability/check` pings) and re-finalizes the parent job.

Run standalone:
    uvicorn server:app --host 0.0.0.0 --port 8080
"""

import asyncio
import configparser
import inspect
import json
import logging
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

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
REACHABILITY_INTERVAL_SECONDS = float(os.environ.get("REACHABILITY_INTERVAL_SECONDS", "45"))
JOB_TIMEOUT_SECONDS = float(os.environ.get("JOB_TIMEOUT_SECONDS", "1800"))
PING_TIMEOUT_SECONDS = float(os.environ.get("PING_TIMEOUT_SECONDS", "10"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "1"))
HOST_WORKERS = int(os.environ.get("HOST_WORKERS", "6"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("syntrix-backend")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
_db_lock = threading.Lock()

sys.path.insert(0, AUTOMATION_ROOT)

import deployment_runner  # noqa: E402
from routers import remote_access  # noqa: E402


def _noop_ping(*args: Any, **kwargs: Any) -> bool:
    return False


def _noop_rebuild_hosts_ini(*args: Any, **kwargs: Any) -> None:
    return None


def _probe_device_reachable(ip_or_host: str, os_type: str = "linux", timeout: float = 3.0) -> bool:
    target = str(ip_or_host or "").strip()
    if not target:
        return False
    if target.lower() in {"wsl_local", "win_local", "localhost", "127.0.0.1"}:
        return True
    ports = [5985, 5986] if str(os_type or "").strip().lower() == "windows" else [22]
    for port in ports:
        try:
            with socket.create_connection((target, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _call_configure(fn: Any, candidates_by_name: dict[str, Any], fallback_positional: list[Any]) -> None:
    sig = inspect.signature(fn)
    params = [
        p for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_positional = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())

    args: list[Any] = []
    for idx, param in enumerate(params):
        if param.name in candidates_by_name:
            args.append(candidates_by_name[param.name])
        elif idx < len(fallback_positional):
            args.append(fallback_positional[idx])
        elif param.default is not inspect.Parameter.empty:
            break
        else:
            args.append(None)

    if has_var_positional and len(args) < len(fallback_positional):
        args.extend(fallback_positional[len(args):])

    fn(*args)


_call_configure(
    deployment_runner.configure,
    {
        "sb": supabase,
        "supabase": supabase,
        "client": supabase,
        "supabase_url": SUPABASE_URL,
        "url": SUPABASE_URL,
        "service_key": SUPABASE_SERVICE_ROLE_KEY,
        "supabase_key": SUPABASE_SERVICE_ROLE_KEY,
        "ping_host": _noop_ping,
        "ping": _noop_ping,
        "rebuild_hosts_ini": _noop_rebuild_hosts_ini,
        "rebuild_ini": _noop_rebuild_hosts_ini,
    },
    [supabase, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, _noop_ping, _noop_rebuild_hosts_ini],
)

_call_configure(
    remote_access.configure,
    {
        "sb": supabase,
        "supabase": supabase,
        "client": supabase,
        "ping_host": _noop_ping,
        "ping": _noop_ping,
        "rebuild_hosts_ini": _noop_rebuild_hosts_ini,
        "rebuild_ini": _noop_rebuild_hosts_ini,
    },
    [supabase, _noop_ping, _noop_rebuild_hosts_ini],
)

from routers import backups  # noqa: E402

_call_configure(
    backups.configure,
    {
        "sb": supabase,
        "supabase": supabase,
        "client": supabase,
        "ping_host": _probe_device_reachable,
        "ping": _probe_device_reachable,
    },
    [supabase, _probe_device_reachable],
)

_poll_now = asyncio.Event()
_job_lock = asyncio.Lock()

KNOWN_DOMAIN_FLAGS: dict[str, list[str]] = {
    "user": ["target", "username", "group", "command", "password", "password_hash"],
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
    with _db_lock:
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


def _iter_json_objects(raw_output: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    idx = 0
    length = len(raw_output)
    while idx < length:
        brace_idx = raw_output.find("{", idx)
        if brace_idx == -1:
            break
        try:
            obj, next_idx = decoder.raw_decode(raw_output, brace_idx)
            if isinstance(obj, dict):
                objects.append(obj)
            idx = next_idx
        except json.JSONDecodeError:
            idx = brace_idx + 1
    return objects


def _parse_windows_table_metrics(unescaped: str) -> dict[str, float | None]:
    ram_pct: float | None = None
    disk_pct: float | None = None

    mem_match = re.search(
        r"TotalPhys_MB\s+FreePhys_MB\s*\n[-]+\s+[-]+\s*\n\s*([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)",
        unescaped,
        flags=re.IGNORECASE,
    )
    if mem_match:
        try:
            total_mb = float(mem_match.group(1))
            free_mb = float(mem_match.group(2))
            if total_mb > 0:
                ram_pct = round(max(0.0, min(100.0, ((total_mb - free_mb) / total_mb) * 100.0)), 1)
        except ValueError:
            pass

    disk_match = re.search(
        r"(?m)^\s*\"?C\"?\s*(?:,\s*\n|\s+)[^\n0-9-]*?([0-9]+(?:\.[0-9]+)?)\s*(?:,\s*\n|\s+)([0-9]+(?:\.[0-9]+)?)",
        unescaped,
    )
    if disk_match:
        try:
            size_gb = float(disk_match.group(1))
            free_gb = float(disk_match.group(2))
            if size_gb > 0:
                disk_pct = round(max(0.0, min(100.0, ((size_gb - free_gb) / size_gb) * 100.0)), 1)
        except ValueError:
            pass

    return {"ram_percent": ram_pct, "disk_percent": disk_pct}


def _parse_metrics(raw_output: str, hostname: str) -> dict[str, float | None]:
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

    for payload in _iter_json_objects(raw_output):
        host_obj = (payload.get("hosts") or {}).get(hostname)
        if not isinstance(host_obj, dict):
            for n in payload.get("nodes") or []:
                if isinstance(n, dict) and str(n.get("name") or "").strip() == hostname:
                    host_obj = n
                    break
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

    if ram is None or disk is None:
        win_metrics = _parse_windows_table_metrics(unescaped)
        if ram is None and win_metrics["ram_percent"] is not None:
            ram = win_metrics["ram_percent"]
        if disk is None and win_metrics["disk_percent"] is not None:
            disk = win_metrics["disk_percent"]

    return {"cpu_percent": cpu, "ram_percent": ram, "disk_percent": disk}


def _update_device_online_state(
    device: dict[str, Any],
    is_online: bool,
    metrics: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    hostname = str(device.get("hostname") or "").strip()
    ip_address = str(device.get("ip_address") or "").strip()
    effective_online = True if is_local_pseudo_host(hostname, ip_address) else bool(is_online)

    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "hostname": hostname,
        "is_online": effective_online,
        "last_seen": now_iso,
    }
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

    with _db_lock:
        if device.get("id"):
            supabase.table("devices").update(payload).eq("id", device["id"]).execute()
        else:
            existing = supabase.table("devices").select("id").eq("hostname", hostname).execute().data or []
            if existing:
                supabase.table("devices").update(payload).eq("hostname", hostname).execute()
            else:
                supabase.table("devices").insert(payload).execute()

    return {
        "hostname": hostname,
        "ip_address": ip_address,
        "is_online": effective_online,
        "last_seen": now_iso,
    }


async def _probe_single_host(dev: dict[str, Any], timeout: float = PING_TIMEOUT_SECONDS) -> tuple[str, bool]:
    hostname = str(dev.get("hostname") or "").strip()
    ip_address = str(dev.get("ip_address") or "").strip()
    os_type = str(dev.get("os_type") or "linux").strip().lower()

    if is_local_pseudo_host(hostname, ip_address):
        return hostname, True

    module_name = "win_ping" if os_type == "windows" else "ping"
    cmd = [
        "ansible",
        "-i",
        os.path.join(AUTOMATION_ROOT, "inventory", "hosts.ini"),
        hostname,
        "-m",
        module_name,
    ]

    def _run_probe() -> bool:
        try:
            res = subprocess.run(
                cmd,
                cwd=AUTOMATION_ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
            out = res.stdout.decode(errors="replace").lower()
            return res.returncode == 0 and ("pong" in out or "success" in out)
        except Exception:
            return False

    ok = await asyncio.to_thread(_run_probe)
    return hostname, ok


def _classify_host_execution(output_log: str, exit_code: int) -> str:
    lowered = (output_log or "").lower()
    if "queued_offline" in lowered or "device is offline" in lowered or "device unreachable" in lowered:
        return "queued_offline"
    return "success" if exit_code == 0 else "failed"


def _persist_host_result(
    job_id: str,
    hostname: str,
    status: str,
    output_log: str,
    metrics: dict[str, float | None],
    fallback_online: bool,
) -> None:
    with _db_lock:
        rows = supabase.table("devices").select("is_online").eq("hostname", hostname).limit(1).execute().data or []
        if rows and rows[0].get("is_online") is not None:
            current_online = bool(rows[0]["is_online"])
        else:
            current_online = bool(fallback_online)

        dev_update: dict[str, Any] = {
            "is_online": True if status == "success" else (False if status == "queued_offline" else current_online),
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


async def _dispatch_host(job: dict[str, Any], device: dict[str, Any]) -> str:
    job_id = job["id"]
    hostname = str(device.get("hostname", "")).strip()

    cli_args = build_cli_args_for_host(job, hostname)
    log.info("Job %s -> %s [host=%s]", job_id, shlex.join([PYTHON_BIN, *cli_args]), hostname)
    output_log, exit_code = await asyncio.to_thread(_execute_subprocess, cli_args, JOB_TIMEOUT_SECONDS)
    status = _classify_host_execution(output_log, exit_code)
    metrics = _parse_metrics(output_log, hostname)

    await asyncio.to_thread(
        _persist_host_result,
        job_id,
        hostname,
        status,
        output_log,
        metrics,
        bool(device.get("is_online")),
    )
    return status


def _finalize_job_status(job_id: str) -> None:
    with _db_lock:
        rows = (
            supabase.table("job_host_status")
            .select("*")
            .eq("job_id", job_id)
            .execute()
            .data
            or []
        )
        if not rows:
            return

        statuses = [str(r.get("status") or "").lower() for r in rows]
        if any(s == "failed" for s in statuses):
            overall = "failed"
        elif any(s == "queued_offline" for s in statuses):
            overall = "partial" if any(s == "success" for s in statuses) else "queued_offline"
        else:
            overall = "completed"

        aggregated = "\n\n".join(
            f"=== {r['hostname']} [{r['status']}] ===\n{r.get('output') or ''}"
            for r in rows
        )

        supabase.table("jobs").update(
            {
                "status": overall,
                "output_log": aggregated,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "exit_code": 0 if overall == "completed" else 1,
            }
        ).eq("id", job_id).execute()


async def replay_queued_offline_for_hosts(online_hostnames: list[str]) -> int:
    clean_hosts = sorted({h.strip() for h in online_hostnames if h and h.strip()})
    if not clean_hosts:
        return 0

    async with _job_lock:
        with _db_lock:
            queued_rows = (
                supabase.table("job_host_status")
                .select("*")
                .eq("status", "queued_offline")
                .in_("hostname", clean_hosts)
                .order("updated_at")
                .execute()
                .data
                or []
            )
        if not queued_rows:
            return 0

        log.info(
            "Found %d queued_offline host task(s) for online hosts %s — replaying now",
            len(queued_rows),
            ", ".join(clean_hosts),
        )

        affected_job_ids: set[str] = set()
        replayed = 0

        for row in queued_rows:
            job_id = str(row.get("job_id") or "").strip()
            hostname = str(row.get("hostname") or "").strip()
            if not job_id or not hostname:
                continue

            with _db_lock:
                job_rows = supabase.table("jobs").select("*").eq("id", job_id).limit(1).execute().data or []
            if not job_rows:
                continue
            job = job_rows[0]

            if str(job.get("domain") or "").strip().lower() == "deploy":
                continue

            with _db_lock:
                supabase.table("job_host_status").update(
                    {
                        "status": "running",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                ).eq("job_id", job_id).eq("hostname", hostname).execute()

            await _dispatch_host(job, {"hostname": hostname, "is_online": True})
            affected_job_ids.add(job_id)
            replayed += 1

        for jid in affected_job_ids:
            await asyncio.to_thread(_finalize_job_status, jid)

        return replayed


async def check_reachability(target: str = "all") -> dict[str, Any]:
    targets = await asyncio.to_thread(resolve_target_devices, target)
    sem = asyncio.Semaphore(max(1, HOST_WORKERS))

    async def _bounded_probe(dev: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        async with sem:
            _, ok = await _probe_single_host(dev, timeout=PING_TIMEOUT_SECONDS)
            return dev, ok

    results = await asyncio.gather(*[_bounded_probe(d) for d in targets])
    statuses: list[dict[str, Any]] = []
    online_count = 0
    offline_count = 0
    online_hosts: list[str] = []
    recovered_hosts: list[str] = []

    for dev, ok in results:
        was_online = bool(dev.get("is_online"))
        updated = await asyncio.to_thread(_update_device_online_state, dev, ok)
        statuses.append(updated)
        if updated["is_online"]:
            online_count += 1
            if updated["hostname"]:
                online_hosts.append(updated["hostname"])
                if not was_online:
                    recovered_hosts.append(updated["hostname"])
        else:
            offline_count += 1

    replayed_count = await replay_queued_offline_for_hosts(online_hosts)

    if recovered_hosts or replayed_count > 0:
        log.info(
            "Online hosts (%s) triggered %d queued_offline replay(s) — waking job poller",
            ", ".join(recovered_hosts or online_hosts),
            replayed_count,
        )
        _poll_now.set()

    return {
        "target": target,
        "total": len(statuses),
        "online": online_count,
        "offline": offline_count,
        "recovered_hosts": recovered_hosts,
        "replayed_queued_jobs": replayed_count,
        "devices": statuses,
    }


async def run_job(job: dict[str, Any]) -> None:
    job_id = job["id"]
    domain_norm = str(job.get("domain") or "").strip().lower()

    if domain_norm == "deploy":
        async with _job_lock:
            await deployment_runner.run_deploy_job(job)
        return

    async with _job_lock:
        try:
            with _db_lock:
                supabase.table("jobs").update(
                    {
                        "status": "running",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                    }
                ).eq("id", job_id).execute()

            devices = await asyncio.to_thread(resolve_target_devices, job.get("target") or "all")

            if not devices:
                with _db_lock:
                    supabase.table("jobs").update(
                        {
                            "status": "failed",
                            "output_log": f"No devices matched target '{job.get('target')}'.",
                            "exit_code": 1,
                            "finished_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ).eq("id", job_id).execute()
                return

            with _db_lock:
                for d in devices:
                    supabase.table("job_host_status").upsert(
                        {
                            "job_id": job_id,
                            "hostname": d["hostname"],
                            "status": "pending",
                        },
                        on_conflict="job_id,hostname",
                    ).execute()

            sem = asyncio.Semaphore(max(1, HOST_WORKERS))

            async def _bounded_dispatch(dev: dict[str, Any]) -> None:
                async with sem:
                    await _dispatch_host(job, dev)

            await asyncio.gather(*[_bounded_dispatch(d) for d in devices])
            await asyncio.to_thread(_finalize_job_status, job_id)

        except Exception as exc:
            log.exception("Job %s crashed", job_id)
            with _db_lock:
                supabase.table("jobs").update(
                    {
                        "status": "failed",
                        "output_log": f"Backend error: {exc}",
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ).eq("id", job_id).execute()


async def poll_loop() -> None:
    log.info("Polling Supabase jobs table every %.0fs", POLL_INTERVAL_SECONDS)
    while True:
        try:
            with _db_lock:
                pending_jobs = (
                    supabase.table("jobs")
                    .select("*")
                    .eq("status", "pending")
                    .neq("domain", "telemetry")
                    .order("created_at")
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
            if pending_jobs:
                await run_job(pending_jobs[0])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Error while polling jobs table")

        try:
            await asyncio.wait_for(_poll_now.wait(), timeout=POLL_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
        finally:
            _poll_now.clear()


async def reachability_loop() -> None:
    log.info("Running background reachability checks every %.0fs", REACHABILITY_INTERVAL_SECONDS)
    while True:
        try:
            await check_reachability("all")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Error during background reachability check")
        await asyncio.sleep(REACHABILITY_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    poll_task = asyncio.create_task(poll_loop())
    reach_task = asyncio.create_task(reachability_loop())
    await asyncio.to_thread(deployment_runner.recover_interrupted)
    deploy_cleanup_task = asyncio.create_task(deployment_runner.cleanup_loop())
    await asyncio.to_thread(backups.recover_interrupted)

    try:
        yield
    finally:
        for task in (poll_task, reach_task, deploy_cleanup_task):
            task.cancel()
        await asyncio.gather(poll_task, reach_task, deploy_cleanup_task, return_exceptions=True)


app = FastAPI(title="Syntrix Cloud Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(remote_access.router, prefix="/api/remote-access", tags=["remote-access"])

# ---------------------------------------------------------------------------
# Versioned backups (snapshots v1, v2 ... + diff + one-click restore)
# ---------------------------------------------------------------------------

app.include_router(backups.router, prefix="/api/backups", tags=["backups"])


class ReachabilityRequest(BaseModel):
    target: str = "all"


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/reachability/check")
async def reachability_check(payload: ReachabilityRequest) -> dict[str, Any]:
    return await check_reachability(payload.target or "all")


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
    with _db_lock:
        job = supabase.table("jobs").select("*").eq("id", job_id).single().execute().data
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"Job status is '{job['status']}', not 'pending'")

    asyncio.create_task(run_job(job))
    return {"status": "triggered"}