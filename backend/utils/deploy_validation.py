"""
utils/deploy_validation.py

Pure, dependency-free validation for the Software & File Deployment module.
Nothing in here touches the network, the database or the filesystem, so every
rule is unit-testable (see backend/tests/test_deploy_validation.py).

The same rules are mirrored in the browser (Frontend/src/lib/deployValidation.js)
for fast feedback, but THIS module is the authority: the runner re-validates
everything before any Ansible process is started.

Python 3.10 compatible (the Docker image is python:3.10-slim).
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
import shlex
from typing import Iterable, Optional

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DeployValidationError(ValueError):
    """Raised when a deployment parameter fails validation."""


# ---------------------------------------------------------------------------
# Limits (overridable from the environment by the runner)
# ---------------------------------------------------------------------------

MAX_PATH_LEN = 1024
MAX_SEGMENT_LEN = 255
MAX_ARGS_LEN = 500
MAX_REL_PATH_LEN = 1024

# ---------------------------------------------------------------------------
# Artifact extensions / magic bytes / MIME
# ---------------------------------------------------------------------------

# Per spec: Windows .exe .msi .msu .msp ; Linux .deb .rpm .sh .AppImage
APPLICATION_EXTENSIONS = {
    "windows": {".exe", ".msi", ".msu", ".msp"},
    "linux": {".deb", ".rpm", ".sh", ".appimage"},
}

# Patch *files*: Windows update packages / installer patches, Linux packages.
PATCH_EXTENSIONS = {
    "windows": {".msu", ".msp"},
    "linux": {".deb", ".rpm"},
}

_OLE2 = bytes.fromhex("D0CF11E0A1B11AE1")  # MSI / MSP (OLE2 compound file)

MAGIC_BYTES = {
    ".exe": [b"MZ"],
    ".msi": [_OLE2],
    ".msp": [_OLE2],
    ".msu": [b"MSCF"],                      # CAB container
    ".deb": [b"!<arch>\n"],                 # ar archive
    ".rpm": [bytes.fromhex("EDABEEDB")],
    ".sh": [b"#!"],
    ".appimage": [b"\x7fELF"],
}

# Content-Types we accept for stored installer artifacts. The browser upload
# always labels them application/octet-stream; anything that looks like a web
# page / JSON / script-as-text is refused outright.
ALLOWED_ARTIFACT_MIME = {
    "application/octet-stream",
    "binary/octet-stream",
    "application/x-msdownload",
    "application/x-msi",
    "application/x-ms-installer",
    "application/vnd.ms-cab-compressed",
    "application/x-rpm",
    "application/x-redhat-package-manager",
    "application/vnd.debian.binary-package",
    "application/x-debian-package",
    "application/x-sh",
    "application/x-shellscript",
    "text/x-shellscript",
    "application/x-executable",
    "application/x-elf",
    "application/vnd.appimage",
    "application/x-iso9660-appimage",
    "application/x-dosexec",
}


def normalise_ext(filename: str) -> str:
    """Lower-cased extension including the dot ('' if none)."""
    return os.path.splitext(filename or "")[1].lower()


def validate_filename(name: str, *, what: str = "filename") -> str:
    """A single path component: no separators, no control chars, not . or .."""
    if not isinstance(name, str) or not name:
        raise DeployValidationError(f"{what} is required")
    if len(name) > MAX_SEGMENT_LEN:
        raise DeployValidationError(f"{what} is too long (max {MAX_SEGMENT_LEN})")
    if name in (".", ".."):
        raise DeployValidationError(f"{what} may not be '.' or '..'")
    if "/" in name or "\\" in name:
        raise DeployValidationError(f"{what} may not contain path separators")
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise DeployValidationError(f"{what} contains control characters")
    return name


def validate_artifact_extension(deployment_type: str, target_os: str, filename: str) -> str:
    """Return the lower-cased extension, or raise if it is not allowed."""
    ext = normalise_ext(filename)
    if deployment_type == "application":
        allowed = APPLICATION_EXTENSIONS.get(target_os, set())
    elif deployment_type == "patch":
        allowed = PATCH_EXTENSIONS.get(target_os, set())
    else:
        return ext  # file/folder: any extension (content is never executed by us)
    if ext not in allowed:
        raise DeployValidationError(
            f"'{ext or filename}' is not a supported {deployment_type} package for "
            f"{target_os}; allowed: {', '.join(sorted(allowed))}"
        )
    return ext


def check_magic_bytes(ext: str, head: bytes) -> bool:
    """True if `head` (first bytes of the file) matches the expected signature."""
    sigs = MAGIC_BYTES.get(ext)
    if not sigs:
        return True  # no signature known for this type (file/folder payloads)
    return any(head.startswith(sig) for sig in sigs)


def check_artifact_mime(content_type: Optional[str]) -> bool:
    """Accept only known binary content types (parameters like charset ignored)."""
    if not content_type:
        return True  # storage did not report one; magic bytes still apply
    base = content_type.split(";", 1)[0].strip().lower()
    return base in ALLOWED_ARTIFACT_MIME


# ---------------------------------------------------------------------------
# Hostnames / package names
# ---------------------------------------------------------------------------

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:~=-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_hostname(h: str) -> str:
    if not isinstance(h, str) or not _HOSTNAME_RE.match(h):
        raise DeployValidationError(f"invalid hostname: {h!r}")
    return h


def validate_package_names(pkgs: Iterable[str]) -> list[str]:
    out = []
    for p in pkgs or []:
        if not isinstance(p, str) or not _PACKAGE_RE.match(p):
            raise DeployValidationError(f"invalid package/patch identifier: {p!r}")
        out.append(p)
    if len(out) > 100:
        raise DeployValidationError("too many packages (max 100)")
    return out


def validate_sha256(s: str) -> str:
    if not isinstance(s, str) or not _SHA256_RE.match(s):
        raise DeployValidationError("sha256 must be 64 lowercase hex characters")
    return s


# ---------------------------------------------------------------------------
# Installer / silent-install arguments
# ---------------------------------------------------------------------------

# Characters that have no business in a silent-install switch list. They are
# never interpreted by a shell here (arguments are passed as argv / typed
# PowerShell parameters) — this is defence in depth against a future change.
_FORBIDDEN_ARG_CHARS = set("&|;<>`$^\n\r\0")


def validate_install_args(args: Optional[str]) -> str:
    """Validate the free-text silent-install arguments; returns '' if none."""
    if not args:
        return ""
    if len(args) > MAX_ARGS_LEN:
        raise DeployValidationError(f"installation arguments too long (max {MAX_ARGS_LEN})")
    bad = sorted({c for c in args if c in _FORBIDDEN_ARG_CHARS or ord(c) < 32})
    if bad:
        shown = " ".join(repr(c) for c in bad)
        raise DeployValidationError(f"installation arguments contain forbidden characters: {shown}")
    return args.strip()


def split_args_posix(args: str) -> list[str]:
    """Split a Linux argument string into an argv list (no shell involved)."""
    try:
        return shlex.split(args)
    except ValueError as exc:  # unbalanced quotes
        raise DeployValidationError(f"cannot parse installation arguments: {exc}") from exc


# ---------------------------------------------------------------------------
# Destination paths
# ---------------------------------------------------------------------------

_WIN_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {
    f"lpt{i}" for i in range(1, 10)
}
_WIN_BAD_CHARS = set('<>:"|?*')

# Linux: first-segment denylist (whole subtree) ...
_LINUX_DENY_TREES = {
    "proc", "sys", "dev", "boot", "bin", "sbin",
    "lib", "lib32", "lib64", "libx32", "run",
}
# ... multi-segment denylist (whole subtree) ...
_LINUX_DENY_PREFIXES = [
    ("usr", "bin"), ("usr", "sbin"), ("usr", "lib"), ("usr", "lib32"),
    ("usr", "lib64"), ("usr", "libx32"),
    ("etc", "ssh"), ("etc", "sudoers.d"), ("etc", "pam.d"), ("etc", "security"),
    ("root", ".ssh"),
]
# ... exact top-level directories that may not be a deployment root ...
_LINUX_DENY_EXACT_DIRS = {("etc",), ("usr",), ("var",), ("home",), ("root",)}
# ... and individual files that must never be overwritten.
_LINUX_DENY_FILES = {
    ("etc", "passwd"), ("etc", "shadow"), ("etc", "group"), ("etc", "gshadow"),
    ("etc", "sudoers"), ("etc", "fstab"), ("etc", "crontab"), ("etc", "hosts"),
    ("etc", "resolv.conf"), ("etc", "ld.so.preload"),
}

_WIN_DENY_TREES = {"windows", "boot", "system volume information", "$recycle.bin", "recovery"}


def _has_control(s: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def _win_segment_ok(seg: str) -> Optional[str]:
    """Return None if OK, else a reason string."""
    if not seg or seg in (".", ".."):
        return "empty, '.' or '..' segment"
    if len(seg) > MAX_SEGMENT_LEN:
        return "segment too long"
    if any(c in _WIN_BAD_CHARS or ord(c) < 32 for c in seg):
        return "segment contains characters Windows forbids"
    if seg[-1] in " .":
        return "segment may not end with a space or a dot"
    if seg.split(".")[0].strip().lower() in _WIN_RESERVED:
        return "segment is a reserved Windows device name"
    return None


def _allowed_roots() -> list[str]:
    """Optional operator allowlist, e.g. DEPLOY_ALLOWED_DEST_ROOTS=/opt,/srv/lab,D:\\Lab"""
    raw = os.environ.get("DEPLOY_ALLOWED_DEST_ROOTS", "")
    return [r.strip() for r in raw.split(",") if r.strip()]


def validate_dest_dir(target_os: str, path: str) -> str:
    """
    Validate + normalise a destination DIRECTORY for the given OS.
    Returns the normalised absolute path; raises DeployValidationError otherwise.
    """
    if not isinstance(path, str) or not path.strip():
        raise DeployValidationError("destination path is required")
    path = path.strip()
    if len(path) > MAX_PATH_LEN:
        raise DeployValidationError(f"destination path too long (max {MAX_PATH_LEN})")
    if _has_control(path):
        raise DeployValidationError("destination path contains control characters")

    if target_os == "linux":
        norm = _validate_linux_dir(path)
    elif target_os == "windows":
        norm = _validate_windows_dir(path)
    else:
        raise DeployValidationError(f"unknown target OS: {target_os!r}")

    roots = [r for r in _allowed_roots()]
    if roots:
        if not _within_any(target_os, norm, roots):
            raise DeployValidationError(
                "destination is outside the operator-allowed roots (DEPLOY_ALLOWED_DEST_ROOTS)"
            )
    return norm


def _validate_linux_dir(path: str) -> str:
    if not path.startswith("/"):
        raise DeployValidationError("Linux destination must be an absolute path starting with '/'")
    if "\\" in path:
        raise DeployValidationError("Linux destination may not contain backslashes")
    segs = [s for s in path.split("/") if s not in ("", ".")]
    if ".." in segs:
        raise DeployValidationError("destination may not contain '..'")
    if not segs:
        raise DeployValidationError("destination may not be the filesystem root")
    if any(len(s) > MAX_SEGMENT_LEN for s in segs):
        raise DeployValidationError("a path segment is too long")
    low = tuple(s.lower() for s in segs)
    if low[0] in _LINUX_DENY_TREES:
        raise DeployValidationError(f"deploying into /{segs[0]} is not allowed")
    for pref in _LINUX_DENY_PREFIXES:
        if low[: len(pref)] == pref:
            raise DeployValidationError(f"deploying into /{'/'.join(segs[:len(pref)])} is not allowed")
    if low in _LINUX_DENY_EXACT_DIRS:
        raise DeployValidationError(f"/{segs[0]} itself is not a valid deployment target; use a sub-directory")
    if ".ssh" in low:
        raise DeployValidationError("deploying into .ssh directories is not allowed")
    return "/" + "/".join(segs)


def _validate_windows_dir(path: str) -> str:
    p = path.replace("/", "\\")
    if p.startswith("\\\\"):
        raise DeployValidationError("UNC / device paths (\\\\...) are not allowed")
    m = re.match(r"^([A-Za-z]):\\(.*)$", p)
    if not m:
        raise DeployValidationError("Windows destination must be an absolute path like C:\\Folder")
    drive, rest = m.group(1).upper(), m.group(2)
    segs = [s for s in rest.split("\\") if s != ""]
    if not segs:
        raise DeployValidationError("destination may not be a drive root")
    for s in segs:
        why = _win_segment_ok(s)
        if why:
            raise DeployValidationError(f"invalid Windows path segment {s!r}: {why}")
    if segs[0].lower() in _WIN_DENY_TREES:
        raise DeployValidationError(f"deploying into {drive}:\\{segs[0]} is not allowed")
    norm = f"{drive}:\\" + "\\".join(segs)
    if len(norm) > 248:
        raise DeployValidationError("Windows destination path too long (max 248)")
    return norm


def _within_any(target_os: str, norm: str, roots: list[str]) -> bool:
    for r in roots:
        if target_os == "linux" and r.startswith("/"):
            rr = posixpath.normpath(r)
            if norm == rr or norm.startswith(rr.rstrip("/") + "/"):
                return True
        elif target_os == "windows" and re.match(r"^[A-Za-z]:[\\/]", r):
            rr = ntpath.normpath(r.replace("/", "\\")).rstrip("\\").lower()
            n = norm.lower()
            if n == rr or n.startswith(rr + "\\"):
                return True
    return False


def validate_file_target(target_os: str, dest_dir: str, filename: str) -> str:
    """
    Validate the FINAL path of a single deployed file (dir + filename) and
    return it joined with the OS-appropriate separator.
    """
    d = validate_dest_dir(target_os, dest_dir)
    f = validate_filename(filename, what="destination filename")
    if target_os == "linux":
        segs = tuple(s.lower() for s in d.strip("/").split("/")) + (f.lower(),)
        if segs in _LINUX_DENY_FILES:
            raise DeployValidationError(f"overwriting /{'/'.join(segs)} is not allowed")
        if f.lower() in ("authorized_keys", "authorized_keys2"):
            raise DeployValidationError("deploying authorized_keys is not allowed")
        return d.rstrip("/") + "/" + f
    why = _win_segment_ok(f)
    if why:
        raise DeployValidationError(f"invalid Windows filename {f!r}: {why}")
    return d.rstrip("\\") + "\\" + f


def validate_relative_path(target_os: str, rel: str) -> str:
    """
    Validate one entry of a folder manifest. Always '/'-separated on the wire;
    returns the normalised '/'-separated relative path.
    """
    if not isinstance(rel, str) or not rel:
        raise DeployValidationError("empty relative path in folder manifest")
    if len(rel) > MAX_REL_PATH_LEN:
        raise DeployValidationError("relative path too long")
    if _has_control(rel):
        raise DeployValidationError("relative path contains control characters")
    if rel.startswith("/") or rel.startswith("\\") or re.match(r"^[A-Za-z]:", rel):
        raise DeployValidationError(f"absolute path in folder manifest: {rel!r}")
    if "\\" in rel:
        raise DeployValidationError(f"backslash in relative path: {rel!r}")
    segs = rel.split("/")
    for s in segs:
        if s in ("", ".", ".."):
            raise DeployValidationError(f"invalid segment in relative path: {rel!r}")
        if len(s) > MAX_SEGMENT_LEN:
            raise DeployValidationError("relative path segment too long")
        if target_os == "windows":
            why = _win_segment_ok(s)
            if why:
                raise DeployValidationError(f"{rel!r}: {why}")
        else:
            if s.lower() == ".ssh" or s.lower() in ("authorized_keys", "authorized_keys2"):
                raise DeployValidationError(f"{rel!r}: deploying SSH key material is not allowed")
    return "/".join(segs)


def validate_manifest(target_os: str, manifest: list, *, max_files: int, max_total_bytes: int) -> int:
    """
    Validate a folder manifest [{path,size,sha256,key}, ...].
    Returns the total byte size. Detects duplicates (case-insensitively on
    Windows, where 'A.txt' and 'a.txt' would collide).
    """
    if not isinstance(manifest, list) or not manifest:
        raise DeployValidationError("folder manifest is empty")
    if len(manifest) > max_files:
        raise DeployValidationError(f"folder has {len(manifest)} files; limit is {max_files}")
    seen = set()
    total = 0
    for ent in manifest:
        if not isinstance(ent, dict):
            raise DeployValidationError("malformed manifest entry")
        rel = validate_relative_path(target_os, ent.get("path"))
        key = rel.lower() if target_os == "windows" else rel
        if key in seen:
            raise DeployValidationError(f"duplicate path in folder: {rel!r}")
        seen.add(key)
        validate_sha256(ent.get("sha256"))
        size = ent.get("size")
        if not isinstance(size, int) or size < 0:
            raise DeployValidationError(f"bad size for {rel!r}")
        k = ent.get("key")
        if not isinstance(k, str) or not re.match(r"^f/\d{1,6}$", k):
            raise DeployValidationError(f"bad storage key for {rel!r}")
        total += size
    if total > max_total_bytes:
        raise DeployValidationError(f"folder is {total} bytes; limit is {max_total_bytes}")
    return total


# ---------------------------------------------------------------------------
# Result bookkeeping
# ---------------------------------------------------------------------------

OK_STATUSES = {"success", "skipped"}
BAD_STATUSES = {"failed", "unreachable"}


def derive_job_status(host_statuses: Iterable[str]) -> str:
    """
    Overall `jobs.status` from per-device statuses.

      any 'cancelled'                 -> cancelled
      no failures                     -> completed
      failures and no successes       -> failed
      failures and some successes     -> partial     (one bad PC never fails the batch)
    """
    st = list(host_statuses)
    if not st:
        return "failed"
    if any(s == "cancelled" for s in st):
        return "cancelled"
    ok = sum(1 for s in st if s in OK_STATUSES)
    bad = sum(1 for s in st if s in BAD_STATUSES)
    if bad == 0:
        return "completed"
    return "failed" if ok == 0 else "partial"


def scrub(text: Optional[str], secrets: Iterable[str]) -> str:
    """Remove known secret values from captured output before it is stored."""
    if not text:
        return ""
    out = text
    for s in secrets:
        if s and len(s) >= 3:
            out = out.replace(s, "********")
    return out


def tail_limit(text: str, limit: int) -> str:
    """Keep the END of long output (that is where the error is)."""
    if len(text) <= limit:
        return text
    return f"[... truncated {len(text) - limit} characters ...]\n" + text[-limit:]
