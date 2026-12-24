"""Prerequisite checks: tools, terraform.tfvars and SSH keys."""

import getpass
import re
import socket
import subprocess
import sys
from datetime import datetime

from lib.common import (
    BASE_DIR,
    SSH_KEY_PATH,
    TERRAFORM_DIR,
    check_command_exists,
    print_error,
    print_header,
    print_status,
    print_warning,
)
from lib.tfconfig import parse_tfvars

# jq and ssh are used by terraform-opentofu/wait_for_vm.sh, which would
# otherwise retry for 30 minutes before giving up.
REQUIRED_COMMANDS = ("ansible-playbook", "jq", "ssh", "ssh-keygen")
REQUIRED_PLAYBOOKS = (
    "add_nat_rules.yml",
    "configure-vms.yml",
    "k3s_install.yml",
    "docker_install.yml",
    "install_openfaas.yml",
)


def check_prerequisites():
    """Exit with an error if a required tool or file is missing."""
    print_header("CHECK PREREQUISITES")
    missing = [
        f"command '{name}'"
        for name in REQUIRED_COMMANDS
        if not check_command_exists(name)
    ]
    if not (check_command_exists("tofu") or check_command_exists("terraform")):
        missing.append("command 'tofu' (or 'terraform')")
    missing += [
        f"playbook '{name}'"
        for name in REQUIRED_PLAYBOOKS
        if not (BASE_DIR / "playbooks" / name).is_file()
    ]
    if not any(TERRAFORM_DIR.glob("*.tf")):
        missing.append(f".tf files in {TERRAFORM_DIR}")

    if missing:
        for item in missing:
            print_error(f"Missing {item}")
        sys.exit(1)
    print_status("✓ All requirements are satisfied")


def validate_tfvars_file():
    """Return True if terraform.tfvars defines the variables we rely on."""
    print_header("FILE VALIDATION TERRAFORM.TFVARS")
    path = TERRAFORM_DIR / "terraform.tfvars"
    if not path.is_file():
        print_error(f"File {path} not found!")
        print_status("Copy terraform.tfvars.example and adapt it.")
        return False

    tfvars = parse_tfvars(path)
    valid = True
    for name, example in (
        ("ci_user", "username"),
        ("proxmox_host", "192.168.1.100"),
    ):
        if tfvars.get(name):
            print_status(f"✓ {name} configured: {tfvars[name]}")
        else:
            print_error(f"Variable {name} not set in {path}")
            print_status(f'Add a line like: {name} = "{example}"')
            valid = False

    host = tfvars.get("proxmox_host")
    if host and not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        print_warning(f"proxmox_host is not a plain host name or IP: '{host}'")
    return valid


def setup_ssh_keys():
    """Make sure the SSH key pair exists, never overwriting an existing one."""
    print_header("SSH CONFIGURATION")
    private_key = SSH_KEY_PATH
    public_key = private_key.with_name(private_key.name + ".pub")

    if public_key.exists():
        print_status(f"✓ Existing SSH key found: {public_key}")
        if not private_key.exists():
            print_warning(f"Private key {private_key} is missing")
        else:
            private_key.chmod(0o600)
        return True

    private_key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if private_key.exists():
            print_warning("SSH public key not found. Deriving it...")
            result = subprocess.run(
                ["ssh-keygen", "-y", "-P", "", "-f", str(private_key)],
                check=True,
                capture_output=True,
                text=True,
            )
            public_key.write_text(result.stdout)
        else:
            print_warning("SSH key not found. Generating a new one...")
            comment = (
                f"{getpass.getuser()}@{socket.gethostname()}"
                f"-{datetime.now():%Y%m%d}"
            )
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "rsa", "-b", "4096", "-N", ""]
                + ["-C", comment, "-f", str(private_key)],
                check=True,
                capture_output=True,
                text=True,
            )
    except subprocess.CalledProcessError as e:
        print_error(f"ssh-keygen failed: {e.stderr.strip()}")
        return False
    private_key.chmod(0o600)
    print_status(f"✓ SSH public key ready: {public_key}")
    return True
