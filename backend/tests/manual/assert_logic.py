import yaml, subprocess, json, tempfile, os, re
tasks = yaml.safe_load(open('/home/claude/Syntrix/backend/ansible/deployment/tasks/win_stage_and_run_installer.yml'))
pick = [t for t in tasks if t['name'].startswith('[5/6]')]          # record output + fail-if-error (verbatim from the playbook)
assert len(pick) == 2
inv = tempfile.NamedTemporaryFile('w', suffix='.ini', delete=False); inv.write("h ansible_connection=local\n"); inv.close()
def run(code, ok_codes=None):
    play = [{"hosts": "h", "gather_facts": False, "vars": {"dep_install": {"result": {"exit_code": code}}, **({"dep_ok_codes": ok_codes} if ok_codes else {})}, "tasks": pick}]
    pb = tempfile.NamedTemporaryFile('w', suffix='.yml', delete=False); yaml.safe_dump(play, pb); pb.close()
    p = subprocess.run(["ansible-playbook", "-i", inv.name, pb.name], capture_output=True, text=True, env={**os.environ, "ANSIBLE_NOCOLOR": "1"})
    marker = re.findall(r"SYNTRIX_EXIT_CODE=(-?\d+)", p.stdout); reboot = re.findall(r"SYNTRIX_REBOOT_REQUIRED=(\w+)", p.stdout)
    msg = re.findall(r"msg: (Installer exited.*)", p.stdout)
    return p.returncode, (marker[-1] if marker else None), (reboot[-1] if reboot else None), (msg[0][:90] if msg else '')
bad = 0
for code, want_ok, want_reboot in [(0, True, "False"), (3010, True, "True"), (1641, True, "True"), (1603, False, None), (1, False, None), (5, False, None)]:
    rc, marker, reboot, msg = run(code)
    ok = (rc == 0) == want_ok and marker == str(code) and (reboot == want_reboot if want_ok else True)
    bad += not ok; print("PASS " if ok else "FAIL ", f"installer exit {code:>5}: host {'OK ' if rc == 0 else 'FAILED'} | marker={marker} reboot_required={reboot} {msg}")
rc, marker, *_ = run(1603, ok_codes=[0, 1603]); ok = rc == 0; bad += not ok; print("PASS " if ok else "FAIL ", "custom accepted-code list (1603 allowed) honoured")
raise SystemExit(bad)
