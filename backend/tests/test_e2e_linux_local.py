"""
End-to-end: real controller -> real ansible-playbook -> this machine as a Linux target
(ansible_connection=local). Skipped automatically if ansible-playbook is missing.
Run:  cd backend && python -m pytest tests/test_e2e_linux_local.py -q
"""
import hashlib, os, shutil, subprocess, uuid
from pathlib import Path
import pytest

from controllers import deployment_controller as dc

pytestmark = pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible not installed")


def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def inventory(tmp_path, monkeypatch):
    inv = tmp_path / "hosts.ini"
    inv.write_text("[linux_hosts]\nlocaltest ansible_connection=local ansible_become=false "
                   "ansible_python_interpreter=/usr/bin/python3\n")
    monkeypatch.setenv("SYNTRIX_INVENTORY", str(inv))


def spec(tmp_path, **kw):
    base = {"job_id": str(uuid.uuid4()), "target_os": "linux", "artifact": {}}
    base.update(kw); return base


def run(s): return dc.run_for_host(s, "localtest", timeout=300)


def test_file_deploy_checksum_verified_and_overwrite_policy(tmp_path):
    src = tmp_path / "src.txt"; src.write_text("hello lab\n")
    dest = tmp_path / "out" / "nested"
    s = spec(tmp_path, deployment_type="file", destination_path=str(dest), dest_filename="hello.txt",
             overwrite_existing=False, file_mode="0640",
             artifact={"local_path": str(src), "sha256": sha(src), "filename": "src.txt"})
    # validator forbids /tmp? (not in deny list) -> must run
    r = run(s)
    assert r.status == "success", (r.error_summary, r.stdout[-800:])
    assert (dest / "hello.txt").read_text() == "hello lab\n"
    assert oct((dest / "hello.txt").stat().st_mode & 0o777) == "0o640"
    assert "SYNTRIX_VERIFY=ok" in r.stdout

    # second run: exists + overwrite=False => skipped, file untouched
    src.write_text("CHANGED\n")
    s["artifact"]["sha256"] = sha(src)
    r = run(s)
    assert r.status == "skipped", (r.status, r.error_summary)
    assert (dest / "hello.txt").read_text() == "hello lab\n"

    # overwrite=True => replaced and verified
    s["overwrite_existing"] = True
    r = run(s)
    assert r.status == "success", r.error_summary
    assert (dest / "hello.txt").read_text() == "CHANGED\n"


def test_verification_catches_wrong_hash(tmp_path):
    src = tmp_path / "a.bin"; src.write_bytes(b"abc")
    s = spec(tmp_path, deployment_type="file", destination_path=str(tmp_path / "d"), dest_filename="a.bin",
             artifact={"local_path": str(src), "sha256": "0" * 64, "filename": "a.bin"})
    r = run(s)
    assert r.status == "failed" and "verification FAILED" in (r.error_summary or "")


def test_path_traversal_and_sensitive_targets_rejected_before_ansible(tmp_path):
    src = tmp_path / "a"; src.write_text("x")
    art = {"local_path": str(src), "sha256": sha(src), "filename": "a"}
    for dest, name in [("/etc", "passwd"), ("/opt/../etc", "x"), ("/etc/ssh", "x"), ("relative", "x"), ("/opt/a", "../b")]:
        r = run(spec(tmp_path, deployment_type="file", destination_path=dest, dest_filename=name, artifact=art))
        assert r.status == "failed" and "Rejected before execution" in r.error_summary, (dest, name, r.error_summary)


def make_folder(tmp_path):
    root = tmp_path / "stage"; (root / "sub" / "deep").mkdir(parents=True)
    (root / "a.txt").write_text("A"); (root / "sub" / "b.txt").write_text("B"); (root / "sub" / "deep" / "c.txt").write_text("C")
    man = []
    for i, f in enumerate(sorted(p for p in root.rglob("*") if p.is_file())):
        man.append({"path": f.relative_to(root).as_posix(), "size": f.stat().st_size, "sha256": sha(f), "key": f"f/{i}"})
    return root, man


