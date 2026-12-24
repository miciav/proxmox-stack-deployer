#!/usr/bin/env python3
"""
Proxmox Stack Deployer

Creates and configures VMs on Proxmox using OpenTofu/Terraform and Ansible,
with optional K3s, Docker and OpenFaaS installations.

Options come from the command line or from deploy.config, which must sit next
to this script.
"""

import argparse
import configparser
import subprocess
import sys

import ansible_runner

from lib.common import (
    BASE_DIR,
    print_ansible,
    print_error,
    print_header,
    print_status,
    print_warning,
)
from lib.prereq import (
    check_prerequisites,
    setup_ssh_keys,
    validate_tfvars_file,
)
from lib.terraform import (
    run_terraform_destroy,
    run_terraform_workflow,
    select_terraform_workspace,
)
from lib.tfconfig import read_state

CONFIG_FILE = BASE_DIR / "deploy.config"
NAT_INVENTORY = BASE_DIR / "inventories" / "inventory-nat-rules.ini"
VM_INVENTORY = BASE_DIR / "inventories" / "inventory_updates.ini"

# Section of deploy.config -> options and their defaults. Nothing destructive
# or unattended may be enabled by default.
CONFIG_SECTIONS = {
    "deployment": {
        "force_redeploy": False,
        "continue_if_deployed": False,
        "auto_approve": False,
    },
    "skip_options": {
        "skip_nat": False,
        "skip_ansible": False,
        "no_vm_update": False,
        "no_k3s": False,
        "no_docker": False,
        "no_openfaas": False,
    },
    "terraform": {"workspace": ""},
    "destruction": {"destroy": False},
}

# (name, option that skips it, playbook, inventory), in execution order.
# The web UI recognizes the stages by these names.
ANSIBLE_STEPS = (
    ("NAT configuration", "skip_nat", "add_nat_rules.yml", NAT_INVENTORY),
    (
        "VM configuration",
        "no_vm_update",
        "configure-vms.yml",
        VM_INVENTORY,
    ),
    ("K3s installation", "no_k3s", "k3s_install.yml", VM_INVENTORY),
    ("Docker installation", "no_docker", "docker_install.yml", VM_INVENTORY),
    (
        "OpenFaaS installation",
        "no_openfaas",
        "install_openfaas.yml",
        VM_INVENTORY,
    ),
)


def load_config(config_file=CONFIG_FILE):
    """
    Read the INI configuration file on top of the defaults.

    An unreadable file or an invalid boolean aborts the run: guessing could
    mean destroying the infrastructure instead of deploying it.
    """
    config = {}
    for options in CONFIG_SECTIONS.values():
        config.update(options)

    parser = configparser.ConfigParser(
        inline_comment_prefixes=(";", "#"), interpolation=None
    )
    try:
        found = parser.read(config_file, encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError) as e:
        print_error(f"Error reading configuration file: {e}")
        sys.exit(1)
    if not found:
        print_status(f"'{config_file}' not found, using default values")
        return config

    print_status(f"Loading configuration from '{config_file}'")
    for section, options in CONFIG_SECTIONS.items():
        for name, default in options.items():
            value = parser.get(section, name, fallback="").strip().strip("\"'")
            if not value:
                continue
            if not isinstance(default, bool):
                config[name] = value
            elif value.lower() in parser.BOOLEAN_STATES:
                config[name] = parser.BOOLEAN_STATES[value.lower()]
            else:
                print_error(
                    f"{config_file}: '{name}' must be true or false, "
                    f"not '{value}'"
                )
                sys.exit(1)
    return config


def parse_arguments():
    """Parse the command line, using deploy.config for the defaults."""
    parser = argparse.ArgumentParser(
        description="Deploy and manage VMs on Proxmox",
        epilog="Configuration file: deploy.config (command line flags "
        "override file settings)",
    )

    def flag(name, help_text):
        parser.add_argument(name, action="store_true", help=help_text)

    flag("--force-redeploy", "Deploy even if a deployment already exists")
    flag(
        "--continue-if-deployed",
        "Continue execution even if the deployment already exists",
    )
    flag("--skip-nat", "Skip NAT rule configuration")
    flag("--skip-ansible", "Skip Ansible configuration")
    flag("--no-vm-update", "Skip VM configuration (configure-vms.yml)")
    flag("--no-k3s", "Skip K3s installation (k3s_install.yml)")
    flag("--no-docker", "Skip Docker installation (docker_install.yml)")
    flag("--no-openfaas", "Skip OpenFaaS installation (install_openfaas.yml)")
    flag("--auto-approve", "Do not ask for confirmation")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--destroy",
        action="store_true",
        help="Destroy the created infrastructure",
    )
    mode.add_argument(
        "--no-destroy",
        dest="destroy",
        action="store_false",
        help="Deploy even if deploy.config says destroy=true",
    )
    parser.add_argument(
        "--workspace", help="Select a specific Terraform workspace"
    )
    parser.set_defaults(**load_config())
    return parser.parse_args()


