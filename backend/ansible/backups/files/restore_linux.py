#!/usr/bin/env python3
"""Syntrix versioned backup - Linux restore (runs ON the target, stdlib only).

Usage: restore_linux.py <params.json>

params: restore_id, archive, home, target_user, restore_files, restore_system_settings,
        skip_paths [..]   (machine-specific files to leave alone, e.g. /etc/fstab)

1. extracts the archive safely, 2. writes a PRE-RESTORE CHECKPOINT of every file that
is about to be overwritten (/var/backups/syntrix/pre_restore_<id>.tar.gz), 3. applies
files (mode/ownership preserved; home paths remapped to the target user's home),
4. validates sshd_config with `sshd -t` before replacing it, 5. reloads services.
Prints SYNTRIX_RESTORE={json}.
"""
import grp, json, os, pwd, shutil, subprocess, sys, tarfile


def safe_extract(tf, dest):
    base = os.path.realpath(dest)
    for m in tf.getmembers():
        tgt = os.path.realpath(os.path.join(dest, m.name))
        if not (tgt == base or tgt.startswith(base + os.sep)) or m.issym() or m.islnk() or m.isdev():
            raise SystemExit(f"unsafe archive member rejected: {m.name}")
    tf.extractall(dest)


def run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)


def main():
    with open(sys.argv[1], encoding="utf-8") as fh:
        p = json.load(fh)
    rid, home, user = p["restore_id"], p["home"].rstrip("/"), p["target_user"]
    skip = set(p.get("skip_paths") or [])
    stage = f"/tmp/syntrix_restore_{rid}"
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage)
    with tarfile.open(p["archive"], "r:gz") as tf:
        safe_extract(tf, stage)
    doc = json.load(open(os.path.join(stage, "manifest.json"), encoding="utf-8"))
    if doc["meta"].get("os_family") != "linux":
        raise SystemExit("archive is not a Linux snapshot")

    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        pw = None

    plan, skipped = [], 0
    for arc, e in sorted(doc["files"].items()):
        dest = e.get("dest")
        if not dest:                      # informational exports (package list ...)
            continue
        sysf = e["category"] == "system_setting"
        if (sysf and not p.get("restore_system_settings")) or (not sysf and not p.get("restore_files")):
            continue
        if dest.startswith("~/"):
            dest = home + dest[1:]
        if any(dest == s or dest.startswith(s.rstrip("/") + "/") for s in skip):
            skipped += 1
            continue
        plan.append((arc, e, dest, sysf))

    # ---- safety checkpoint of what will be overwritten ----------------------
    ck_dir = "/var/backups/syntrix"
    os.makedirs(ck_dir, exist_ok=True)
    ck = f"{ck_dir}/pre_restore_{rid}.tar.gz"
    kept = 0
    with tarfile.open(ck, "w:gz") as tf:
        for _arc, _e, dest, _s in plan:
            if os.path.isfile(dest) and not os.path.islink(dest):
                tf.add(dest, arcname=dest.lstrip("/"))
                kept += 1
    os.chmod(ck, 0o600)
    print(f"CHECKPOINT {ck} ({kept} existing file(s) saved)")

    restored_f = restored_s = 0
    touched = set()
    for arc, e, dest, sysf in plan:
        src = os.path.join(stage, arc)
        if not os.path.isfile(src):
            continue
        if dest == "/etc/ssh/sshd_config":      # never install a config sshd rejects
            tmp = "/tmp/syntrix_sshd_config.new"
            shutil.copyfile(src, tmp)
            rc, out = run(["sshd", "-t", "-f", tmp])
            os.unlink(tmp)
            if rc != 0:
                print(f"SKIP {dest}: sshd -t failed: {out}")
                skipped += 1
                continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(src, dest)
        os.chmod(dest, int(e.get("mode", "0o644"), 8))
        if dest.startswith(home + "/") and pw:    # home content belongs to the TARGET user
            os.chown(dest, pw.pw_uid, pw.pw_gid)
            d = os.path.dirname(dest)
            while d.startswith(home + "/"):        # directories we may have just created
                os.chown(d, pw.pw_uid, pw.pw_gid) if os.stat(d).st_uid == 0 else None
                d = os.path.dirname(d)
        else:
            try:
                os.chown(dest, pwd.getpwnam(e["owner"]).pw_uid, grp.getgrnam(e["group"]).gr_gid)
            except (KeyError, PermissionError):
                pass
        touched.add(dest)
        if sysf:
            restored_s += 1
        else:
            restored_f += 1

    # ---- reload affected services -------------------------------------------
    def changed(prefix):
        return any(t.startswith(prefix) for t in touched)

    if changed("/etc/ssh/"):
        rc, out = run(["systemctl", "reload", "ssh"])
        if rc != 0:
            rc, out = run(["systemctl", "reload", "sshd"])
        print("RELOAD ssh" if rc == 0 else f"WARN ssh reload failed: {out}")
    if changed("/etc/ufw/") and shutil.which("ufw"):
        rc, out = run(["ufw", "reload"])
        print("RELOAD ufw" if rc == 0 else f"WARN ufw reload failed: {out}")
    if changed("/etc/systemd/system/"):
        run(["systemctl", "daemon-reload"])
        print("RELOAD systemd daemon-reload")
    if changed("/etc/netplan/"):
        print("NOTE netplan files restored but NOT applied - review, then run: netplan try")
    shutil.rmtree(stage, ignore_errors=True)
    print("SYNTRIX_RESTORE=" + json.dumps({"files": restored_f, "system": restored_s, "skipped": skipped,
                                           "checkpoint": ck}))


if __name__ == "__main__":
    main()
