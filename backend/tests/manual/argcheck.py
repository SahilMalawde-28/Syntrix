import yaml, json, subprocess, sys, pathlib, functools
BASE = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path('/home/claude/Syntrix/backend/ansible/deployment')
KEYWORDS = {'name','when','register','become','become_user','loop','loop_control','block','rescue','always','vars','tags','failed_when','changed_when',
            'ignore_errors','no_log','delegate_to','notify','environment','args','retries','delay','until','check_mode','diff','run_once','any_errors_fatal','quiet','throttle','timeout'}
@functools.lru_cache(None)
def doc(fqcn):
    fqcn = {'ansible.builtin.yum': 'ansible.builtin.dnf'}.get(fqcn, fqcn)   # yum is an alias/redirect of dnf; same option names we use
    r = subprocess.run(['ansible-doc', '-t', 'module', fqcn, '--json'], capture_output=True, text=True)
    if r.returncode: return None
    raw = json.loads(r.stdout); d = raw[next(iter(raw))]['doc']['options'] or {}   # follow redirects (e.g. yum -> dnf)
    names = {}
    for k, v in d.items():
        names[k] = v
        for a in v.get('aliases', []) or []: names[a] = v
    return names, {k for k, v in d.items() if v.get('required')}
problems = []; checked = 0
def check_task(t, src):
    global checked
    mod = next((k for k in t if k not in KEYWORDS and '.' in k and k.split('.')[0] in ('ansible',)), None)
    if mod:
        d = doc(mod)
        if d is None: problems.append(f"{src}: unknown module {mod}"); return
        opts, req = d; args = t[mod] if isinstance(t[mod], dict) else {}
        checked += 1
        for k, v in args.items():
            if k not in opts and k != '_raw_params' and not (mod.endswith('.set_fact') or mod.endswith('.debug') or mod.endswith('.assert') and False):
                if mod.endswith('.set_fact'): continue
                problems.append(f"{src}: [{t.get('name')}] {mod}: unknown parameter '{k}'")
            elif k in opts and opts[k].get('choices') and isinstance(v, str) and '{{' not in v and v not in opts[k]['choices']:
                problems.append(f"{src}: [{t.get('name')}] {mod}: '{k}={v}' not in choices {opts[k]['choices']}")
        missing = [r for r in req if r not in args and not any(a in args for a, o in opts.items() if o is opts.get(r))]
        if missing and not mod.endswith('.set_fact'): problems.append(f"{src}: [{t.get('name')}] {mod}: missing required {missing}")
    for key in ('block', 'rescue', 'always'):
        for sub in t.get(key, []) or []: check_task(sub, src)
for f in sorted(BASE.rglob('*.yml')):
    data = yaml.safe_load(f.read_text())
    for play in (data if isinstance(data, list) and data and 'hosts' in data[0] else [{'tasks': data}]):
        for t in play.get('tasks', []): check_task(t, f.name)
print(f"checked {checked} module invocations in {BASE}")
print("\n".join(problems) if problems else "NO ARGUMENT PROBLEMS")
sys.exit(1 if problems else 0)
