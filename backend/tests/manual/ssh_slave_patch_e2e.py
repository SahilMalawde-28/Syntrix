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


FD='x'
pk = Path("/tmp/slave/pkg/syntrixdemo_1.0_all"); shutil.rmtree(pk.parent, ignore_errors=True); (pk / "DEBIAN").mkdir(parents=True); (pk / "usr/share/syntrixdemo").mkdir(parents=True)
(pk / "DEBIAN/control").write_text("Package: syntrixdemo\nVersion: 1.0\nArchitecture: all\nMaintainer: t <t@t>\nDescription: demo\n"); (pk / "usr/share/syntrixdemo/hello").write_text("hi")
subprocess.run(["dpkg-deb", "--build", str(pk), "/tmp/slave/demo.deb"], check=True, capture_output=True)
deb = Path("/tmp/slave/demo.deb").read_bytes(); aid = add_artifact(deb, "demo.deb", "application")
j = job("application", ["slave-a1"], aid, verify_name="syntrixdemo")
def chkd(hs):
    assert subprocess.run(["dpkg", "-s", "syntrixdemo"], capture_output=True).returncode == 0; assert Path("/usr/share/syntrixdemo/hello").exists()
    assert not list(Path("/var/tmp").glob("syntrix-deploy-*")), "remote staging not purged"; return True
run("APP .deb installed via apt+sudo, verified by dpkg, remote temp purged", j, "completed", {"slave-a1": "success"}, chkd)


j = job("patch", ["slave-a1"], None, patch_mode="update_packages", packages=["cowsay"])
run("PATCH upgrade-only never NEWLY installs an absent package; host reports it clearly (cowsay)", j, "failed", {"slave-a1": "failed"},
    lambda hs: subprocess.run(["dpkg","-s","cowsay"],capture_output=True).returncode != 0 and "cowsay" in hs["slave-a1"]["error_summary"] and "never installs" in hs["slave-a1"]["error_summary"])
j = job("patch", ["slave-a1"], None, patch_mode="update_packages", packages=["no-such-package-xyz"])
run("PATCH unknown package name => clear failure (typo protection)", j, "failed", {"slave-a1": "failed"}, lambda hs: "No package matching" in hs["slave-a1"]["error_summary"])
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed"); sys.exit(0 if all(ok for _, ok in results) else 1)
