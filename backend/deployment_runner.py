"""
deployment_runner.py — executes `jobs` rows whose domain == 'deploy'.

Plugs into the EXISTING queue: server.py's poll loop still picks up pending
jobs; run_job() hands deploy jobs to run_deploy_job() below. No new queue.

Because the backend uses the service-role key (RLS is bypassed), everything the
database enforced at creation time is checked AGAIN here before any host is
touched: creator's role/lab, per-device lab membership and OS, approval,
artifact integrity (SHA-256, size, magic bytes, MIME).

Per-device failures are isolated; the job ends 'completed', 'partial',
'failed' or 'cancelled' (see utils.deploy_validation.derive_job_status).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from controllers import deployment_controller as dc
from utils import deploy_validation as dv

log = logging.getLogger("syntrix-deploy")

BUCKET = "deployment-artifacts"

MAX_ARTIFACT_BYTES = int(float(os.environ.get("DEPLOY_MAX_ARTIFACT_MB", "500")) * 1024 * 1024)
MAX_FOLDER_FILES = int(os.environ.get("DEPLOY_MAX_FOLDER_FILES", "2000"))
MAX_PARALLEL_HOSTS = int(os.environ.get("DEPLOY_MAX_PARALLEL_HOSTS", "5"))
MAX_CONCURRENT_JOBS = int(os.environ.get("DEPLOY_MAX_CONCURRENT_JOBS", "2"))
CLEANUP_INTERVAL = float(os.environ.get("DEPLOY_CLEANUP_INTERVAL_SECONDS", "3600"))
STAGING_ROOT = Path(os.environ.get("DEPLOY_STAGING_DIR", str(Path(tempfile.gettempdir()) / "syntrix-deploy")))
LIVE_LOG_BYTES = 16 * 1024      # tail published while running (keeps realtime payloads small)
FINAL_LOG_BYTES = 64 * 1024     # tail stored when finished
LOG_FLUSH_SECONDS = 2.0

_sb = None
_url = ""
_key = ""
_ping: Callable[..., bool]
_rebuild: Callable[[], None]
_job_slots = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


def configure(sb, supabase_url: str, service_key: str, ping_host, rebuild_hosts_ini) -> None:
    global _sb, _url, _key, _ping, _rebuild
    _sb, _url, _key, _ping, _rebuild = sb, supabase_url.rstrip("/"), service_key, ping_host, rebuild_hosts_ini


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _secrets() -> list[str]:
    return [
        os.environ.get("ANSIBLE_BECOME_PASSWORD", ""),
        os.environ.get("ANSIBLE_WINDOWS_PASSWORD", ""),
        _key,
    ]


# ---------------------------------------------------------------------------
# Small DB helpers (sync; called from threads or short async sections)
# ---------------------------------------------------------------------------

def _host_update(job_id: str, hostname: str, **fields: Any) -> None:
    row = {"job_id": job_id, "hostname": hostname, "updated_at": _now(), **fields}
    _sb.table("job_host_status").upsert(row, on_conflict="job_id,hostname").execute()


def _first(res) -> Optional[dict]:
    data = res.data or []
    return data[0] if data else None


def _load_deployment(job_id: str) -> Optional[dict]:
    # The RPC creates both rows in one transaction, but retry briefly anyway.
    for _ in range(4):
        row = _first(_sb.table("deployment_jobs").select("*").eq("job_id", job_id).limit(1).execute())
        if row:
            return row
        time.sleep(1)
    return None


def _cancel_requested(dep_id: str) -> bool:
    row = _first(_sb.table("deployment_jobs").select("cancel_requested").eq("id", dep_id).limit(1).execute())
    return bool(row and row["cancel_requested"])


def _set_artifact(art_id: str, status: str, detail: str = "") -> None:
    _sb.table("deployment_artifacts").update({"status": status, "status_detail": detail[:500]}).eq("id", art_id).execute()


# ---------------------------------------------------------------------------
# Artifact download + verification
# ---------------------------------------------------------------------------

class ArtifactError(Exception):
    pass


def _download(key: str, dest: Path, *, expect_size: int, expect_sha: str, ext: str = "", check_magic: bool = False) -> None:
    """Stream one storage object to `dest`, hashing as we go. Raises ArtifactError."""
    url = f"{_url}/storage/v1/object/{BUCKET}/{urllib.parse.quote(key)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {_key}", "apikey": _key})
    h = hashlib.sha256()
    n = 0
    first = b""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as out:
            ctype = r.headers.get("Content-Type")
            if check_magic and not dv.check_artifact_mime(ctype):
                raise ArtifactError(f"unexpected content type {ctype!r}")
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                if not first:
                    first = chunk[:16]
                n += len(chunk)
                if n > expect_size or n > MAX_ARTIFACT_BYTES:
                    raise ArtifactError("object is larger than registered / allowed size")
                h.update(chunk)
                out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise ArtifactError(f"storage returned HTTP {exc.code} for {key}") from exc
    except urllib.error.URLError as exc:
        raise ArtifactError(f"storage unreachable: {exc.reason}") from exc
    if n != expect_size:
        raise ArtifactError(f"size mismatch for {key}: registered {expect_size}, got {n}")
    if h.hexdigest() != expect_sha:
        raise ArtifactError(f"SHA-256 mismatch for {key}: artifact was altered or corrupted")
    if check_magic and not dv.check_magic_bytes(ext, first):
        raise ArtifactError(f"file content does not look like a {ext} package (signature mismatch)")
    os.chmod(dest, 0o600)


def prepare_artifact(dep: dict, art: dict, staging: Path) -> dict:
    """Download + fully verify the artifact into `staging`. Returns spec['artifact']."""
    t, os_ = dep["deployment_type"], dep["target_os"]
    if art["status"] not in ("uploaded", "verified"):
        raise ArtifactError(f"artifact status is {art['status']!r}")
    if art["file_size"] > MAX_ARTIFACT_BYTES:
        raise ArtifactError(f"artifact exceeds the {MAX_ARTIFACT_BYTES // 1048576} MB limit")
    if art["artifact_type"] != t:
        raise ArtifactError("artifact type does not match deployment type")
    if art["operating_system"] not in (os_, "any"):
        raise ArtifactError("artifact OS does not match deployment OS")

    info = {"name": art["name"], "filename": art["original_filename"]}

    if t in ("application", "patch", "file"):
        ext = dv.validate_artifact_extension(t, os_, art["original_filename"])
        local = staging / "payload"
        _download(
            f"{art['id']}/payload", local,
            expect_size=art["file_size"], expect_sha=dv.validate_sha256(art["sha256"]),
            ext=ext, check_magic=t in ("application", "patch"),
        )
        info.update(local_path=str(local), ext=ext, sha256=art["sha256"])
        return info

    # folder
    manifest = art.get("manifest") or []
    if len(manifest) != art["file_count"]:
        raise ArtifactError("manifest file count does not match registered file_count")
    total = dv.validate_manifest(os_, manifest, max_files=MAX_FOLDER_FILES, max_total_bytes=MAX_ARTIFACT_BYTES)
    if total != art["file_size"]:
        raise ArtifactError("manifest total size does not match registered size")
    canon = "".join(f"{m['sha256']}  {m['size']}  {m['path']}\n" for m in manifest)
    if hashlib.sha256(canon.encode("utf-8")).hexdigest() != art["sha256"]:
        raise ArtifactError("folder manifest hash mismatch")
    root = (staging / "folder").resolve()
    root.mkdir(parents=True, exist_ok=True)
    for m in manifest:
        dest = (root / m["path"]).resolve()
        if root != dest and root not in dest.parents:       # belt and braces vs traversal
            raise ArtifactError(f"path escapes staging directory: {m['path']!r}")
        _download(f"{art['id']}/{m['key']}", dest, expect_size=m["size"], expect_sha=m["sha256"])
    # directories must be traversable for the Ansible copy
    for d in [root, *[p for p in root.rglob("*") if p.is_dir()]]:
        os.chmod(d, 0o700)
    info.update(local_dir=str(root), manifest=manifest, sha256=art["sha256"])
    return info


# ---------------------------------------------------------------------------
# Authorization (re-check; the service key bypasses RLS)
# ---------------------------------------------------------------------------

def _creator_scope(created_by: str) -> tuple[Optional[str], Optional[str]]:
    row = _first(_sb.table("profiles").select("role,assigned_lab").eq("id", created_by).limit(1).execute())
    if not row:
        return None, None
    return row["role"], row["assigned_lab"]


def check_device(device: Optional[dict], hostname: str, role: str, lab: Optional[str], target_os: str) -> Optional[str]:
    """Return a human-readable rejection reason, or None if the device may be targeted."""
    if device is None:
        return "Device no longer exists in the inventory"
    if str(device.get("os_type")) != target_os:
        return f"Device OS is {device.get('os_type')}, deployment targets {target_os}"
    if role != "hod" and device.get("lab_id") != lab:
        return "Device is outside the requesting user's laboratory"
    return None


# ---------------------------------------------------------------------------
# Per-host worker (runs in a thread)
# ---------------------------------------------------------------------------

class _LiveLog:
    """Publishes real progress + a scrubbed tail of live output, throttled."""

    def __init__(self, job_id: str, hostname: str):
        self.job_id, self.hostname = job_id, hostname
        self.phase, self.pct = "", 0
        self._lines: list[str] = []
        self._last = 0.0
        self._dirty = False

    def _flush(self, force: bool = False) -> None:
        if not self._dirty or (not force and time.time() - self._last < LOG_FLUSH_SECONDS):
            return
        self._last, self._dirty = time.time(), False
        tail = dv.tail_limit(dv.scrub("\n".join(self._lines), _secrets()), LIVE_LOG_BYTES)
        try:
            _host_update(self.job_id, self.hostname, phase=self.phase, progress=self.pct, stdout=tail)
        except Exception:
            log.exception("live update failed")

    def progress(self, label: str, pct: int) -> None:
        if label and label != self.phase:
            self.phase, self._dirty = label, True
        if pct >= 0 and pct > self.pct:
            self.pct, self._dirty = pct, True
        self._flush()

    def line(self, text: str) -> None:
        self._lines.append(text)
        if len(self._lines) > 600:          # bound memory; the final log comes from the controller
            del self._lines[:200]
        self._dirty = True
        self._flush()


def _host_worker(job_id: str, hostname: str, spec: dict) -> None:
    started = _now()
    attempts_row = _first(_sb.table("job_host_status").select("attempts").eq("job_id", job_id).eq("hostname", hostname).limit(1).execute())
    attempts = (attempts_row or {}).get("attempts", 0) + 1
    _host_update(job_id, hostname, status="running", started_at=started, completed_at=None,
                 phase="Starting", progress=1, attempts=attempts, exit_code=None,
                 error_summary=None, stdout=None, stderr=None)
    live = _LiveLog(job_id, hostname)
    try:
        res = dc.run_for_host(spec, hostname, on_progress=live.progress, on_line=live.line)
    except Exception as exc:  # never let one host's crash escape
        log.exception("host %s crashed", hostname)
        res = dc.HostResult("failed", None, "", str(exc), f"Runner error: {exc}")
    sec = _secrets()
    _host_update(
        job_id, hostname,
        status=res.status,
        exit_code=res.exit_code,
        stdout=dv.tail_limit(dv.scrub(res.stdout, sec), FINAL_LOG_BYTES),
        stderr=dv.tail_limit(dv.scrub(res.stderr, sec), FINAL_LOG_BYTES // 4),
        error_summary=dv.scrub(res.error_summary or "", sec) or None,
        progress=100 if res.status in ("success", "skipped") else live.pct,
        phase={"success": "Completed", "skipped": "Skipped"}.get(res.status, "Failed"),
        completed_at=_now(),
    )


# ---------------------------------------------------------------------------
# Job orchestration
# ---------------------------------------------------------------------------

def _finalize(job_id: str, dep_id: str) -> str:
    rows = _sb.table("job_host_status").select("hostname,status").eq("job_id", job_id).execute().data or []
    status = dv.derive_job_status([r["status"] for r in rows])
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    _sb.table("jobs").update({
        "status": status,
        "finished_at": _now(),
        "exit_code": 0 if status == "completed" else 1,
        "output_log": f"Deployment {status}: {summary}",
    }).eq("id", job_id).execute()
    _sb.table("deployment_jobs").update({"completed_at": _now()}).eq("id", dep_id).execute()
    return status


def _fail_all(job_id: str, dep_id: str, hostnames: list[str], reason: str) -> None:
    for h in hostnames:
        _host_update(job_id, h, status="failed", error_summary=reason[:500], stderr=reason[:2000],
                     phase="Rejected", progress=0, completed_at=_now())
    _finalize(job_id, dep_id)


async def run_deploy_job(job: dict) -> None:
    job_id = job["id"]
    async with _job_slots:
        # Atomic claim: never run an installer twice if two pollers race.
        claim = await asyncio.to_thread(
            lambda: _sb.table("jobs").update({"status": "running", "started_at": _now()})
            .eq("id", job_id).eq("status", "pending").execute()
        )
        if not claim.data:
            log.info("deploy job %s already claimed; skipping", job_id)
            return
        staging = STAGING_ROOT / job_id
        try:
            await _run_claimed(job, staging)
        except Exception as exc:
            log.exception("deploy job %s crashed", job_id)
            await asyncio.to_thread(
                lambda: _sb.table("jobs").update({
                    "status": "failed", "finished_at": _now(), "exit_code": 1,
                    "output_log": f"Backend error: {exc}",
                }).eq("id", job_id).execute()
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)   # retention: staging never outlives the job


async def _run_claimed(job: dict, staging: Path) -> None:
    job_id = job["id"]
    dep = await asyncio.to_thread(_load_deployment, job_id)
    if not dep:
        await asyncio.to_thread(lambda: _sb.table("jobs").update({
            "status": "failed", "finished_at": _now(), "exit_code": 1,
            "output_log": "No deployment specification found for this job."}).eq("id", job_id).execute())
        return
    dep_id, hostnames = dep["id"], list(dep["target_devices"])

    # --- seed rows so the UI shows every device immediately -----------------
    for h in hostnames:
        await asyncio.to_thread(_host_update, job_id, h, status="pending", phase="Queued", progress=0,
                                stdout=None, stderr=None, exit_code=None, error_summary=None,
                                started_at=None, completed_at=None)

    # --- authorization ---------------------------------------------------------
    role, lab = await asyncio.to_thread(_creator_scope, dep["created_by"])
    if role is None:
        return await asyncio.to_thread(_fail_all, job_id, dep_id, hostnames, "Creator profile not found")
    if dep["approved_by"] != dep["created_by"] or not dep.get("approved_at"):
        return await asyncio.to_thread(_fail_all, job_id, dep_id, hostnames, "Deployment was not explicitly approved")
    if role != "hod" and job["target_lab"] != lab:
        return await asyncio.to_thread(_fail_all, job_id, dep_id, hostnames,
                                       "Job lab does not match the creator's assigned laboratory")

    devices_rows = await asyncio.to_thread(
        lambda: _sb.table("devices").select("*").in_("hostname", hostnames).execute().data or [])
    by_host = {d["hostname"]: d for d in devices_rows}

    runnable: list[str] = []
    for h in hostnames:
        why = check_device(by_host.get(h), h, role, lab, dep["target_os"])
        if why:
            await asyncio.to_thread(_host_update, job_id, h, status="failed", error_summary=why,
                                    phase="Rejected", completed_at=_now())
        else:
            runnable.append(h)
    if not runnable:
        await asyncio.to_thread(_finalize, job_id, dep_id)
        return

    # --- artifact ---------------------------------------------------------------
    spec: dict = {
        "job_id": job_id, "deployment_type": dep["deployment_type"], "target_os": dep["target_os"],
        "destination_path": dep.get("destination_path"), "dest_filename": dep.get("dest_filename"),
        "installation_arguments": dep.get("installation_arguments"), "verify_name": dep.get("verify_name"),
        "overwrite_existing": dep["overwrite_existing"], "merge_existing": dep["merge_existing"],
        "file_mode": dep.get("file_mode"), "reboot_after": dep["reboot_after"],
        "allow_script_execution": dep["allow_script_execution"], "patch_mode": dep.get("patch_mode"),
        "packages": dep.get("packages") or [], "full_update_approved": dep["full_update_approved"],
        "artifact": {},
    }
    if dep.get("artifact_id"):
        art = await asyncio.to_thread(
            lambda: _first(_sb.table("deployment_artifacts").select("*").eq("id", dep["artifact_id"]).limit(1).execute()))
        if not art:
            return await asyncio.to_thread(_fail_all, job_id, dep_id, runnable, "Artifact not found")
        for h in runnable:
            await asyncio.to_thread(_host_update, job_id, h, phase="Verifying artifact", progress=2)
        try:
            staging.mkdir(parents=True, exist_ok=True)
            os.chmod(staging, 0o700)
            spec["artifact"] = await asyncio.to_thread(prepare_artifact, dep, art, staging)
            if art["status"] != "verified":
                await asyncio.to_thread(_set_artifact, art["id"], "verified", "SHA-256, size and signature verified")
        except (ArtifactError, dv.DeployValidationError) as exc:
            msg = f"Artifact rejected: {exc}"
            await asyncio.to_thread(_set_artifact, art["id"], "rejected", msg)
            return await asyncio.to_thread(_fail_all, job_id, dep_id, runnable, msg)

    # --- reachability, then inventory ------------------------------------------------
    async def probe(h: str) -> tuple[str, bool]:
        d = by_host[h]
        ok = await asyncio.to_thread(_ping, str(d.get("ip_address", "")).strip(), str(d.get("os_type", "linux")))
        await asyncio.to_thread(lambda: _sb.table("devices").update({"is_online": ok}).eq("hostname", h).execute())
        return h, ok

    probes = await asyncio.gather(*[probe(h) for h in runnable])
    online = [h for h, ok in probes if ok]
    for h, ok in probes:
        if not ok:   # 'unreachable' (NOT 'queued_offline'): the legacy sweep must never auto-run installs later
            await asyncio.to_thread(_host_update, job_id, h, status="unreachable", phase="Offline", completed_at=_now(),
                                    error_summary="Device did not respond to ping/TCP check; not attempted. Use 'Retry failed'.")
    if online:
        await asyncio.to_thread(_rebuild)

    # --- fan out, cancellation-aware ------------------------------------------------------
    cancel_ev = threading.Event()

    async def watch_cancel() -> None:
        while True:
            await asyncio.sleep(2)
            if await asyncio.to_thread(_cancel_requested, dep_id):
                cancel_ev.set()
                return

    watcher = asyncio.create_task(watch_cancel())
    sem = asyncio.Semaphore(MAX_PARALLEL_HOSTS)

    async def one(h: str) -> None:
        async with sem:
            if cancel_ev.is_set():
                await asyncio.to_thread(_host_update, job_id, h, status="cancelled", phase="Cancelled",
                                        error_summary="Cancelled before this device started", completed_at=_now())
                return
            await asyncio.to_thread(_host_worker, job_id, h, spec)

    try:
        await asyncio.gather(*[one(h) for h in online])
    finally:
        watcher.cancel()
    await asyncio.to_thread(_finalize, job_id, dep_id)


# ---------------------------------------------------------------------------
# Startup recovery + retention
# ---------------------------------------------------------------------------

def recover_interrupted() -> None:
    """Jobs left 'running' by a crashed/restarted backend would hang forever; close them honestly."""
    try:
        jobs = _sb.table("jobs").select("id").eq("domain", "deploy").eq("status", "running").execute().data or []
        for j in jobs:
            dep = _first(_sb.table("deployment_jobs").select("id").eq("job_id", j["id"]).limit(1).execute())
            rows = _sb.table("job_host_status").select("hostname,status").eq("job_id", j["id"]).in_(
                "status", ["pending", "running"]).execute().data or []
            for r in rows:
                _host_update(j["id"], r["hostname"], status="failed", phase="Interrupted", completed_at=_now(),
                             error_summary="Backend restarted while this device was in progress. Target state is "
                                           "unknown - verify the device before retrying.")
            if dep:
                _finalize(j["id"], dep["id"])
        shutil.rmtree(STAGING_ROOT, ignore_errors=True)
        if jobs:
            log.warning("closed %d interrupted deployment job(s)", len(jobs))
    except Exception:
        log.exception("deployment recovery failed")


def _purge_artifact_objects(art_id: str, manifest_keys: list[str]) -> None:
    keys = [f"{art_id}/payload", *[f"{art_id}/{k}" for k in manifest_keys]]
    # also catch anything left by an abandoned upload
    for prefix in (art_id, f"{art_id}/f"):
        try:
            for o in _sb.storage.from_(BUCKET).list(prefix, {"limit": 1000}) or []:
                if o.get("name") and o.get("id"):
                    keys.append(f"{prefix}/{o['name']}")
        except Exception:
            pass
    _sb.storage.from_(BUCKET).remove(sorted(set(keys)))


def cleanup_once() -> None:
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(hours=1)).isoformat()
    for a in _sb.table("deployment_artifacts").select("id").eq("status", "uploading").lt("created_at", stale).execute().data or []:
        _purge_artifact_objects(a["id"], [])
        _set_artifact(a["id"], "failed", "Upload was never completed")
    expired = _sb.table("deployment_artifacts").select("id,manifest").lt("expires_at", now.isoformat()).in_(
        "status", ["uploaded", "verified", "rejected"]).execute().data or []
    for a in expired:
        busy = _sb.table("deployment_jobs").select("id,jobs!inner(status)").eq("artifact_id", a["id"]).in_(
            "jobs.status", ["pending", "running"]).limit(1).execute().data
        if busy:
            continue
        _purge_artifact_objects(a["id"], [m["key"] for m in (a.get("manifest") or [])])
        _set_artifact(a["id"], "purged", "Retention period elapsed")


async def cleanup_loop() -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL)
        try:
            await asyncio.to_thread(cleanup_once)
        except Exception:
            log.exception("artifact cleanup failed")
