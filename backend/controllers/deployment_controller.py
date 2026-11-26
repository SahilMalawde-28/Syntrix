"""
controllers/deployment_controller.py

Runs ONE deployment against ONE host by driving the playbooks in
backend/ansible/deployment/. Mirrors the other controllers (subprocess +
ansible-playbook) but streams output so the runner can publish real progress.

Used two ways:
  * imported by deployment_runner.py (normal path), and
  * from the CLI for manual/ops runs:
        python main.py deploy run --spec /path/spec.json --target <hostname>

A "spec" is a plain dict (JSON-serialisable):
{
  "job_id": "...", "deployment_type": "application|patch|file|folder",
  "target_os": "windows|linux", "artifact": {"local_path"|"local_dir", "ext",
  "sha256", "filename", "name", "manifest"}, "destination_path", "dest_filename",
  "installation_arguments", "verify_name", "overwrite_existing", "merge_existing",
  "file_mode", "reboot_after", "allow_script_execution", "patch_mode",
  "packages", "full_update_approved"
}
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from utils import deploy_validation as dv

BACKEND_DIR = Path(__file__).resolve().parents[1]
PLAYBOOK_DIR = BACKEND_DIR / "ansible" / "deployment"

HOST_TIMEOUT_SECONDS = float(os.environ.get("DEPLOY_HOST_TIMEOUT_SECONDS", "1800"))
# Windows Update / apt-dnf full upgrades legitimately take hours; a 30 min cap would kill them mid-run.
PATCH_TIMEOUT_SECONDS = float(os.environ.get("DEPLOY_PATCH_TIMEOUT_SECONDS", "14400"))


def timeout_for(spec: dict) -> float:
    """Per-host wall-clock limit: long for update-style patching, normal otherwise."""
    if spec.get("deployment_type") == "patch" and spec.get("patch_mode") in ("update_all", "update_packages"):
        return max(HOST_TIMEOUT_SECONDS, PATCH_TIMEOUT_SECONDS)
    return HOST_TIMEOUT_SECONDS

_STAGE_RE = re.compile(r"^TASK \[\[(\d+)/(\d+)\]\s*(.*?)\]\s*\*+")
_EXIT_RE = re.compile(r"SYNTRIX_EXIT_CODE=(-?\d+)")
_STATUS_RE = re.compile(r"SYNTRIX_STATUS=(\w+)")
_FATAL_RE = re.compile(r"^fatal: \[[^\]]+\]: (FAILED|UNREACHABLE)!")

# Share of the progress bar owned by the main playbook vs the verification pass.
_MAIN_SPAN = (0, 85)
_VERIFY_SPAN = (85, 99)


@dataclass
class HostResult:
    status: str                    # success | skipped | failed | unreachable
    exit_code: Optional[int]
    stdout: str
    stderr: str
    error_summary: Optional[str] = None


# ---------------------------------------------------------------------------
# Playbook selection + variable building
# ---------------------------------------------------------------------------

def select_playbook(spec: dict) -> str:
    t, os_ = spec["deployment_type"], spec["target_os"]
    if t == "application":
        return f"install_{os_}.yml"
    if t == "patch":
        return f"patch_{os_}.yml"
    if t == "file":
        return "deploy_file.yml"
    if t == "folder":
        return "deploy_folder.yml"
    raise dv.DeployValidationError(f"unknown deployment type {t!r}")


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9._-]+", "-", (name or "app").lower()).strip("-.")
    return s[:60] or "app"


def build_vars(spec: dict, hostname: str) -> dict:
    """Translate a spec into the dep_* variables the playbooks expect (validating again)."""
    dv.validate_hostname(hostname)
    t, os_ = spec["deployment_type"], spec["target_os"]
    art = spec.get("artifact") or {}
    job_id = str(spec["job_id"])

    v: dict = {
        "target_hosts": hostname,
        "dep_job_id": job_id,
        "dep_type": t,
        "dep_target_os": os_,
        "dep_reboot_after": bool(spec.get("reboot_after")),
        "dep_overwrite": bool(spec.get("overwrite_existing")),
        "dep_merge": bool(spec.get("merge_existing", True)),
    }
    if spec.get("file_mode"):
        v["dep_file_mode"] = str(spec["file_mode"])

    if os_ == "windows":
        v["dep_remote_dir"] = f"C:\\Windows\\Temp\\syntrix-deploy-{job_id}"
    else:
        v["dep_remote_dir"] = f"/var/tmp/syntrix-deploy-{job_id}"

    def package_vars(ext: str, *, patch: bool) -> None:
        dv.validate_artifact_extension("patch" if patch else "application", os_, f"x{ext}")
        v["dep_local_src"] = art["local_path"]
        v["dep_sha256"] = dv.validate_sha256(art["sha256"])
        v["dep_ext"] = ext
        v["dep_remote_name"] = f"installer{ext}"
        args = dv.validate_install_args(spec.get("installation_arguments"))
        if os_ == "windows":
            if not args:
                if ext in (".msi", ".msp"):
                    args = "/qn /norestart"
                elif ext == ".msu":
                    args = "/quiet /norestart"
                else:
                    raise dv.DeployValidationError(
                        ".exe installers need explicit silent-install arguments (e.g. /S or /VERYSILENT)"
                    )
            v["dep_args"] = args
        else:
            v["dep_args_list"] = dv.split_args_posix(args) if args else []
            v["dep_allow_script"] = bool(spec.get("allow_script_execution"))
            if ext == ".sh" and not v["dep_allow_script"]:
                raise dv.DeployValidationError(
                    "shell scripts are only executed with explicit administrator authorisation"
                )
            v["dep_appimage_dest"] = f"/opt/syntrix-apps/{_slug(art.get('name') or art.get('filename'))}.AppImage"

    if t == "application":
        package_vars(art["ext"], patch=False)
        if spec.get("verify_name"):
            v["dep_verify_names"] = [spec["verify_name"]]

    elif t == "patch":
        mode = spec["patch_mode"]
        v["dep_patch_mode"] = mode
        v["dep_full_update_approved"] = bool(spec.get("full_update_approved"))
        if mode == "update_all" and not v["dep_full_update_approved"]:
            raise dv.DeployValidationError("system-wide update was not explicitly approved")
        if mode == "package_file":
            package_vars(art["ext"], patch=True)
            if spec.get("verify_name"):
                v["dep_verify_names"] = [spec["verify_name"]]
        elif mode == "update_packages":
            v["dep_packages"] = dv.validate_package_names(spec.get("packages") or [])
            if not v["dep_packages"]:
                raise dv.DeployValidationError("no packages/KB ids given")
            v["dep_verify_names"] = list(v["dep_packages"])
        # update_all: nothing to verify beyond module success

    elif t == "file":
        dest_dir = dv.validate_dest_dir(os_, spec["destination_path"])
        fname = spec.get("dest_filename") or art["filename"]
        v["dep_dest_dir"] = dest_dir
        v["dep_dest_path"] = dv.validate_file_target(os_, dest_dir, fname)
        v["dep_local_src"] = art["local_path"]
        v["dep_sha256"] = dv.validate_sha256(art["sha256"])

    elif t == "folder":
        dest_dir = dv.validate_dest_dir(os_, spec["destination_path"])
        v["dep_dest_dir"] = dest_dir
        v["dep_local_src_dir"] = art["local_dir"]
        v["dep_dir_mode"] = "0755"
        manifest = art["manifest"]
        dv.validate_manifest(os_, manifest, max_files=5000, max_total_bytes=1 << 42)
        v["dep_manifest_check"] = [{"path": m["path"], "sha256": m["sha256"]} for m in manifest]

    return v


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _inventory() -> str:
    return os.environ.get("SYNTRIX_INVENTORY") or str(BACKEND_DIR / "inventory" / "hosts.ini")


def _run_playbook(
    playbook: str,
    variables: dict,
    hostname: str,
    *,
    span: tuple[int, int],
    on_progress: Optional[Callable[[str, int], None]],
    timeout: float,
    on_line: Optional[Callable[[str], None]] = None,
) -> tuple[int, str, str]:
    """Run one playbook, streaming stdout/stderr. Returns (rc, stdout, stderr)."""
    fd, vars_path = tempfile.mkstemp(prefix="syntrix-vars-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(variables, fh)
        os.chmod(vars_path, 0o600)

        cmd = [
            "ansible-playbook",
            "-i", _inventory(),
            "-l", hostname,
            str(PLAYBOOK_DIR / playbook),
            "-e", f"@{vars_path}",
        ]
        env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0")
        proc = subprocess.Popen(
            cmd, cwd=BACKEND_DIR, env=env, text=True, errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )

        out_lines: list[str] = []
        err_lines: list[str] = []
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass

        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()

        def _drain_err() -> None:
            for line in proc.stderr:  # type: ignore[union-attr]
                err_lines.append(line.rstrip("\n"))
                if on_line:
                    on_line("[stderr] " + line.rstrip("\n"))

        t_err = threading.Thread(target=_drain_err, daemon=True)
        t_err.start()

        lo, hi = span
        pending: Optional[tuple[int, int, str]] = None   # banner seen, not yet known to have run
        best = -1

        def _commit(stage: tuple[int, int, str]) -> None:
            nonlocal best
            n, total, label = stage
            # stage n is *starting*: n-1 stages are genuinely complete
            pct = lo + int((hi - lo) * (n - 1) / max(total, 1))
            if pct >= best and on_progress:
                best = pct
                on_progress(label, pct)

        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip("\n")
            out_lines.append(line)
            if on_line:
                on_line(line)
            # Ansible prints a TASK banner even for tasks skipped by `when`.
            # Only count a stage once its first result line shows it really ran.
            if pending is not None and line.strip():
                if not line.startswith("skipping:"):
                    _commit(pending)
                pending = None
            m = _STAGE_RE.match(line)
            if m:
                pending = (int(m.group(1)), int(m.group(2)), m.group(3))

        rc = proc.wait()
        timer.cancel()
        t_err.join(timeout=5)
        if timed_out.is_set():
            err_lines.append(f"Timed out after {timeout:.0f}s and was killed.")
            rc = -9
        return rc, "\n".join(out_lines), "\n".join(err_lines)
    finally:
        try:
            os.unlink(vars_path)
        except OSError:
            pass


def _summarise_failure(stdout: str, stderr: str) -> str:
    lines = stdout.splitlines()
    for i, ln in enumerate(lines):
        if _FATAL_RE.match(ln):
            for nxt in lines[i: i + 25]:
                m = re.match(r"^\s*(msg|stderr|reason):\s*(.+)$", nxt)
                if m:
                    return m.group(2).strip()[:400]
            return ln[:400]
    if stderr.strip():
        return stderr.strip().splitlines()[-1][:400]
    return "Playbook failed (no error message captured)"


def run_for_host(
    spec: dict,
    hostname: str,
    *,
    on_progress: Optional[Callable[[str, int], None]] = None,
    on_line: Optional[Callable[[str], None]] = None,
    timeout: Optional[float] = None,
) -> HostResult:
    """Run the deployment for one host: main playbook, then verification."""
    if timeout is None:
        timeout = timeout_for(spec)
    try:
        variables = build_vars(spec, hostname)
    except (dv.DeployValidationError, KeyError) as exc:
        return HostResult("failed", None, "", str(exc), f"Rejected before execution: {exc}")

    playbook = select_playbook(spec)
    rc, out, err = _run_playbook(
        playbook, variables, hostname, span=_MAIN_SPAN, on_progress=on_progress, timeout=timeout, on_line=on_line
    )
    codes = _EXIT_RE.findall(out)
    installer_code = int(codes[-1]) if codes else None

    if rc != 0:
        status = "unreachable" if (rc == 4 or "UNREACHABLE!" in out) else "failed"
        summary = _summarise_failure(out, err)
        if status == "unreachable":
            summary = "Host unreachable over " + ("WinRM" if spec["target_os"] == "windows" else "SSH") + f": {summary}"
        return HostResult(status, installer_code if installer_code is not None else rc, out, err, summary)

    skipped = "SYNTRIX_STATUS=skipped_existing" in out
    if skipped:
        variables["dep_skipped_existing"] = True

    v_rc, v_out, v_err = _run_playbook(
        "verify_deployment.yml", variables, hostname,
        span=_VERIFY_SPAN, on_progress=on_progress, timeout=min(timeout, 600), on_line=on_line,
    )
    out_all = out + "\n\n----- verification -----\n" + v_out
    err_all = (err + "\n" + v_err).strip()
    if v_rc != 0:
        return HostResult(
            "failed", installer_code if installer_code is not None else v_rc, out_all, err_all,
            "Deployed, but post-deployment verification FAILED: " + _summarise_failure(v_out, v_err),
        )
    if skipped:
        return HostResult("skipped", 0, out_all, err_all, "Destination file already exists; overwrite not enabled")
    return HostResult("success", installer_code if installer_code is not None else 0, out_all, err_all)


# ---------------------------------------------------------------------------
# CLI entry (python main.py deploy run --spec spec.json --target host)
# ---------------------------------------------------------------------------

def run_deploy_cli(args) -> None:
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    last = {"t": 0.0}

    def show(label: str, pct: int) -> None:
        if label and time.time() - last["t"] > 0.2:
            print(f"[{pct:3d}%] {label}")
            last["t"] = time.time()

    res = run_for_host(spec, args.target, on_progress=show)
    print(res.stdout)
    if res.stderr:
        print(res.stderr)
    print(json.dumps({"status": res.status, "exit_code": res.exit_code, "error": res.error_summary}))
    raise SystemExit(0 if res.status in ("success", "skipped") else 1)
