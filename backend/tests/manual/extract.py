import yaml, json, sys, pathlib
base = pathlib.Path('/home/claude/Syntrix/backend/ansible/deployment')
out = {}
def walk(node, src):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == 'ansible.windows.win_powershell' and isinstance(v, dict) and 'script' in v:
                out[f"{src}::{node.get('name')}"] = v['script']
            walk(v, src)
    elif isinstance(node, list):
        for i in node: walk(i, src)
for f in sorted(base.rglob('*.yml')): walk(yaml.safe_load(f.read_text()), f.name)
json.dump(out, open('/tmp/winps/scripts.json', 'w'), indent=1)
for k in out: print(k)
