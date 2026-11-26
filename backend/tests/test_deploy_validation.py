"""Run:  cd backend && python -m pytest tests -q"""
import pytest
from utils import deploy_validation as v
from utils.deploy_validation import DeployValidationError as E


# ── destination directories ────────────────────────────────────────────────
@pytest.mark.parametrize("p,expect", [
    ("/opt/lab/apps", "/opt/lab/apps"),
    ("/opt//lab/./apps/", "/opt/lab/apps"),
    ("/srv/data", "/srv/data"),
    ("/home/student/Downloads", "/home/student/Downloads"),
    ("/usr/local/share/x", "/usr/local/share/x"),
])
def test_linux_dir_ok(p, expect):
    assert v.validate_dest_dir("linux", p) == expect


@pytest.mark.parametrize("p", [
    "relative/path", "", "   ", "/", "/..", "/opt/../etc", "/opt/lab/../../etc/ssh",
    "/etc", "/usr", "/var", "/home", "/root",
    "/proc/1", "/sys/kernel", "/dev/shm", "/boot/grub", "/bin", "/sbin", "/lib64/x",
    "/usr/bin", "/usr/sbin/x", "/usr/lib/x", "/etc/ssh", "/etc/ssh/sshd_config.d",
    "/etc/sudoers.d", "/etc/pam.d", "/root/.ssh", "/home/u/.ssh", "/home/u/.SSH/keys",
    "/opt/x\ny", "/opt/x\0y", "/opt/a\\b", "/" + "a" * 300,
])
def test_linux_dir_rejected(p):
    with pytest.raises(E):
        v.validate_dest_dir("linux", p)


@pytest.mark.parametrize("p,expect", [
    ("C:\\Labs\\Apps", "C:\\Labs\\Apps"),
    ("c:/Labs/Apps/", "C:\\Labs\\Apps"),
    ("D:\\Data", "D:\\Data"),
    ("C:\\Program Files\\Vendor", "C:\\Program Files\\Vendor"),
])
def test_windows_dir_ok(p, expect):
    assert v.validate_dest_dir("windows", p) == expect


@pytest.mark.parametrize("p", [
    "Labs\\Apps", "C:", "C:\\", "\\\\server\\share\\x", "//server/share", "\\\\?\\C:\\x",
    "C:\\Windows", "C:\\windows\\system32", "C:\\WINDOWS\\Temp", "D:\\Boot\\x",
    "C:\\System Volume Information", "C:\\$Recycle.Bin\\x", "C:\\Recovery",
    "C:\\a\\..\\Windows", "C:\\a\\..", "C:\\CON", "C:\\x\\NUL", "C:\\x\\com1.txt",
    "C:\\bad<name", "C:\\bad|name", "C:\\a:stream", "C:\\x?", "C:\\trail.", "C:\\trail .",
    "C:\\x\x01y", "C:\\" + "a" * 300,
])
def test_windows_dir_rejected(p):
    with pytest.raises(E):
        v.validate_dest_dir("windows", p)


def test_windows_outer_whitespace_is_trimmed_not_embedded():
    assert v.validate_dest_dir("windows", "  C:\\trail  ") == "C:\\trail"


def test_unknown_os():
    with pytest.raises(E):
        v.validate_dest_dir("macos", "/x")


def test_allowed_roots_env(monkeypatch):
    monkeypatch.setenv("DEPLOY_ALLOWED_DEST_ROOTS", "/opt/lab, D:\\Lab")
    assert v.validate_dest_dir("linux", "/opt/lab/x") == "/opt/lab/x"
    assert v.validate_dest_dir("linux", "/opt/lab") == "/opt/lab"
    with pytest.raises(E):
        v.validate_dest_dir("linux", "/opt/labrador")        # prefix-but-not-child
    with pytest.raises(E):
        v.validate_dest_dir("linux", "/srv/x")
    assert v.validate_dest_dir("windows", "d:\\lab\\sub") == "D:\\lab\\sub"
    with pytest.raises(E):
        v.validate_dest_dir("windows", "C:\\Other")


# ── final file targets ─────────────────────────────────────────────────
def test_file_target_joins():
    assert v.validate_file_target("linux", "/opt/a", "x.conf") == "/opt/a/x.conf"
    assert v.validate_file_target("windows", "C:\\a", "x.conf") == "C:\\a\\x.conf"


