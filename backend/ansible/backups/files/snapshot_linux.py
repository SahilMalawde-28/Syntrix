#!/usr/bin/env python3
"""Syntrix versioned backup - Linux snapshot (runs ON the target, stdlib only).

Usage: snapshot_linux.py <params.json>

params: snapshot_id, home, resolved_paths [{path,type}], exclude_patterns [..],
        include_system_settings, system_files [..]

Builds /tmp/syntrix_snap_<id>/ then packs /tmp/syntrix_snap_<id>.tar.gz and writes
/tmp/syntrix_snap_<id>.manifest.json. Prints one line:  SYNTRIX_SNAPSHOT={json}
Symlinks are never followed (a link to /etc/shadow inside ~/Documents must not
be pulled into a backup).
"""
import fnmatch, hashlib, json, os, pwd, grp, shutil, subprocess, sys, tarfile, time


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def excluded(rel_parts, patterns):
    for part in rel_parts:
        for pat in patterns:
            if fnmatch.fnmatch(part, pat):
                return True
    return False


def owner_of(st):
    try:
        u = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        u = str(st.st_uid)
    try:
        g = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        g = str(st.st_gid)
    return u, g


def main():
    with open(sys.argv[1], encoding="utf-8") as fh:
        p = json.load(fh)
    sid = p["snapshot_id"]
    home = p["home"].rstrip("/") or "/"
    patterns = p.get("exclude_patterns") or []
    work = f"/tmp/syntrix_snap_{sid}"
    archive = f"{work}.tar.gz"
    manifest_out = f"{work}.manifest.json"
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(os.path.join(work, "system_settings", "fs"), exist_ok=True)
    os.makedirs(os.path.join(work, "system_settings", "exports"), exist_ok=True)
    os.makedirs(os.path.join(work, "files"), exist_ok=True)

    files, warnings = {}, []

    def add(src, arc, category, dest):
        """Copy one regular file into the work tree and record it."""
        target = os.path.join(work, arc)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        st = os.stat(src)
        shutil.copyfile(src, target)
        os.chmod(target, st.st_mode & 0o7777)
        user, group = owner_of(st)
        files[arc] = {"sha256": sha256_file(target), "size": st.st_size, "category": category,
                      "dest": dest, "mode": oct(st.st_mode & 0o7777), "owner": user, "group": group}

    def walk(src, arc_root, category, dest_root):
        if os.path.islink(src):
            warnings.append(f"skipped symlink: {src}")
            return
        if os.path.isfile(src):
            try:
                add(src, arc_root, category, dest_root)
            except OSError as exc:
                warnings.append(f"unreadable: {src} ({exc.strerror})")
            return
        if not os.path.isdir(src):
            warnings.append(f"not found: {src}")
            return
        for cur, dirs, names in os.walk(src, followlinks=False):
            rel = os.path.relpath(cur, src)
            parts = [] if rel == "." else rel.split(os.sep)
            dirs[:] = [d for d in dirs if not excluded(parts + [d], patterns) and not os.path.islink(os.path.join(cur, d))]
            for n in names:
                if excluded(parts + [n], patterns):
                    continue
                s = os.path.join(cur, n)
                if os.path.islink(s):
                    continue
                sub = "/".join(parts + [n])
                try:
                    add(s, f"{arc_root}/{sub}", category, f"{dest_root.rstrip('/')}/{sub}")
                except OSError as exc:
                    warnings.append(f"unreadable: {s} ({exc.strerror})")

    # ---- system settings (files copied verbatim from /etc ...) --------------
    if p.get("include_system_settings", True):
        for sysf in p.get("system_files", []):
            walk(sysf, "system_settings/fs" + sysf, "system_setting", sysf)

        def export(name, cmds):
            for cmd in cmds:
                if shutil.which(cmd[0]):
                    try:
                        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120).stdout
                    except Exception as exc:  # noqa: BLE001
                        warnings.append(f"{name}: {exc}")
                        return
                    arc = f"system_settings/exports/{name}"
                    with open(os.path.join(work, arc), "w", encoding="utf-8") as fh:
                        fh.write(out)
                    files[arc] = {"sha256": sha256_file(os.path.join(work, arc)), "size": len(out.encode()),
                                  "category": "system_setting", "dest": None, "export": True}
                    return
            warnings.append(f"{name}: no tool available")

        export("installed_packages.txt", [["dpkg", "--get-selections"], ["rpm", "-qa"]])
        export("enabled_services.txt", [["systemctl", "list-unit-files", "--state=enabled", "--no-pager"]])

    # ---- user selected / default paths -------------------------------------
    for item in p.get("resolved_paths", []):
        raw = item["path"]
        path = os.path.normpath(home + raw[1:] if raw.startswith("~") else raw)
        category = "folder" if item.get("type") == "folder" or os.path.isdir(path) else "file"
        if path == home or path.startswith(home + "/"):
            rel = os.path.relpath(path, home)
            walk(path, f"files/home/{rel}", category, f"~/{rel}")
        else:
            walk(path, f"files/abs{path}", category, path)

    meta = {"snapshot_id": sid, "os_family": "linux", "hostname": os.uname().nodename,
            "home": home, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "warnings": warnings}
    doc = {"meta": meta, "files": files}
    with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, sort_keys=True)
    shutil.copyfile(os.path.join(work, "manifest.json"), manifest_out)

    with tarfile.open(archive, "w:gz") as tf:
        for entry in sorted(os.listdir(work)):
            tf.add(os.path.join(work, entry), arcname=entry)
    shutil.rmtree(work, ignore_errors=True)
    print("SYNTRIX_SNAPSHOT=" + json.dumps({"files": len(files), "warnings": len(warnings), "archive": archive}))
    for w in warnings[:50]:
        print("WARN " + w)


if __name__ == "__main__":
    main()
