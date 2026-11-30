import argparse
import subprocess
import sys


def build_extra_vars(args):
    extra_vars = {
        "target_hosts": getattr(args, "target", "all") or "all",
        "user": getattr(args, "username", "labadmin") or "labadmin",
        "group": getattr(args, "group", "labusers") or "labusers",
        "hostname": getattr(args, "hostname", "") or "",
        "dns_server": getattr(args, "dns_server", "8.8.8.8") or "8.8.8.8",
        "package_name": getattr(args, "package_name", "vim") or "vim",
        "config_src": getattr(args, "config_src", "/etc/hosts") or "/etc/hosts",
        "config_dest": getattr(args, "config_dest", "/tmp/hosts_backup") or "/tmp/hosts_backup",
        "file_path": getattr(args, "file_path", "/tmp/test_config") or "/tmp/test_config",
        "file_content": getattr(args, "file_content", "configured=true") or "configured=true",
        "command": getattr(args, "command", "echo Provisioning done on $(hostname)")
        or "echo Provisioning done on $(hostname)",
        "safe_mode": bool(getattr(args, "safe_mode", True)),
        "modify_file_flag": bool(getattr(args, "modify_file", False)),
        "run_cmd": bool(getattr(args, "run_command", False)),
    }
    return extra_vars


def run_playbook(playbook, extra_vars=None):
    cmd = ["ansible-playbook", playbook]

    if extra_vars:
        for k, v in extra_vars.items():
            cmd.extend(["-e", f"{k}={v}"])

    print(f"\n[Provision] Running: {' '.join(cmd)}\n")

    try:
        subprocess.run(cmd, check=True)
        print("\n✅ Success\n")
        return True
    except subprocess.CalledProcessError:
        print("\n❌ Failed\n")
        return False


def run_provision_cli(args):
    if getattr(args, "action", None) != "run":
        print(f"Unsupported provision action: {getattr(args, 'action', None)}", file=sys.stderr)
        sys.exit(2)

    extra_vars = build_extra_vars(args)
    ok = run_playbook("playbooks/provision_machine.yml", extra_vars)
    if not ok:
        sys.exit(1)


def provision_machine():
    print("\n=== Provision New Machine ===")

    host = input("Target host (default: all): ").strip() or "all"
    user = input("Username (default: labadmin): ").strip() or "labadmin"
    group = input("Group (default: labusers): ").strip() or "labusers"
    hostname = input("Hostname (leave empty to skip): ").strip()
    dns = input("DNS (default: 8.8.8.8): ").strip() or "8.8.8.8"
    package_name = input("Package name (default: vim): ").strip() or "vim"
    command = input("Command (default: echo Provisioning done on $(hostname)): ").strip()

    safe_mode = input("Enable SAFE MODE? (y/n, default=y): ").strip().lower() != "n"
    modify_file_flag = input("Modify config files? (y/n): ").strip().lower() == "y"
    run_cmd = input("Run custom command? (y/n): ").strip().lower() == "y"

    ns = argparse.Namespace(
        action="run",
        target=host,
        username=user,
        group=group,
        hostname=hostname,
        dns_server=dns,
        package_name=package_name,
        command=command or "echo Provisioning done on $(hostname)",
        safe_mode=safe_mode,
        modify_file=modify_file_flag,
        run_command=run_cmd,
    )
    run_playbook("playbooks/provision_machine.yml", build_extra_vars(ns))


def menu():
    while True:
        print("\n========== Provisioning Menu ==========")
        print("1. Full Provision Machine")
        print("2. Exit")

        choice = input("Enter choice: ").strip()

        if choice == "1":
            provision_machine()
        elif choice == "2":
            break
        else:
            print("Invalid choice")


if __name__ == "__main__":
    menu()