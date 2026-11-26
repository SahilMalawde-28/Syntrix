# Manual / environment-dependent test harnesses (not collected by pytest)

| File | What it proves | Needs |
|---|---|---|
| `setup_ssh_slave.sh` + `ssh_slave_e2e.py` + `ssh_slave_patch_e2e.py` | Whole host->slave flow over REAL SSH + password sudo: runner (claim, authz, artifact verify) -> controller -> Ansible -> per-device results. File, folder, .deb, .sh, tamper, dead host (partial), exit codes, patch | root on a disposable Linux box |
| `extract.py`, `harness.ps1`, `behaviour.ps1` | The exact PowerShell embedded in the Windows playbooks: parses, builds the right msiexec/wusa/exe command lines, captures exit codes, verifies folder checksums, detects apps/KBs (Windows-only cmdlets mocked) | PowerShell 7 (`pwsh`) on Linux |
| `assert_logic.py` | The real Windows exit-code accept/fail tasks (0/3010/1641 ok, 1603 etc. fail) | ansible-core |
| `argcheck.py` | Every module call validated against `ansible-doc` schemas (unknown/missing params, bad choices) | ansible installed |
| `contract.py` | Every `dep_*` var the playbooks use is provided by the controller or guarded | none |

**None of this replaces one run on a real Windows PC** (WinRM transport, real msiexec/wusa/Windows Update).
