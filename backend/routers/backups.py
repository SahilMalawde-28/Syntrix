"""
routers/backups.py - Version-controlled configuration & backup module.

  GET  /api/backups/devices                     devices the caller may back up / restore to
  GET  /api/backups/defaults/{os_family}        the smart critical defaults (linux | windows)
  GET  /api/backups/profiles?device_id=         list profiles
  POST /api/backups/profiles                    create / update a profile
  POST /api/backups/snapshot/{profile_id}       take snapshot vN (background job)
  GET  /api/backups/versions/{device_id}        version history of a device
  GET  /api/backups/version/{version_id}        one version incl. its file manifest
  GET  /api/backups/diff?base_version_id=&compare_version_id=
  POST /api/backups/restore                     push a version to any same-OS device (background job)
  GET  /api/backups/jobs/{job_id}?since=N       live status + Ansible log lines

Design notes
  * Same security model as routers/remote_access.py: server.py holds the Supabase
    SERVICE-ROLE key (RLS bypassed), so every endpoint authenticates the caller's
    Supabase JWT and re-applies the rule RLS gives the browser: HOD sees every device,
    lab_incharge only devices whose lab_id == profiles.assigned_lab.
  * Ansible runs through controllers.deployment_controller._run_playbook (the same
    engine /deployments and /remote-access use), against backend/inventory/hosts.ini.
  * Versions are immutable: rows are only ever inserted, never updated.
  * The vault (BACKUP_VAULT_DIR, default <backend>/storage/backups = the Docker volume
    `syntrix_backups`) holds the archives; Supabase holds metadata + manifests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from controllers import deployment_controller as dc
from routers import remote_access as ra

log = logging.getLogger("syntrix-backups")
router = APIRouter()

BACKEND_DIR = Path(__file__).resolve().parents[1]
PLAYBOOK_DIR = BACKEND_DIR / "ansible" / "backups"
SNAPSHOT_PLAYBOOK = PLAYBOOK_DIR / "create_backup_snapshot.yml"
RESTORE_PLAYBOOK = PLAYBOOK_DIR / "restore_backup_snapshot.yml"
VAULT = Path(os.environ.get("BACKUP_VAULT_DIR") or (BACKEND_DIR / "storage" / "backups")).resolve()
STAGING = VAULT / "_staging"
TIMEOUT = float(os.environ.get("BACKUP_TIMEOUT_SECONDS", "3600"))
ALLOWED_ROLES = ("hod", "lab_incharge")
DEFAULT_EXCLUDES = ["node_modules", ".git", "__pycache__", ".venv", "*.tmp"]

_sb = None
_ping: Optional[Callable[..., bool]] = None
_runs: dict[str, dict[str, Any]] = {}          # job_id -> live run (lines, status)
_runs_lock = threading.Lock()
_version_lock = threading.Lock()


def configure(sb, ping_host) -> None:
    global _sb, _ping
    _sb, _ping = sb, ping_host
    VAULT.mkdir(parents=True, exist_ok=True)
    STAGING.mkdir(parents=True, exist_ok=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Smart critical defaults (what is backed up when no custom paths are chosen)
# ---------------------------------------------------------------------------

DEFAULTS: dict[str, dict[str, Any]] = {
    "linux": {
        "label": "Linux (Debian / Ubuntu / RedHat)",
        "folders": [
            {"path": "~/.ssh", "type": "folder"},
            {"path": "~/.bashrc", "type": "file"},
            {"path": "~/.profile", "type": "file"},
            {"path": "~/Documents", "type": "folder"},
            {"path": "~/Desktop", "type": "folder"},
        ],
        "system_files": [
            "/etc/ssh/sshd_config", "/etc/fstab", "/etc/hosts", "/etc/netplan",
            "/etc/ufw", "/etc/crontab", "/etc/systemd/system",
        ],
        "system_exports": [
            "Installed packages list (dpkg --get-selections / rpm -qa)",
            "Enabled systemd services (systemctl list-unit-files --state=enabled)",
        ],
        # Hardware/network specific - skipped when CLONING onto another PC unless asked for.
        "machine_specific": ["/etc/fstab", "/etc/netplan"],
        "exclude_patterns": DEFAULT_EXCLUDES + [".cache"],
    },
    "windows": {
        "label": "Windows 11 Home / Pro",
        "folders": [
            {"path": "%USERPROFILE%\\Desktop", "type": "folder"},
            {"path": "%USERPROFILE%\\Documents", "type": "folder"},
            {"path": "%USERPROFILE%\\.ssh", "type": "folder"},
        ],
        "system_files": ["C:\\Windows\\System32\\drivers\\etc\\hosts"],
        "system_exports": [
            "Windows Firewall rules (netsh advfirewall export)",
            "Environment variables - Machine & User, incl. PATH (JSON)",
            "Installed programs (winget export + registry uninstall keys)",
            "Scheduled tasks metadata",
        ],
        "machine_specific": [],
        "exclude_patterns": DEFAULT_EXCLUDES + ["Temp", "$RECYCLE.BIN"],
    },
}


def _defaults_for(os_family: str) -> dict[str, Any]:
    if os_family not in DEFAULTS:
        raise HTTPException(404, "os_family must be 'linux' or 'windows'")
    return DEFAULTS[os_family]


# ---------------------------------------------------------------------------
# Auth / access  (same model as remote_access)
# ---------------------------------------------------------------------------

async def get_current_user(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    try:
        profile = await asyncio.to_thread(ra._verify_token, authorization[7:].strip())
    except PermissionError:
        raise HTTPException(401, "Invalid or expired session")
    if profile.get("role") not in ALLOWED_ROLES:
        raise HTTPException(403, "Versioned backups are limited to HOD and Lab In-Charge roles")
    return profile


DEVICE_COLS = "id,hostname,ip_address,os_type,lab_id,is_online"


def _get_device(device_id: str) -> Optional[dict[str, Any]]:
    try:
        uuid.UUID(str(device_id))
    except ValueError:
        return None
    rows = _sb.table("devices").select(DEVICE_COLS).eq("id", device_id).limit(1).execute().data or []
    return rows[0] if rows else None


def _need_device(user: dict[str, Any], device_id: str) -> dict[str, Any]:
    dev = _get_device(device_id)
    if not dev or not ra._can_access(user, dev):
        raise HTTPException(404, "Device not found")
    return dev


def _need_profile(user: dict[str, Any], profile_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        uuid.UUID(profile_id)
    except ValueError:
        raise HTTPException(404, "Profile not found")
    rows = _sb.table("backup_profiles").select("*").eq("id", profile_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Profile not found")
    return rows[0], _need_device(user, rows[0]["device_id"])


def _need_version(user: dict[str, Any], version_id: str, with_manifest: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        uuid.UUID(version_id)
    except ValueError:
        raise HTTPException(404, "Version not found")
    cols = "*" if with_manifest else "id,profile_id,device_id,version_number,commit_message,os_family,archive_path,archive_sha256,size_bytes,file_count,created_by,created_at"
    rows = _sb.table("backup_versions").select(cols).eq("id", version_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Version not found")
    return rows[0], _need_device(user, rows[0]["device_id"])


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

_WIN_PATH = re.compile(r"^([A-Za-z]:[\\/]|%[A-Za-z_]+%[\\/]?)")


def _clean_paths(os_family: str, items: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for it in items or []:
        path = str(it.get("path", "")).strip()
        typ = str(it.get("type", "folder")).strip().lower()
        if not path or len(path) > 1024 or "\x00" in path:
            raise HTTPException(422, f"Invalid path: {path[:80]!r}")
        if typ not in ("file", "folder"):
            raise HTTPException(422, f"type must be 'file' or 'folder' for {path[:80]!r}")
        if ".." in re.split(r"[\\/]", path):
            raise HTTPException(422, f"'..' is not allowed in paths: {path[:80]!r}")
        if os_family == "linux":
            if not (path.startswith("/") or path.startswith("~")):
                raise HTTPException(422, f"Linux paths must be absolute or start with ~ : {path[:80]!r}")
            if path.rstrip("/") == "":
                raise HTTPException(422, "Backing up '/' is not allowed - pick specific folders")
            path = path.rstrip("/") or "/"
        else:
            if not _WIN_PATH.match(path):
                raise HTTPException(422, f"Windows paths must start with a drive letter or %VAR% : {path[:80]!r}")
            if re.fullmatch(r"[A-Za-z]:[\\/]?", path):
                raise HTTPException(422, "Backing up a whole drive is not allowed - pick specific folders")
            path = path.rstrip("\\/")
        if path.lower() in seen:
            continue
        seen.add(path.lower())
        out.append({"path": path, "type": typ})
    if len(out) > 200:
        raise HTTPException(422, "At most 200 paths per profile")
    return out


def _clean_patterns(items: list[str]) -> list[str]:
    out = []
    for s in items or []:
        s = str(s).strip()
        if not s or len(s) > 100 or "/" in s or "\\" in s or "\x00" in s:
            raise HTTPException(422, f"Invalid exclude pattern: {s[:40]!r} (names/globs only, no slashes)")
        out.append(s)
    return out[:100]


def _resolve_paths(profile: dict[str, Any], os_family: str) -> list[dict[str, str]]:
    """User paths (+ defaults when use_defaults). Never empty: an empty selection means the defaults."""
    custom = [{"path": p["path"], "type": p.get("type", "folder")} for p in (profile.get("custom_paths") or [])]
    base = DEFAULTS[os_family]["folders"]
    merged = (base + custom) if (profile.get("use_defaults") or not custom) else custom
    seen, out = set(), []
    for p in merged:
        k = p["path"].lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _fingerprint(manifest: dict[str, Any]) -> str:
    """Hash of path -> sha256 only (sizes/modes follow the content), the dedup key."""
    h = hashlib.sha256()
    for path in sorted(manifest):
        h.update(f"{path}\0{manifest[path].get('sha256', '')}\n".encode())
    return h.hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _vault_file(rel: str) -> Path:
    p = (VAULT / rel).resolve()
    if VAULT not in p.parents:
        raise HTTPException(500, "Archive path escapes the vault")
    return p


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def _secrets() -> list[str]:
    return [s for s in (os.environ.get("ANSIBLE_BECOME_PASSWORD"), os.environ.get("ANSIBLE_WINDOWS_PASSWORD")) if s]


def _new_job(job_type: str, source: str, target: str, version_id: Optional[str], user_id: str) -> tuple[str, dict[str, Any]]:
    row = _sb.table("backup_jobs").insert({
        "job_type": job_type, "source_device_id": source, "target_device_id": target,
        "version_id": version_id, "status": "running", "created_by": user_id, "logs": "",
    }).execute().data[0]
    run = {"status": "running", "lines": [], "rc": None, "started_at": row.get("started_at") or _now(),
           "finished_at": None, "job_type": job_type, "result": None}
    with _runs_lock:
        _runs[row["id"]] = run
        done = [k for k, r in _runs.items() if r["status"] != "running"]
        for k in done[:-50]:          # keep the 50 most recent finished runs in memory (DB has them all)
            _runs.pop(k, None)
    return row["id"], run


def _finish_job(job_id: str, run: dict[str, Any], status: str, version_id: Optional[str] = None) -> None:
    run["status"] = status
    run["finished_at"] = _now()
    patch: dict[str, Any] = {"status": status, "completed_at": run["finished_at"],
                             "logs": "\n".join(run["lines"][-3000:])}
    if version_id:
        patch["version_id"] = version_id
    try:
        _sb.table("backup_jobs").update(patch).eq("id", job_id).execute()
    except Exception:  # noqa: BLE001
        log.exception("could not persist backup job %s", job_id)


def _preflight(device: dict[str, Any], run: dict[str, Any]) -> bool:
    """Inventory + reachability checks with the same messages as /remote-access."""
    host = device["hostname"]
    if ra._host_in_inventory(host) is False:
        run["lines"].append(
            f"'{host}' is registered in Syntrix but is not in the Ansible inventory ({dc._inventory()}). "
            "Run a Telemetry refresh from the Dashboard, or add it to [linux_hosts] / [windows_hosts] in backend/inventory/hosts.ini."
        )
        return False
    if _ping and not _ping(device["ip_address"], device.get("os_type", "linux")):
        run["lines"].append(f"{host} is unreachable (ping/TCP check failed). Power it on and retry.")
        return False
    return True


def _run_playbook(playbook: Path, variables: dict[str, Any], hostname: str, run: dict[str, Any]) -> int:
    masks = _secrets()

    def on_line(line: str) -> None:
        for s in masks:
            line = line.replace(s, "********")
        run["lines"].append(line)

    rc, _out, _err = dc._run_playbook(
        str(playbook), variables, hostname,
        span=(0, 100), on_progress=None, timeout=TIMEOUT, on_line=on_line,
    )
    run["rc"] = rc
    return rc


# ---------------------------------------------------------------------------
# Snapshot worker
# ---------------------------------------------------------------------------

def _run_snapshot(job_id: str, run: dict[str, Any], profile: dict[str, Any], device: dict[str, Any],
                  user: dict[str, Any], message: str, force: bool) -> None:
    sid = uuid.uuid4().hex[:12]
    stage = STAGING / sid
    try:
        if not _preflight(device, run):
            _finish_job(job_id, run, "failed")
            return
        os_family = device["os_type"]
        d = DEFAULTS[os_family]
        run["lines"].append(f"Snapshot of {device['hostname']} ({os_family}) - \"{message}\"")
        variables = {
            "target_hosts": device["hostname"], "backup_os": os_family, "snapshot_id": sid,
            "resolved_paths": _resolve_paths(profile, os_family),
            "exclude_patterns": profile.get("exclude_patterns") or DEFAULT_EXCLUDES,
            "include_system_settings": bool(profile.get("include_system_settings", True)),
            "system_files": d["system_files"], "vault_staging": str(stage),
        }
        stage.mkdir(parents=True, exist_ok=True)
        rc = _run_playbook(SNAPSHOT_PLAYBOOK, variables, device["hostname"], run)
        if rc != 0:
            run["lines"].append(f"Ansible exited with code {rc}; no version was created.")
            _finish_job(job_id, run, "failed")
            return

        archive = next((p for p in stage.glob(f"syntrix_snap_{sid}.*") if p.suffix in (".gz", ".zip")), None)
        mfile = stage / f"syntrix_snap_{sid}.manifest.json"
        if not archive or not mfile.exists():
            run["lines"].append("Playbook finished but the archive/manifest were not found in the vault staging area.")
            _finish_job(job_id, run, "failed")
            return
        doc = json.loads(mfile.read_text(encoding="utf-8-sig"))
        manifest: dict[str, Any] = doc.get("files") or {}
        for w in (doc.get("meta") or {}).get("warnings", [])[:20]:
            run["lines"].append(f"WARN {w}")
        if not manifest:
            run["lines"].append("Nothing was captured (no selected path exists on the PC). No version created.")
            _finish_job(job_id, run, "failed")
            return

        fp = _fingerprint(manifest)
        with _version_lock:
            prev = (_sb.table("backup_versions").select("version_number,manifest")
                    .eq("profile_id", profile["id"]).order("version_number", desc=True).limit(1).execute().data or [])
            if prev and not force and _fingerprint(prev[0]["manifest"]) == fp:
                run["lines"].append(
                    f"No changes since v{prev[0]['version_number']} (identical manifest) - snapshot skipped. "
                    "Use force=true to store it anyway."
                )
                run["result"] = {"skipped": True, "same_as_version": prev[0]["version_number"]}
                _finish_job(job_id, run, "completed")
                return
            number = (prev[0]["version_number"] if prev else 0) + 1
            sha = _sha256_file(archive)
            rel = f"{device['id']}/{profile['id']}/v{number}_{sha[:8]}{archive.suffix if archive.suffix == '.zip' else '.tar.gz'}"
            dest = _vault_file(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(archive), dest)
            row = _sb.table("backup_versions").insert({
                "profile_id": profile["id"], "device_id": device["id"], "version_number": number,
                "commit_message": message, "os_family": os_family, "archive_path": rel,
                "archive_sha256": sha, "size_bytes": dest.stat().st_size, "file_count": len(manifest),
                "manifest": manifest, "created_by": user["id"],
            }).execute().data[0]
        run["lines"].append(f"Stored v{number} #{sha[:7]}: {len(manifest)} files, {dest.stat().st_size} bytes.")
        run["result"] = {"version_id": row["id"], "version_number": number}
        _finish_job(job_id, run, "completed", version_id=row["id"])
    except Exception as exc:  # noqa: BLE001
        log.exception("snapshot failed")
        run["lines"].append(f"Backend error: {exc}")
        _finish_job(job_id, run, "failed")
    finally:
        shutil.rmtree(stage, ignore_errors=True)


# ---------------------------------------------------------------------------
# Restore worker
# ---------------------------------------------------------------------------

def _run_restore(job_id: str, run: dict[str, Any], version: dict[str, Any], target: dict[str, Any],
                 files: bool, system: bool, include_machine_specific: bool) -> None:
    try:
        if not _preflight(target, run):
            _finish_job(job_id, run, "failed")
            return
        archive = _vault_file(version["archive_path"])
        if not archive.exists():
            run["lines"].append(f"Archive missing from the vault: {version['archive_path']}")
            _finish_job(job_id, run, "failed")
            return
        run["lines"].append("Verifying archive integrity (SHA-256) ...")
        if _sha256_file(archive) != version["archive_sha256"]:
            run["lines"].append("INTEGRITY CHECK FAILED - the stored archive no longer matches its SHA-256. Nothing was pushed.")
            _finish_job(job_id, run, "failed")
            return
        cloning = target["id"] != version["device_id"]
        skip = [] if (include_machine_specific or not cloning) else DEFAULTS[version["os_family"]]["machine_specific"]
        run["lines"].append(
            f"Restoring v{version['version_number']} -> {target['hostname']} "
            f"({'clone onto another PC' if cloning else 'same PC'}; files={files}, system settings={system})"
        )
        if skip:
            run["lines"].append(f"Leaving machine-specific files alone while cloning: {', '.join(skip)}")
        variables = {
            "target_hosts": target["hostname"], "backup_os": version["os_family"],
            "restore_id": uuid.uuid4().hex[:12], "archive_path": str(archive),
            "restore_files": files, "restore_system_settings": system, "skip_paths": skip,
        }
        rc = _run_playbook(RESTORE_PLAYBOOK, variables, target["hostname"], run)
        _finish_job(job_id, run, "completed" if rc == 0 else "failed")
    except Exception as exc:  # noqa: BLE001
        log.exception("restore failed")
        run["lines"].append(f"Backend error: {exc}")
        _finish_job(job_id, run, "failed")


def recover_interrupted() -> None:
    """A backend restart kills running Ansible children; don't leave their jobs 'running' forever."""
    try:
        _sb.table("backup_jobs").update({
            "status": "failed", "completed_at": _now(),
            "logs": "Interrupted: the Syntrix backend restarted while this job was running.",
        }).eq("status", "running").execute()
    except Exception:  # noqa: BLE001
        log.exception("recover_interrupted failed")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class PathItem(BaseModel):
    path: str
    type: str = "folder"