@pytest.mark.parametrize("os_,d,f", [
    ("linux", "/opt/a", "../x"), ("linux", "/opt/a", "a/b"), ("linux", "/opt/a", ".."),
    ("linux", "/opt/a", "x\ny"), ("linux", "/opt/a", ""), ("linux", "/opt/a", "authorized_keys"),
    ("windows", "C:\\a", "..\\x"), ("windows", "C:\\a", "NUL"), ("windows", "C:\\a", "x*"),
    ("windows", "C:\\a", "x."),
])
def test_file_target_rejected(os_, d, f):
    with pytest.raises(E):
        v.validate_file_target(os_, d, f)


# ── folder manifests ─────────────────────────────────────────────────
H = "a" * 64


def ent(path, size=1, key="f/0"):
    return {"path": path, "size": size, "sha256": H, "key": key}


def test_manifest_ok():
    total = v.validate_manifest("linux", [ent("a/b.txt", 5, "f/0"), ent("c.txt", 7, "f/1")],
                                max_files=10, max_total_bytes=100)
    assert total == 12


@pytest.mark.parametrize("path", [
    "/etc/passwd", "../x", "a/../../x", "a//b", "a/./b", "./a", "a/", "", "C:\\x", "C:x",
    "a\\b", "x\ny", "a/.ssh/authorized_keys", "a/authorized_keys",
])
def test_manifest_bad_paths_linux(path):
    with pytest.raises(E):
        v.validate_manifest("linux", [ent(path)], max_files=10, max_total_bytes=100)


