import re, sys, yaml, pathlib, uuid
sys.path.insert(0, '/home/claude/Syntrix/backend')
from controllers import deployment_controller as dc
BASE = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else '/home/claude/Syntrix/backend/ansible/deployment')
H = 'a' * 64
man = [{"path": "a/b.txt", "size": 1, "sha256": H, "key": "f/0"}]
def art(ext, name='demo'): return {"local_path": "/s/payload", "sha256": H, "ext": ext, "filename": 'x' + ext, "name": name}
def spec(os_, t, **kw): return {"job_id": str(uuid.uuid4()), "deployment_type": t, "target_os": os_, **kw}
SPECS = {  # playbook -> specs that are routed to it by select_playbook
 'install_windows.yml': [spec('windows', 'application', artifact=art(e), installation_arguments='/S') for e in ('.exe', '.msi', '.msu', '.msp')],
 'install_linux.yml': [spec('linux', 'application', artifact=art(e), allow_script_execution=True) for e in ('.deb', '.rpm', '.sh', '.appimage')],
 'patch_windows.yml': [spec('windows', 'patch', patch_mode='package_file', artifact=art('.msu')), spec('windows', 'patch', patch_mode='update_packages', packages=['KB5034441']),
                       spec('windows', 'patch', patch_mode='update_all', full_update_approved=True)],
 'patch_linux.yml': [spec('linux', 'patch', patch_mode='package_file', artifact=art('.deb')), spec('linux', 'patch', patch_mode='update_packages', packages=['openssl']),
                     spec('linux', 'patch', patch_mode='update_all', full_update_approved=True)],
 'deploy_file.yml': [spec(o, 'file', destination_path='/opt/x' if o == 'linux' else 'C:\\x', artifact={"local_path": "/s", "sha256": H, "filename": "f.txt"}) for o in ('linux', 'windows')],
 'deploy_folder.yml': [spec(o, 'folder', destination_path='/opt/x' if o == 'linux' else 'C:\\x', artifact={"local_dir": "/s", "manifest": man, "sha256": H}) for o in ('linux', 'windows')],
}
SPECS['verify_deployment.yml'] = [s for v in SPECS.values() for s in v]
def provided(specs, pb):
    keys = set()
    for s in specs:
        assert dc.select_playbook(s) == pb or pb == 'verify_deployment.yml', (pb, dc.select_playbook(s))
        v = dc.build_vars(s, 'host-1'); keys |= set(v)
        if pb == 'verify_deployment.yml': keys.add('dep_skipped_existing')   # controller adds this after a 'skipped' main run
    return keys
def local_defs(node, acc):
    if isinstance(node, dict):
        if 'register' in node: acc.add(node['register'])
        for k in ('ansible.builtin.set_fact',):
            if k in node and isinstance(node[k], dict): acc |= set(node[k])
        for v in node.values(): local_defs(v, acc)
    elif isinstance(node, list):
        for i in node: local_defs(i, acc)
bad = 0
for pb, specs in SPECS.items():
    shared = {'windows': ['win_stage_and_run_installer.yml'], 'linux': ['linux_stage_and_install.yml']}
    osn = 'windows' if pb.endswith('windows.yml') else 'linux' if pb.endswith('linux.yml') else None
    texts = [(BASE / pb).read_text()] + ([(BASE / 'tasks' / t).read_text() for t in shared[osn]] if osn and pb.startswith(('install_', 'patch_')) else [])
    texts = ["\n".join(l for l in t.split("\n") if not l.lstrip().startswith('#')) for t in texts]   # ignore comments
    text = "\n".join(texts); defs = set()
    for t in texts: local_defs(yaml.safe_load(t), defs)
    prov = provided(specs, pb)
    used = set(re.findall(r'\bdep_[a-z0-9_]+', text))
    problems = []
    for v in sorted(used - prov - defs):
        uses = [m.start() for m in re.finditer(r'\b' + v + r'\b', text)]
        unguarded = [u for u in uses if not re.match(r'\b' + v + r'\s*\|\s*default', text[u:u + 80])]
        # variables intentionally only set for some OS/type branches are fine if every use is behind a default or a 'when' on the branch
        if unguarded: problems.append(v)
    # variables provided but never used = dead weight (informational)
    unused = sorted(k for k in prov if k not in used and k not in ('target_hosts',))
    status = 'OK ' if not problems else 'BAD'
    bad += bool(problems)
    print(f"{status} {pb:<24} uses {len(used):>2} dep_* vars | undefined-and-unguarded: {problems or 'none'}" + (f" | provided-but-unused: {unused}" if unused else ''))
sys.exit(bad)
