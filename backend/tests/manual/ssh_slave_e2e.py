import asyncio, hashlib, os, subprocess, sys, uuid, http.server, threading, json, shutil, time
from pathlib import Path
sys.path.insert(0, "/home/claude/Syntrix/backend")
os.environ["SYNTRIX_INVENTORY"] = "/tmp/slave/inv.ini"
os.environ["ANSIBLE_BECOME_PASSWORD"] = "SlavePass#1"      # same env var production uses -> must be scrubbed
import deployment_runner as R
from controllers import deployment_controller as dc
from tests.test_deployment_runner import FakeSB, Storage

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Storage.H); threading.Thread(target=srv.serve_forever, daemon=True).start()
sb = FakeSB()
R.configure(sb, f"http://127.0.0.1:{srv.server_port}", "svc-key-xyz", lambda ip, os_="linux": True, lambda: None)  # rebuild_hosts_ini is a no-op: static test inventory
R.STAGING_ROOT = Path("/tmp/slave/staging")
sb.t["profiles"] += [{"id": "u-a", "role": "lab_incharge", "assigned_lab": "lab_a"}]
for h in ["slave-a1", "slave-a2", "slave-dead"]:
    sb.t["devices"].append({"hostname": h, "ip_address": "127.0.0.1", "os_type": "linux", "lab_id": "lab_a", "is_online": True})
sha = lambda b: hashlib.sha256(b).hexdigest()
results = []

def job(dtype, hosts, art=None, **dep):
    jid, did = str(uuid.uuid4()), str(uuid.uuid4())
    j = {"id": jid, "domain": "deploy", "status": "pending", "target_lab": "lab_a", "created_by": "u-a"}; sb.t["jobs"].append(j)
    base = {"id": did, "job_id": jid, "artifact_id": art, "deployment_type": dtype, "target_os": "linux", "target_devices": hosts,
            "created_by": "u-a", "approved_by": "u-a", "approved_at": "now", "cancel_requested": False, "patch_mode": None, "packages": [],
            "overwrite_existing": False, "merge_existing": True, "reboot_after": False, "allow_script_execution": False, "full_update_approved": False}
    base.update(dep); sb.t["deployment_jobs"].append(base); return j

def add_artifact(data, name, t, **kw):
    aid = str(uuid.uuid4()); Storage.objs[f"{aid}/payload"] = data
    sb.t["deployment_artifacts"].append({"id": aid, "name": name, "artifact_type": t, "original_filename": name, "file_size": len(data), "sha256": sha(data),
        "operating_system": "linux", "status": "uploaded", "file_count": 1, "manifest": None, **kw}); return aid

def run(label, j, expect_job, expect_hosts, extra=None):
    asyncio.run(R.run_deploy_job(j))
    st = next(x for x in sb.t["jobs"] if x["id"] == j["id"])["status"]
    hs = {r["hostname"]: r for r in sb.t["job_host_status"] if r["job_id"] == j["id"]}
    ok = st == expect_job and all(hs[h]["status"] == s for h, s in expect_hosts.items())
    if extra:
        try: ok = ok and extra(hs)
        except AssertionError as e: ok = False; print("   extra check failed:", e)
    results.append((label, ok))
    print(("PASS " if ok else "FAIL "), label, "| job:", st, "|", {h: (r["status"], r["exit_code"], r["progress"]) for h, r in hs.items()})
    if not ok:
        for h, r in hs.items(): print("   ", h, r["status"], r.get("error_summary"))
    return hs

# ------------------------------------------------------------------ 1. FILE to 2 good slaves + 1 dead
DEST = "/opt/lab/slave_test"; shutil.rmtree("/opt/lab", ignore_errors=True)
data = b"lab handout v1\n"; aid = add_artifact(data, "handout.txt", "file")
j = job("file", ["slave-a1", "slave-a2", "slave-dead"], aid, destination_path=DEST, dest_filename="handout.txt", file_mode="0640")
def chk(hs):
    p = Path(DEST) / "handout.txt"; assert p.read_bytes() == data; assert oct(p.stat().st_mode & 0o777) == "0o640"; assert p.stat().st_uid == 0   # written via sudo
    assert hs["slave-dead"]["error_summary"] and "unreachable" in hs["slave-dead"]["error_summary"].lower()
    assert "SlavePass#1" not in json.dumps(hs); assert "svc-key-xyz" not in json.dumps(hs); return True
run("FILE over SSH+sudo: 2 ok, 1 dead host => partial (dead host isolated)", j, "partial",
    {"slave-a1": "success", "slave-a2": "success", "slave-dead": "unreachable"}, chk)

# ------------------------------------------------------------------ 2. same file again: skipped (no overwrite) then overwrite
data2 = b"lab handout v2\n"; aid2 = add_artifact(data2, "handout.txt", "file")
j = job("file", ["slave-a1"], aid2, destination_path=DEST, dest_filename="handout.txt")
run("FILE exists + overwrite=off => skipped, content untouched", j, "completed", {"slave-a1": "skipped"}, lambda hs: (Path(DEST) / "handout.txt").read_bytes() == data)
j = job("file", ["slave-a1"], aid2, destination_path=DEST, dest_filename="handout.txt", overwrite_existing=True)
run("FILE overwrite=on => replaced + checksum verified", j, "completed", {"slave-a1": "success"}, lambda hs: (Path(DEST) / "handout.txt").read_bytes() == data2)

# ------------------------------------------------------------------ 3. FOLDER (nested), via storage -> staging -> slave
files = [("index.html", b"<h1>x</h1>"), ("assets/css/a.css", b"body{}"), ("assets/img/deep/logo.bin", bytes(range(256)) * 4), ("unicode/ünï.txt", "héllo".encode())]
man = []; aid = str(uuid.uuid4())
for i, (p, d) in enumerate(files):
    man.append({"path": p, "size": len(d), "sha256": sha(d), "key": f"f/{i}"}); Storage.objs[f"{aid}/f/{i}"] = d