def test_folder_structure_preserved_merge_and_nonmerge(tmp_path):
    root, man = make_folder(tmp_path)
    dest = tmp_path / "target"
    s = spec(tmp_path, deployment_type="folder", destination_path=str(dest), overwrite_existing=False,
             merge_existing=True, artifact={"local_dir": str(root), "manifest": man, "sha256": "0" * 64})
    r = run(s)
    assert r.status == "success", (r.error_summary, r.stdout[-1200:])
    assert (dest / "sub" / "deep" / "c.txt").read_text() == "C"

    # non-merge into a non-empty directory must FAIL and delete nothing
    (dest / "keep.txt").write_text("keep")
    s["merge_existing"] = False
    r = run(s)
    assert r.status == "failed" and "merge is disabled" in (r.error_summary or r.stdout)
    assert (dest / "keep.txt").exists()

    # merge keeps unrelated files, no overwrite leaves modified file alone
    (dest / "a.txt").write_text("LOCALLY EDITED")
    s["merge_existing"] = True
    assert run(s).status in ("failed", "success")      # verification will flag the untouched edited file
    assert (dest / "a.txt").read_text() == "LOCALLY EDITED" and (dest / "keep.txt").exists()
    s["overwrite_existing"] = True
    r = run(s)
    assert r.status == "success" and (dest / "a.txt").read_text() == "A"


def test_folder_tamper_detected_on_target(tmp_path):
    root, man = make_folder(tmp_path)
    man[0]["sha256"] = "f" * 64          # manifest claims a different hash than what is staged
    r = run(spec(tmp_path, deployment_type="folder", destination_path=str(tmp_path / "t2"),
                 merge_existing=True, artifact={"local_dir": str(root), "manifest": man, "sha256": "0" * 64}))
    assert r.status == "failed" and "verification FAILED" in r.error_summary


def test_sh_requires_explicit_authorisation_and_runs_argv_without_shell(tmp_path):
    marker = tmp_path / "marker"
    sh = tmp_path / "inst.sh"
    sh.write_text('#!/bin/sh\necho "args:$@" > "%s"\n' % marker)
    base = dict(deployment_type="application", artifact={"local_path": str(sh), "sha256": sha(sh),
                "ext": ".sh", "filename": "inst.sh", "name": "demo"})
    r = run(spec(tmp_path, allow_script_execution=False, **base))
    assert r.status == "failed" and not marker.exists() and "explicit administrator authorisation" in r.error_summary

    r = run(spec(tmp_path, allow_script_execution=True, installation_arguments="--dir '/opt/my app' -y", **base))
    assert r.status == "success", (r.error_summary, r.stdout[-800:])
    assert marker.read_text().strip() == "args:--dir /opt/my app -y"

    # injection attempt is refused before anything runs
    marker.unlink()
    r = run(spec(tmp_path, allow_script_execution=True, installation_arguments="; touch %s" % marker, **base))
    assert r.status == "failed" and not marker.exists()


def test_checksum_mismatch_on_target_aborts_before_execution_and_cleans_up(tmp_path):
    marker = tmp_path / "ran"
    sh = tmp_path / "inst.sh"; sh.write_text('#!/bin/sh\ntouch "%s"\n' % marker)
    jid = str(uuid.uuid4())
    r = run(spec(tmp_path, job_id=jid, deployment_type="application", allow_script_execution=True,
                 artifact={"local_path": str(sh), "sha256": "a" * 64, "ext": ".sh", "filename": "inst.sh", "name": "x"}))
    assert r.status == "failed" and "SHA-256 mismatch" in (r.error_summary + r.stdout)
    assert not marker.exists(), "installer must NOT run when checksum differs"
    assert not Path(f"/var/tmp/syntrix-deploy-{jid}").exists(), "remote staging must be purged on failure"