def test_manifest_windows_rules():
    with pytest.raises(E):
        v.validate_manifest("windows", [ent("dir/CON")], max_files=10, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("windows", [ent("a?.txt")], max_files=10, max_total_bytes=100)


def test_manifest_case_collision_only_on_windows():
    m = [ent("A.txt", key="f/0"), ent("a.txt", key="f/1")]
    v.validate_manifest("linux", m, max_files=10, max_total_bytes=100)     # distinct on linux
    with pytest.raises(E):
        v.validate_manifest("windows", m, max_files=10, max_total_bytes=100)


def test_manifest_limits_and_shape():
    with pytest.raises(E):
        v.validate_manifest("linux", [], max_files=10, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("linux", [ent("a", key="f/0"), ent("b", key="f/1")], max_files=1, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("linux", [ent("a", 99), ent("b", 99, "f/1")], max_files=10, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("linux", [ent("a", key="../../x")], max_files=10, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("linux", [{"path": "a", "size": -1, "sha256": H, "key": "f/0"}], max_files=10, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("linux", [{"path": "a", "size": 1, "sha256": "xyz", "key": "f/0"}], max_files=10, max_total_bytes=100)
    with pytest.raises(E):
        v.validate_manifest("linux", [ent("a", key="f/0"), ent("a", key="f/1")], max_files=10, max_total_bytes=100)


# ── artifacts ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("t,os_,name,ext", [
    ("application", "windows", "Setup.EXE", ".exe"), ("application", "windows", "x.msi", ".msi"),
    ("application", "windows", "x.msu", ".msu"), ("application", "windows", "x.msp", ".msp"),
    ("application", "linux", "x.deb", ".deb"), ("application", "linux", "x.rpm", ".rpm"),
    ("application", "linux", "x.sh", ".sh"), ("application", "linux", "Tool.AppImage", ".appimage"),
    ("patch", "windows", "kb.msu", ".msu"), ("patch", "linux", "p.deb", ".deb"),
    ("file", "linux", "anything.xyz", ".xyz"), ("folder", "windows", "noext", ""),
])
def test_ext_ok(t, os_, name, ext):
    assert v.validate_artifact_extension(t, os_, name) == ext


@pytest.mark.parametrize("t,os_,name", [
    ("application", "windows", "x.deb"), ("application", "linux", "x.exe"),
    ("application", "windows", "x.ps1"), ("application", "windows", "x"),
    ("patch", "windows", "x.exe"), ("patch", "linux", "x.sh"), ("application", "linux", "x.deb.exe"),
])
def test_ext_rejected(t, os_, name):
    with pytest.raises(E):
        v.validate_artifact_extension(t, os_, name)


def test_magic_bytes():
    assert v.check_magic_bytes(".exe", b"MZ\x90\x00")
    assert not v.check_magic_bytes(".exe", b"<html>")
    assert v.check_magic_bytes(".msi", bytes.fromhex("D0CF11E0A1B11AE1") + b"x")
    assert v.check_magic_bytes(".msu", b"MSCF\0\0")
    assert v.check_magic_bytes(".deb", b"!<arch>\ndebian-binary")
    assert v.check_magic_bytes(".rpm", bytes.fromhex("EDABEEDB") + b"\0")
    assert v.check_magic_bytes(".sh", b"#!/bin/sh\n")
    assert not v.check_magic_bytes(".sh", b"echo hi")
    assert v.check_magic_bytes(".appimage", b"\x7fELF\x02")
    assert not v.check_magic_bytes(".deb", b"MZ")           # renamed exe
    assert v.check_magic_bytes(".txt", b"anything")          # no signature known


def test_mime():
    assert v.check_artifact_mime("application/octet-stream")
    assert v.check_artifact_mime("Application/Octet-Stream; charset=binary")
    assert v.check_artifact_mime(None)
    assert not v.check_artifact_mime("text/html")
    assert not v.check_artifact_mime("application/json")


# ── arguments / identifiers ──────────────────────────────────────────────
@pytest.mark.parametrize("a", [
    "/qn /norestart", "/S", "--quiet --no-progress", 'INSTALLDIR="C:\\Program Files\\X" /qn',
    "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-", "ADDLOCAL=ALL TRANSFORMS=a.mst", "",
])
def test_args_ok(a):
    assert v.validate_install_args(a) == a.strip()


@pytest.mark.parametrize("a", [
    "/S & calc", "/S | whoami", "/S; rm -rf /", "$(id)", "`id`", "/S > out", "/S < in",
    "/S\nrm", "a^b", "x" * 501,
])
def test_args_rejected(a):
    with pytest.raises(E):
        v.validate_install_args(a)


def test_split_args():
    assert v.split_args_posix('--dir "/opt/my app" -y') == ["--dir", "/opt/my app", "-y"]
    with pytest.raises(E):
        v.split_args_posix('--dir "unterminated')


def test_hostnames_and_packages():
    assert v.validate_hostname("lab1-pc_01.college.local")
    for bad in ["a b", "a;b", "a|b", "-x", "", "a*", "a:b", "x" * 64, "a&b", "a,b"]:
        with pytest.raises(E):
            v.validate_hostname(bad)
    assert v.validate_package_names(["openssl", "libssl3=3.0.2-0ubuntu1", "KB5034441", "pkg:amd64"])
    for bad in ["a b", "a;b", "$(x)", "-rf", "a|b", "", "../x"]:
        with pytest.raises(E):
            v.validate_package_names([bad])


def test_sha256():
    assert v.validate_sha256("0" * 64)
    for bad in ["A" * 64, "0" * 63, "g" * 64, None]:
        with pytest.raises(E):
            v.validate_sha256(bad)


# ── status derivation ──────────────────────────────────────────────────────
@pytest.mark.parametrize("st,expect", [
    (["success", "success"], "completed"),
    (["success", "skipped"], "completed"),
    (["success", "failed"], "partial"),              # one bad PC never fails the batch
    (["success", "unreachable", "success"], "partial"),
    (["failed", "failed"], "failed"),
    (["unreachable"], "failed"),
    (["success", "cancelled", "failed"], "cancelled"),
    (["cancelled", "cancelled"], "cancelled"),
    ([], "failed"),
])
def test_derive_status(st, expect):
    assert v.derive_job_status(st) == expect


def test_scrub_and_tail():
    assert v.scrub("pw=PASS@123 ok", ["PASS@123"]) == "pw=******** ok"
    assert v.scrub("short ab", ["ab"]) == "short ab"            # too short to be a safe secret
    assert v.scrub(None, ["x" * 5]) == ""
    t = v.tail_limit("x" * 100 + "END", 10)
    assert t.endswith("xxxxxxxEND") and "truncated" in t


def test_patch_updates_get_a_long_timeout_but_installs_do_not():
    from controllers import deployment_controller as dc
    assert dc.timeout_for({"deployment_type": "patch", "patch_mode": "update_all"}) >= 14400
    assert dc.timeout_for({"deployment_type": "patch", "patch_mode": "update_packages"}) >= 14400
    assert dc.timeout_for({"deployment_type": "patch", "patch_mode": "package_file"}) == dc.HOST_TIMEOUT_SECONDS
    assert dc.timeout_for({"deployment_type": "application"}) == dc.HOST_TIMEOUT_SECONDS
    assert dc.timeout_for({"deployment_type": "file"}) == dc.HOST_TIMEOUT_SECONDS