canon = "".join(f"{m['sha256']}  {m['size']}  {m['path']}\n" for m in man)
sb.t["deployment_artifacts"].append({"id": aid, "name": "site", "artifact_type": "folder", "original_filename": "site", "file_size": sum(len(d) for _, d in files),
    "sha256": sha(canon.encode()), "operating_system": "linux", "status": "uploaded", "file_count": len(files), "manifest": man})
FD = "/opt/lab/site"
j = job("folder", ["slave-a1", "slave-a2"], aid, destination_path=FD)
def chkf(hs):
    for p, d in files: assert (Path(FD) / p).read_bytes() == d, p
    return True
run("FOLDER nested structure preserved on both slaves (incl. unicode name, binary file)", j, "completed", {"slave-a1": "success", "slave-a2": "success"}, chkf)
(Path(FD) / "keep.txt").write_text("mine")
j = job("folder", ["slave-a1"], aid, destination_path=FD, merge_existing=False)
run("FOLDER merge=off into non-empty dir => fails, nothing deleted", j, "failed", {"slave-a1": "failed"}, lambda hs: (Path(FD) / "keep.txt").exists() and "merge is disabled" in hs["slave-a1"]["error_summary"])

# ------------------------------------------------------------------ 4. APPLICATION .deb via apt as non-root (sudo), with verification
pk = Path("/tmp/slave/pkg/syntrixdemo_1.0_all"); shutil.rmtree(pk.parent, ignore_errors=True); (pk / "DEBIAN").mkdir(parents=True); (pk / "usr/share/syntrixdemo").mkdir(parents=True)
(pk / "DEBIAN/control").write_text("Package: syntrixdemo\nVersion: 1.0\nArchitecture: all\nMaintainer: t <t@t>\nDescription: demo\n"); (pk / "usr/share/syntrixdemo/hello").write_text("hi")
subprocess.run(["dpkg-deb", "--build", str(pk), "/tmp/slave/demo.deb"], check=True, capture_output=True)
deb = Path("/tmp/slave/demo.deb").read_bytes(); aid = add_artifact(deb, "demo.deb", "application")
j = job("application", ["slave-a1"], aid, verify_name="syntrixdemo")
def chkd(hs):
    assert subprocess.run(["dpkg", "-s", "syntrixdemo"], capture_output=True).returncode == 0; assert Path("/usr/share/syntrixdemo/hello").exists()
    assert not list(Path("/var/tmp").glob("syntrix-deploy-*")), "remote staging not purged"; return True
run("APP .deb installed via apt+sudo, verified by dpkg, remote temp purged", j, "completed", {"slave-a1": "success"}, chkd)

# ------------------------------------------------------------------ 5. APP .sh: authorised ok / unauthorised refused / failing script exit code
sh_ok = b'#!/bin/sh\necho "ran as $(id -un) args:$@" > /tmp/slave/sh_marker\n'; aid = add_artifact(sh_ok, "i.sh", "application")
j = job("application", ["slave-a1"], aid, allow_script_execution=True, installation_arguments="--mode 'lab one'")
run("APP .sh authorised: runs as root via sudo with argv args", j, "completed", {"slave-a1": "success"},
    lambda hs: Path("/tmp/slave/sh_marker").read_text().strip() == "ran as root args:--mode lab one")
Path("/tmp/slave/sh_marker").unlink()
j = job("application", ["slave-a1"], aid, allow_script_execution=False)
run("APP .sh NOT authorised => refused, script never runs", j, "failed", {"slave-a1": "failed"}, lambda hs: not Path("/tmp/slave/sh_marker").exists())
sh_bad = b"#!/bin/sh\necho kaboom >&2\nexit 3\n"; aid = add_artifact(sh_bad, "bad.sh", "application")
j = job("application", ["slave-a1", "slave-a2"], aid, allow_script_execution=True)
run("APP failing installer => real exit code 3 captured, stderr stored", j, "failed", {"slave-a1": "failed", "slave-a2": "failed"},
    lambda hs: hs["slave-a1"]["exit_code"] == 3 and "kaboom" in (hs["slave-a1"]["stdout"] + (hs["slave-a1"]["stderr"] or "") + (hs["slave-a1"]["error_summary"] or "")))

# ------------------------------------------------------------------ 6. tamper in storage => rejected before touching any slave
aid = add_artifact(b"#!/bin/sh\ntouch /tmp/slave/tamper_ran\n", "t.sh", "application"); Storage.objs[f"{aid}/payload"] = b"#!/bin/sh\ntouch /tmp/slave/tamper_ran\n#evil\n"
j = job("application", ["slave-a1"], aid, allow_script_execution=True)
run("TAMPERED artifact in storage => rejected, nothing executed", j, "failed", {"slave-a1": "failed"}, lambda hs: not Path("/tmp/slave/tamper_ran").exists())

# 7. PATCH scenarios live in ssh_slave_patch_e2e.py (they need a healthy apt cache on the target)
# ------------------------------------------------------------------ 8. credentials never stored
blob = json.dumps(sb.t["job_host_status"])
results.append(("No sudo password / service key in ANY stored log", "SlavePass#1" not in blob and "svc-key-xyz" not in blob)); print("PASS " if results[-1][1] else "FAIL ", results[-1][0])
subprocess.run(["dpkg", "-r", "syntrixdemo"], capture_output=True)
print(f"\n{sum(ok for _, ok in results)}/{len(results)} scenarios passed"); sys.exit(0 if all(ok for _, ok in results) else 1)