def test_remote_staging_purged_on_success(tmp_path):
    sh = tmp_path / "ok.sh"; sh.write_text("#!/bin/sh\nexit 0\n")
    jid = str(uuid.uuid4())
    r = run(spec(tmp_path, job_id=jid, deployment_type="application", allow_script_execution=True,
                 artifact={"local_path": str(sh), "sha256": sha(sh), "ext": ".sh", "filename": "ok.sh", "name": "x"}))
    assert r.status == "success"
    assert not Path(f"/var/tmp/syntrix-deploy-{jid}").exists()
    assert "SYNTRIX_EXIT_CODE=0" in r.stdout


def test_installer_failure_is_captured_not_raised(tmp_path):
    sh = tmp_path / "bad.sh"; sh.write_text("#!/bin/sh\necho oops >&2\nexit 7\n")
    r = run(spec(tmp_path, deployment_type="application", allow_script_execution=True,
                 artifact={"local_path": str(sh), "sha256": sha(sh), "ext": ".sh", "filename": "bad.sh", "name": "x"}))
    assert r.status == "failed" and r.exit_code == 7


def test_progress_is_derived_from_real_stages(tmp_path):
    src = tmp_path / "p.txt"; src.write_text("p")
    seen = []
    s = spec(tmp_path, deployment_type="file", destination_path=str(tmp_path / "pd"), dest_filename="p.txt",
             artifact={"local_path": str(src), "sha256": sha(src), "filename": "p.txt"})
    r = dc.run_for_host(s, "localtest", on_progress=lambda label, pct: seen.append((pct, label)))
    assert r.status == "success"
    pcts = [p for p, _ in seen]
    assert pcts == sorted(pcts) and pcts[0] < 25 and pcts[-1] > 60, seen
    assert any("Copy file" in l for _, l in seen)


def test_deb_install_via_apt_and_verification(tmp_path):
    if not shutil.which("dpkg-deb") or os.geteuid() != 0:
        pytest.skip("needs dpkg-deb and root")
    pkg = tmp_path / "syntrixdemo_1.0_all"; (pkg / "DEBIAN").mkdir(parents=True); (pkg / "usr/share/syntrixdemo").mkdir(parents=True)
    (pkg / "DEBIAN/control").write_text("Package: syntrixdemo\nVersion: 1.0\nArchitecture: all\nMaintainer: t <t@t>\nDescription: demo\n")
    (pkg / "usr/share/syntrixdemo/hello").write_text("hi")
    deb = tmp_path / "syntrixdemo.deb"
    subprocess.run(["dpkg-deb", "--build", str(pkg), str(deb)], check=True, capture_output=True)
    r = run(spec(tmp_path, deployment_type="application", verify_name="syntrixdemo",
                 artifact={"local_path": str(deb), "sha256": sha(deb), "ext": ".deb", "filename": "x.deb", "name": "demo"}))
    try:
        assert r.status == "success", (r.error_summary, r.stdout[-1500:])
        assert Path("/usr/share/syntrixdemo/hello").exists()
    finally:
        subprocess.run(["dpkg", "-r", "syntrixdemo"], capture_output=True)
    # verification of a package that is NOT installed must fail the host
    r = run(spec(tmp_path, deployment_type="application", verify_name="definitely-not-installed",
                 artifact={"local_path": str(deb), "sha256": sha(deb), "ext": ".deb", "filename": "x.deb", "name": "demo"}))
    subprocess.run(["dpkg", "-r", "syntrixdemo"], capture_output=True)
    assert r.status == "failed" and "verification FAILED" in r.error_summary


def test_exe_without_args_is_refused_on_windows_targets():
    r = dc.run_for_host({"job_id": str(uuid.uuid4()), "deployment_type": "application", "target_os": "windows",
        "artifact": {"local_path": "/x", "sha256": "a" * 64, "ext": ".exe", "filename": "s.exe", "name": "x"}}, "winbox")
    assert r.status == "failed" and "silent-install arguments" in r.error_summary


def test_update_all_without_approval_refused():
    r = dc.run_for_host({"job_id": str(uuid.uuid4()), "deployment_type": "patch", "target_os": "linux",
        "patch_mode": "update_all", "full_update_approved": False}, "localtest")
    assert r.status == "failed" and "not explicitly approved" in r.error_summary
