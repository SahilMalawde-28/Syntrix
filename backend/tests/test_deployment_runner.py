"""Orchestration tests for deployment_runner with a fake Supabase + fake storage server."""
import asyncio, hashlib, http.server, json, os, threading, uuid
from pathlib import Path
import pytest

import deployment_runner as R
from controllers import deployment_controller as dc


# ───────────────────────── fakes ─────────────────────────
class Res:
    def __init__(self, data): self.data = data


class Q:
    def __init__(self, db, name): self.db, self.name, self.f, self.op, self.vals, self.n = db, name, [], "select", None, None
    def select(self, *a, **k): return self
    def update(self, v): self.op, self.vals = "update", v; return self
    def upsert(self, row, on_conflict=None): self.op, self.vals, self.oc = "upsert", row, on_conflict; return self
    def eq(self, c, v): self.f.append(lambda r: r.get(c) == v); return self
    def in_(self, c, vs): self.f.append(lambda r: r.get(c) in vs); return self
    def lt(self, c, v): self.f.append(lambda r: r.get(c) is not None and r.get(c) < v); return self
    def limit(self, n): self.n = n; return self
    def order(self, *a, **k): return self
    def execute(self):
        rows = self.db.t[self.name]
        if self.op == "upsert":
            keys = self.oc.split(",")
            ex = next((r for r in rows if all(r.get(k) == self.vals.get(k) for k in keys)), None)
            if ex: ex.update(self.vals)
            else: rows.append(dict(self.vals))
            return Res([self.vals])
        hit = [r for r in rows if all(f(r) for f in self.f)]
        if self.op == "update":
            for r in hit: r.update(self.vals)
            return Res([dict(r) for r in hit])
        return Res([dict(r) for r in (hit[: self.n] if self.n else hit)])


class FakeSB:
    def __init__(self): self.t = {k: [] for k in ["jobs", "deployment_jobs", "deployment_artifacts", "devices", "profiles", "job_host_status"]}
    def table(self, n): return Q(self, n)


class Storage:
    objs = {}
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            key = self.path.split("/deployment-artifacts/", 1)[1]
            from urllib.parse import unquote
            data = Storage.objs.get(unquote(key))
            if data is None: self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        def log_message(self, *a): pass