class ProfileIn(BaseModel):
    profile_id: Optional[str] = None
    device_id: str
    name: str = Field(default="Default Critical System & Docs", max_length=120)
    custom_paths: list[PathItem] = []
    use_defaults: Optional[bool] = None
    exclude_patterns: Optional[list[str]] = None
    include_system_settings: bool = True


class SnapshotIn(BaseModel):
    commit_message: str = Field(min_length=1, max_length=200)
    force: bool = False


class RestoreIn(BaseModel):
    version_id: str
    target_device_id: str
    restore_files: bool = True
    restore_system_settings: bool = True
    include_machine_specific: bool = False


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/devices")
async def list_devices(user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    def load():
        q = _sb.table("devices").select(DEVICE_COLS).order("hostname")
        rows = q.execute().data or []
        return [r for r in rows if ra._can_access(user, r)]
    return await asyncio.to_thread(load)


@router.get("/defaults/{os_family}")
async def get_defaults(os_family: str, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return {"os_family": os_family, **_defaults_for(os_family)}


@router.get("/profiles")
async def list_profiles(device_id: Optional[str] = None, user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    def load():
        if device_id:
            _need_device(user, device_id)
            return _sb.table("backup_profiles").select("*").eq("device_id", device_id).order("created_at").execute().data or []
        devs = [d["id"] for d in (_sb.table("devices").select(DEVICE_COLS).execute().data or []) if ra._can_access(user, d)]
        if not devs:
            return []
        return _sb.table("backup_profiles").select("*").in_("device_id", devs).order("created_at").execute().data or []
    return await asyncio.to_thread(load)


@router.post("/profiles")
async def save_profile(body: ProfileIn, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    def save():
        dev = _need_device(user, body.device_id)
        osf = dev["os_type"]
        custom = _clean_paths(osf, [p.model_dump() for p in body.custom_paths])
        use_defaults = True if not custom else (True if body.use_defaults is None else body.use_defaults)
        if not custom:   # empty selection -> smart defaults, stored so the profile shows exactly what runs
            custom = [dict(p) for p in DEFAULTS[osf]["folders"]]
        data = {
            "device_id": dev["id"], "name": body.name.strip() or "Default Critical System & Docs",
            "use_defaults": use_defaults, "custom_paths": custom,
            "exclude_patterns": _clean_patterns(body.exclude_patterns) if body.exclude_patterns is not None else DEFAULTS[osf]["exclude_patterns"],
            "include_system_settings": body.include_system_settings, "updated_at": _now(),
        }
        if body.profile_id:
            prof, _ = _need_profile(user, body.profile_id)
            if prof["device_id"] != dev["id"]:
                raise HTTPException(422, "A profile cannot be moved to another device")
            return _sb.table("backup_profiles").update(data).eq("id", prof["id"]).execute().data[0]
        data["created_by"] = user["id"]
        return _sb.table("backup_profiles").insert(data).execute().data[0]
    return await asyncio.to_thread(save)


@router.post("/snapshot/{profile_id}", status_code=202)
async def create_snapshot(profile_id: str, body: SnapshotIn, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    def start():
        message = body.commit_message.strip()
        if not message:
            raise HTTPException(422, "commit_message must not be blank")
        profile, device = _need_profile(user, profile_id)
        with _runs_lock:
            for jid, r in _runs.items():
                if r["status"] == "running" and r.get("profile_id") == profile_id:
                    raise HTTPException(409, f"A snapshot is already running for this profile (job {jid})")
        job_id, run = _new_job("snapshot", device["id"], device["id"], None, user["id"])
        run["profile_id"] = profile_id
        threading.Thread(target=_run_snapshot, daemon=True,
                         args=(job_id, run, profile, device, user, message, body.force)).start()
        return {"job_id": job_id, "status": "running"}
    return await asyncio.to_thread(start)


@router.get("/versions/{device_id}")
async def list_versions(device_id: str, user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    def load():
        _need_device(user, device_id)
        cols = "id,profile_id,device_id,version_number,commit_message,os_family,archive_sha256,size_bytes,file_count,created_by,created_at"
        rows = (_sb.table("backup_versions").select(cols).eq("device_id", device_id)
                .order("created_at", desc=True).execute().data or [])
        names = {p["id"]: p["name"] for p in (_sb.table("backup_profiles").select("id,name").eq("device_id", device_id).execute().data or [])}
        latest: dict[str, int] = {}
        for r in rows:
            latest[r["profile_id"]] = max(latest.get(r["profile_id"], 0), r["version_number"])
        for r in rows:
            r["profile_name"] = names.get(r["profile_id"], "")
            r["tag"] = f"v{r['version_number']}"
            r["short_hash"] = r["archive_sha256"][:7]
            r["is_latest"] = r["version_number"] == latest[r["profile_id"]]
        return rows
    return await asyncio.to_thread(load)


@router.get("/version/{version_id}")
async def get_version(version_id: str, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    def load():
        v, _ = _need_version(user, version_id)
        v["tag"] = f"v{v['version_number']}"
        v["short_hash"] = v["archive_sha256"][:7]
        return v
    return await asyncio.to_thread(load)


@router.get("/diff")
async def diff_versions(base_version_id: str = Query(...), compare_version_id: str = Query(...),
                        user: dict = Depends(get_current_user)) -> dict[str, Any]:
    def run_diff():
        a, _ = _need_version(user, base_version_id)
        b, _ = _need_version(user, compare_version_id)
        if a["os_family"] != b["os_family"]:
            raise HTTPException(422, "Cannot diff a Linux version against a Windows version")
        ma, mb = a["manifest"], b["manifest"]

        def item(path: str, e: dict[str, Any], old: Optional[dict[str, Any]] = None) -> dict[str, Any]:
            out = {"path": e.get("dest") or path, "archive_path": path, "category": e.get("category"),
                   "size": e.get("size", 0), "sha256": (e.get("sha256") or "")[:7]}
            if old is not None:
                out["old_size"] = old.get("size", 0)
                out["old_sha256"] = (old.get("sha256") or "")[:7]
            return out

        added = [item(p, mb[p]) for p in sorted(mb.keys() - ma.keys())]
        removed = [item(p, ma[p]) for p in sorted(ma.keys() - mb.keys())]
        modified = [item(p, mb[p], ma[p]) for p in sorted(ma.keys() & mb.keys()) if ma[p].get("sha256") != mb[p].get("sha256")]
        return {
            "base": {"id": a["id"], "tag": f"v{a['version_number']}", "commit_message": a["commit_message"]},
            "compare": {"id": b["id"], "tag": f"v{b['version_number']}", "commit_message": b["commit_message"]},
            "added": added, "modified": modified, "removed": removed,
            "summary": {"added": len(added), "modified": len(modified), "removed": len(removed),
                        "unchanged": len(ma.keys() & mb.keys()) - len(modified)},
        }
    return await asyncio.to_thread(run_diff)


@router.post("/restore", status_code=202)
async def restore(body: RestoreIn, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    def start():
        if not (body.restore_files or body.restore_system_settings):
            raise HTTPException(422, "Choose at least one of: files/folders, system settings")
        version, _src = _need_version(user, body.version_id, with_manifest=False)
        target = _need_device(user, body.target_device_id)
        if target["os_type"] != version["os_family"]:
            raise HTTPException(422, f"OS mismatch: this version is {version['os_family']}, the target is {target['os_type']}. "
                                     "Versions can only be pushed to the same OS family.")
        with _runs_lock:
            for jid, r in _runs.items():
                if r["status"] == "running" and r.get("target_id") == target["id"]:
                    raise HTTPException(409, f"A backup job is already running on {target['hostname']} (job {jid})")
        job_id, run = _new_job("restore", version["device_id"], target["id"], version["id"], user["id"])
        run["target_id"] = target["id"]
        threading.Thread(target=_run_restore, daemon=True,
                         args=(job_id, run, version, target, body.restore_files, body.restore_system_settings,
                               body.include_machine_specific)).start()
        return {"job_id": job_id, "status": "running"}
    return await asyncio.to_thread(start)


@router.get("/jobs/{job_id}")
async def job_status(job_id: str, since: int = Query(default=0, ge=0), user: dict = Depends(get_current_user)) -> dict[str, Any]:
    def load():
        try:
            uuid.UUID(job_id)
        except ValueError:
            raise HTTPException(404, "Job not found")
        rows = _sb.table("backup_jobs").select("*").eq("id", job_id).limit(1).execute().data or []
        if not rows:
            raise HTTPException(404, "Job not found")
        job = rows[0]
        dev = _get_device(job.get("target_device_id") or job.get("source_device_id") or "")
        if not dev or not ra._can_access(user, dev):
            raise HTTPException(404, "Job not found")
        run = _runs.get(job_id)
        if run:                                   # live: in-memory lines
            lines = run["lines"]
            return {"id": job_id, "job_type": job["job_type"], "status": run["status"], "rc": run["rc"],
                    "lines": lines[since:], "next": len(lines), "result": run.get("result"),
                    "started_at": job["started_at"], "completed_at": run["finished_at"], "version_id": job.get("version_id")}
        lines = (job.get("logs") or "").splitlines()   # finished earlier / before a restart: from the DB
        return {"id": job_id, "job_type": job["job_type"], "status": job["status"], "rc": None,
                "lines": lines[since:], "next": len(lines), "result": None,
                "started_at": job["started_at"], "completed_at": job["completed_at"], "version_id": job.get("version_id")}
    return await asyncio.to_thread(load)