def main():
    """Deploy or destroy the stack; return the process exit code."""
    args = parse_arguments()
    try:
        return destroy(args) if args.destroy else deploy(args)
    except subprocess.CalledProcessError as e:
        print_error(
            f"Command failed with exit code {e.returncode}: "
            f"{' '.join(map(str, e.cmd))}"
        )
        return 1


def destroy(args):
    """Remove the NAT rules, then every Terraform-managed resource."""
    print_header("INFRASTRUCTURE DESTRUCTION")
    if not args.auto_approve:
        # Ask before touching anything, NAT rules included
        target = args.workspace or "current"
        answer = input(f"Destroy everything in workspace '{target}'? (y/N): ")
        if not answer.lower().startswith("y"):
            print_warning("Destruction canceled by user")
            return 0

    if not run_ansible_playbook(
        "NAT rule removal", "remove_nat_rules.yml", NAT_INVENTORY
    ):
        print_error("NAT rule removal failed. Continuing with destruction...")
    run_terraform_destroy(args.workspace)
    for inventory in (NAT_INVENTORY, VM_INVENTORY):
        if inventory.exists():
            inventory.unlink()
    return 0


def deploy(args):
    """Run the prerequisite checks, Terraform and the Ansible playbooks."""
    print_header("STARTING DEPLOYMENT PROCESS")
    print_header("INITIAL SETUP AND VALIDATION")
    check_prerequisites()
    if not (validate_tfvars_file() and setup_ssh_keys()):
        return 1

    if not (args.force_redeploy or args.continue_if_deployed):
        if read_state(args.workspace).get("resources"):
            print_warning(
                "Already deployed. Use --force-redeploy or "
                "--continue-if-deployed to run again."
            )
            return 0

    print_header("TERRAFORM DEPLOYMENT")
    select_terraform_workspace(args.workspace)
    run_terraform_workflow(args.auto_approve)

    failed = []
    if not args.skip_ansible:
        print_header("ANSIBLE CONFIGURATION")
        for name, skip_option, playbook, inventory in ANSIBLE_STEPS:
            if getattr(args, skip_option):
                continue
            if not run_ansible_playbook(name, playbook, inventory):
                print_error(f"{name} failed. Continuing with deployment...")
                failed.append(name)

    if failed:
        print_error(f"Deployment finished with errors in: {', '.join(failed)}")
        return 1
    print_status("Deployment completed successfully")
    return 0


def run_ansible_playbook(operation_name, playbook, inventory):
    """
    Run a playbook from the playbooks directory.

    Returns:
        bool: True if the playbook succeeded, False otherwise
    """
    print_status(f"Running Ansible {operation_name}")
    playbook_path = BASE_DIR / "playbooks" / playbook
    for path in (playbook_path, inventory):
        if not path.exists():
            print_error(f"File not found: {path}")
            return False

    try:
        result = ansible_runner.run(
            private_data_dir=str(BASE_DIR),
            playbook=str(playbook_path),
            inventory=str(inventory),
            quiet=False,
            verbosity=1,
        )
    except Exception as e:  # ansible_runner raises many unrelated types
        print_error(f"Ansible {operation_name} could not run: {e!r}")
        return False

    if result.status == "successful":
        print_status(f"Ansible {operation_name} completed successfully")
        return True

    print_error(f"Ansible {operation_name} failed: {result.status}")
    for event in result.events:
        data = event.get("event_data", {})
        if event.get("event") in (
            "runner_on_failed",
            "runner_on_unreachable",
        ) and not data.get("ignore_errors"):
            message = data.get("res", {}).get("msg", "Unknown error")
            print_ansible(f"{data.get('host')}: {data.get('task')}: {message}")
    return False


if __name__ == "__main__":
    sys.exit(main())