@pytest.fixture()
def env(tmp_path, monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Storage.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sb = FakeSB(); Storage.objs = {}
    online = {}
    R.configure(sb, f"http://127.0.0.1:{srv.server_port}", "service-key-123",
                lambda ip, os_="linux": online.get(ip, True), lambda: None)
    monkeypatch.setattr(R, "STAGING_ROOT", tmp_path / "staging")
    monkeypatch.setattr(R, "MAX_PARALLEL_HOSTS", 3)
    calls = []
    behaviour = {}
    def fake_run(spec, host, on_progress=None, on_line=None, timeout=0):
        calls.append(host)
        if on_line: on_line(f"output of {host} with service-key-123 inside")
        return behaviour.get(host, dc.HostResult("success", 0, f"ok {host}", ""))
    monkeypatch.setattr(dc, "run_for_host", fake_run)
    sb.t["profiles"] += [
        {"id": "u-a", "role": "lab_incharge", "assigned_lab": "lab_a"},
        {"id": "u-h", "role": "hod", "assigned_lab": None}]
    for h, lab, ip in [("a1", "lab_a", "10.0.0.1"), ("a2", "lab_a", "10.0.0.2"), ("a3", "lab_a", "10.0.0.3"), ("b1", "lab_b", "10.0.1.1")]:
        sb.t["devices"].append({"hostname": h, "ip_address": ip, "os_type": "linux", "lab_id": lab, "is_online": True})
    yield sb, online, calls, behaviour
    srv.shutdown()


def make_job(sb, *, creator="u-a", lab="lab_a", hosts=("a1",), dtype="patch", **dep):
    jid, did = str(uuid.uuid4()), str(uuid.uuid4())
    job = {"id": jid, "domain": "deploy", "status": "pending", "target_lab": lab, "created_by": creator}
    sb.t["jobs"].append(job)
    base = {"id": did, "job_id": jid, "artifact_id": None, "deployment_type": dtype, "target_os": "linux",
            "target_devices": list(hosts), "created_by": creator, "approved_by": creator, "approved_at": "now",
            "cancel_requested": False, "patch_mode": "update_packages", "packages": ["openssl"],
            "overwrite_existing": False, "merge_existing": True, "reboot_after": False,
            "allow_script_execution": False, "full_update_approved": False}
    base.update(dep); sb.t["deployment_jobs"].append(base)
    return job, base


def status_of(sb, jid): return next(j for j in sb.t["jobs"] if j["id"] == jid)["status"]
def hosts_of(sb, jid): return {r["hostname"]: r for r in sb.t["job_host_status"] if r["job_id"] == jid}


# ───────────────────────── tests ─────────────────────────
def test_one_bad_pc_never_fails_the_batch_and_lab_is_reenforced(env):
    sb, online, calls, beh = env
    online["10.0.0.3"] = False                                        # a3 offline
    beh["a2"] = dc.HostResult("failed", 1, "boom", "err", "installer exploded")
    job, dep = make_job(sb, hosts=["a1", "a2", "a3", "b1"])          # b1 smuggled in (simulates drift / DB bypass)
    asyncio.run(R.run_deploy_job(job))
    h = hosts_of(sb, job["id"])
    assert h["a1"]["status"] == "success" and h["a1"]["progress"] == 100
    assert h["a2"]["status"] == "failed" and h["a2"]["error_summary"] == "installer exploded"
    assert h["a3"]["status"] == "unreachable"                         # NOT queued_offline -> legacy sweep can't auto-run it
    assert h["b1"]["status"] == "failed" and "outside" in h["b1"]["error_summary"]
    assert sorted(calls) == ["a1", "a2"], "no Ansible run for offline / out-of-lab devices"
    assert status_of(sb, job["id"]) == "partial"
    assert dep["completed_at"] if "completed_at" in dep else True


def test_all_ok_completed_and_secrets_scrubbed_from_logs(env):
    sb, *_ = env
    job, _ = make_job(sb, hosts=["a1", "a2"])
    asyncio.run(R.run_deploy_job(job))
    assert status_of(sb, job["id"]) == "completed"
    for r in hosts_of(sb, job["id"]).values():
        assert "service-key-123" not in (r.get("stdout") or "")


def test_hod_may_cross_labs_but_inchargers_may_not(env):
    sb, *_ = env
    j1, _ = make_job(sb, creator="u-h", lab="all", hosts=["a1", "b1"])
    asyncio.run(R.run_deploy_job(j1)); assert status_of(sb, j1["id"]) == "completed"
    # in-charge whose job claims another lab than their own -> whole job rejected, nothing run
    j2, _ = make_job(sb, creator="u-a", lab="lab_b", hosts=["b1"])
    asyncio.run(R.run_deploy_job(j2))
    assert status_of(sb, j2["id"]) == "failed" and hosts_of(sb, j2["id"])["b1"]["status"] == "failed"


def test_missing_approval_is_refused(env):
    sb, _, calls, _ = env
    job, dep = make_job(sb, hosts=["a1"]); dep["approved_by"] = "someone-else"
    asyncio.run(R.run_deploy_job(job))
    assert status_of(sb, job["id"]) == "failed" and calls == []


def test_atomic_claim_prevents_double_execution(env):
    sb, _, calls, _ = env
    job, _ = make_job(sb, hosts=["a1"])
    async def twice(): await asyncio.gather(R.run_deploy_job(dict(job)), R.run_deploy_job(dict(job)))
    asyncio.run(twice())
    assert calls.count("a1") == 1


def test_cancel_stops_queued_devices_but_lets_running_finish(env, monkeypatch):
    sb, _, calls, _ = env
    monkeypatch.setattr(R, "MAX_PARALLEL_HOSTS", 1)
    job, dep = make_job(sb, hosts=["a1", "a2", "a3"])
    orig = dc.run_for_host
    def slow(spec, host, **k):
        res = orig(spec, host, **k)
        if host == "a1": dep["cancel_requested"] = True; import time; time.sleep(2.5)   # watcher polls every 2s
        return res
    monkeypatch.setattr(dc, "run_for_host", slow)
    asyncio.run(R.run_deploy_job(job))
    h = hosts_of(sb, job["id"])
    assert h["a1"]["status"] == "success"                              # in-flight device was allowed to finish
    assert h["a2"]["status"] == h["a3"]["status"] == "cancelled" and calls == ["a1"]
    assert status_of(sb, job["id"]) == "cancelled"


# ───────────── artifacts ─────────────
def sha(b): return hashlib.sha256(b).hexdigest()


def art_row(aid, data, name="x.deb", t="application", **kw):
    row = {"id": aid, "name": "demo", "artifact_type": t, "original_filename": name, "file_size": len(data),
           "sha256": sha(data), "operating_system": "linux", "status": "uploaded", "file_count": 1, "manifest": None}
    row.update(kw); return row


DEB = b"!<arch>\n" + b"x" * 100


def test_valid_artifact_is_downloaded_verified_and_marked(env):
    sb, _, calls, _ = env
    aid = str(uuid.uuid4()); Storage.objs[f"{aid}/payload"] = DEB
    sb.t["deployment_artifacts"].append(art_row(aid, DEB))
    job, _ = make_job(sb, dtype="application", artifact_id=aid, patch_mode=None, hosts=["a1"])
    seen = {}
    orig = dc.run_for_host
    def spy(spec, host, **k): seen.update(spec["artifact"]); return orig(spec, host, **k)
    import controllers.deployment_controller as c; c.run_for_host = spy
    try: asyncio.run(R.run_deploy_job(job))
    finally: c.run_for_host = orig
    assert status_of(sb, job["id"]) == "completed" and seen["ext"] == ".deb"
    assert sb.t["deployment_artifacts"][0]["status"] == "verified"


@pytest.mark.parametrize("mutate,why", [
    (lambda d: d[:-1] + b"Z", "SHA-256 mismatch"),                    # tampered in storage
    (lambda d: d + b"extra", "larger"),                               # size drift
])
def test_tampered_artifact_is_rejected_and_nothing_runs(env, mutate, why):
    sb, _, calls, _ = env
    aid = str(uuid.uuid4()); Storage.objs[f"{aid}/payload"] = mutate(DEB)
    sb.t["deployment_artifacts"].append(art_row(aid, DEB))
    job, _ = make_job(sb, dtype="application", artifact_id=aid, patch_mode=None, hosts=["a1", "a2"])
    asyncio.run(R.run_deploy_job(job))
    assert calls == [] and status_of(sb, job["id"]) == "failed"
    assert sb.t["deployment_artifacts"][0]["status"] == "rejected"
    assert why in hosts_of(sb, job["id"])["a1"]["error_summary"]


def test_wrong_signature_and_extension_rejected(env):
    sb, _, calls, _ = env
    aid = str(uuid.uuid4()); evil = b"MZ" + b"\0" * 50          # an .exe renamed to .deb
    Storage.objs[f"{aid}/payload"] = evil
    sb.t["deployment_artifacts"].append(art_row(aid, evil))
    job, _ = make_job(sb, dtype="application", artifact_id=aid, patch_mode=None, hosts=["a1"])
    asyncio.run(R.run_deploy_job(job))
    assert calls == [] and "signature" in hosts_of(sb, job["id"])["a1"]["error_summary"]

    aid2 = str(uuid.uuid4()); Storage.objs[f"{aid2}/payload"] = b"MZ12"
    sb.t["deployment_artifacts"].append(art_row(aid2, b"MZ12", name="x.exe"))   # .exe not allowed for linux
    job2, _ = make_job(sb, dtype="application", artifact_id=aid2, patch_mode=None, hosts=["a1"])
    asyncio.run(R.run_deploy_job(job2))
    assert calls == [] and "supported application package" in hosts_of(sb, job2["id"])["a1"]["error_summary"]


def folder_art(files):
    man, objs = [], {}
    for i, (p, data) in enumerate(files):
        man.append({"path": p, "size": len(data), "sha256": sha(data), "key": f"f/{i}"}); objs[f"f/{i}"] = data
    canon = "".join(f"{m['sha256']}  {m['size']}  {m['path']}\n" for m in man)
    return man, objs, sha(canon.encode())


def test_folder_artifact_verified_and_staged_with_structure(env):
    sb, _, calls, _ = env
    aid = str(uuid.uuid4())
    man, objs, msha = folder_art([("a.txt", b"A"), ("sub/b.txt", b"BB")])
    for k, v in objs.items(): Storage.objs[f"{aid}/{k}"] = v
    sb.t["deployment_artifacts"].append(art_row(aid, b"", name="dir", t="folder", file_size=3, file_count=2, sha256=msha, manifest=man))
    staged = {}
    orig = dc.run_for_host
    def spy(spec, host, **k):
        d = Path(spec["artifact"]["local_dir"]); staged.update({p.relative_to(d).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()})
        return orig(spec, host, **k)
    import controllers.deployment_controller as c; c.run_for_host = spy
    job, _ = make_job(sb, dtype="folder", artifact_id=aid, patch_mode=None, destination_path="/opt/x", hosts=["a1"])
    try: asyncio.run(R.run_deploy_job(job))
    finally: c.run_for_host = orig
    assert staged == {"a.txt": b"A", "sub/b.txt": b"BB"} and status_of(sb, job["id"]) == "completed"
    assert not (R.STAGING_ROOT / job["id"]).exists(), "staging purged after the job"


def test_folder_manifest_traversal_rejected(env):
    sb, _, calls, _ = env
    aid = str(uuid.uuid4())
    man, objs, msha = folder_art([("../../etc/cron.d/evil", b"x")])
    Storage.objs[f"{aid}/f/0"] = b"x"
    sb.t["deployment_artifacts"].append(art_row(aid, b"", name="dir", t="folder", file_size=1, file_count=1, sha256=msha, manifest=man))
    job, _ = make_job(sb, dtype="folder", artifact_id=aid, patch_mode=None, destination_path="/opt/x", hosts=["a1"])
    asyncio.run(R.run_deploy_job(job))
    assert calls == [] and status_of(sb, job["id"]) == "failed"
    assert not Path("/etc/cron.d/evil").exists()


def test_interrupted_jobs_are_closed_honestly_on_restart(env):
    sb, *_ = env
    job, dep = make_job(sb, hosts=["a1", "a2"]); job["status"] = "running"
    sb.t["job_host_status"] += [{"job_id": job["id"], "hostname": "a1", "status": "success"},
                                {"job_id": job["id"], "hostname": "a2", "status": "running"}]
    R.recover_interrupted()
    assert hosts_of(sb, job["id"])["a2"]["status"] == "failed" and status_of(sb, job["id"]) == "partial"
