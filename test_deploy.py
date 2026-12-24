#!/usr/bin/env python3
"""Tests for deploy.py and lib: nothing here touches the real project files."""

import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import deploy
from lib import prereq, terraform
from lib.tfconfig import parse_tfvars, read_state


@pytest.fixture
def config(tmp_path, monkeypatch):
    """Write deploy.config; the real one is never read."""
    path = tmp_path / "deploy.config"
    monkeypatch.setattr(deploy.load_config, "__defaults__", (path,))
    return path


@pytest.fixture
def argv(monkeypatch):
    def set_argv(*args):
        monkeypatch.setattr("sys.argv", ["deploy.py", *args])

    return set_argv


@pytest.fixture
def tofu(monkeypatch):
    """Record the tofu calls; `codes` sets the exit code of a subcommand."""
    calls, codes = [], {"plan": 2}

    def fake_run(command, check=True, capture_output=False, cwd=None):
        assert cwd == terraform.TERRAFORM_DIR
        calls.append(" ".join(command[1:]))
        code = codes.get(command[1], 0)
        if check and code:
            raise subprocess.CalledProcessError(code, command)
        return SimpleNamespace(returncode=code, stdout="v1\n")

    monkeypatch.setattr(terraform, "run_command", fake_run)
    monkeypatch.setattr(terraform, "check_command_exists", lambda _: True)
    return SimpleNamespace(calls=calls, codes=codes)


@pytest.fixture
def stack(monkeypatch, tmp_path, config, tofu):
    """A deploy.main() that can run entirely, with fake external commands."""
    playbooks, failing = [], set()

    def fake_playbook(name, playbook, inventory):
        playbooks.append(playbook)
        return playbook not in failing

    monkeypatch.setattr(deploy, "run_ansible_playbook", fake_playbook)
    monkeypatch.setattr(deploy, "check_prerequisites", lambda: None)
    monkeypatch.setattr(deploy, "validate_tfvars_file", lambda: True)
    monkeypatch.setattr(deploy, "setup_ssh_keys", lambda: True)
    monkeypatch.setattr(deploy, "read_state", lambda workspace: {})
    monkeypatch.setattr(deploy, "NAT_INVENTORY", tmp_path / "nat.ini")
    monkeypatch.setattr(deploy, "VM_INVENTORY", tmp_path / "vms.ini")
    return SimpleNamespace(tofu=tofu, playbooks=playbooks, failing=failing)


# --- Configuration ---------------------------------------------------------


def test_missing_config_is_harmless(config, argv):
    argv()
    args = deploy.parse_arguments()
    assert not any(
        value for name, value in vars(args).items()
    ), "no option may be enabled by default"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("true", True),
        ('"true"', True),
        ("yes", True),
        ("1", True),
        ("false", False),
        ("no", False),
        ("0", False),
        ("", False),
        ("false ; a comment", False),
    ],
)
def test_boolean_values(config, value, expected):
    config.write_text(f"[destruction]\ndestroy={value}\n")
    assert deploy.load_config()["destroy"] is expected


@pytest.mark.parametrize("text", ["[destruction]\ndestroy=maybe\n", "junk"])
def test_invalid_config_aborts(config, text):
    config.write_text(text)
    with pytest.raises(SystemExit) as error:
        deploy.load_config()
    assert error.value.code == 1


def test_command_line_overrides_config(config, argv):
    config.write_text(
        "[terraform]\nworkspace=dev\n[destruction]\ndestroy=true\n"
        "[skip_options]\nno_k3s=true\n"
    )
    argv()
    args = deploy.parse_arguments()
    assert (args.workspace, args.destroy, args.no_k3s) == ("dev", True, True)
    argv("--workspace", "prod", "--no-destroy")
    args = deploy.parse_arguments()
    assert (args.workspace, args.destroy) == ("prod", False)


def test_shipped_config_is_valid():
    config = deploy.load_config(deploy.BASE_DIR / "deploy.config")
    assert config["destroy"] is False


# --- Deploy ----------------------------------------------------------------


def test_full_deployment(stack, argv):
    argv("--auto-approve", "--workspace", "prod")
    assert deploy.main() == 0
    assert stack.tofu.calls[0] == "workspace select prod"
    assert stack.tofu.calls[-1] == "apply tfplan"
    assert stack.playbooks == [step[2] for step in deploy.ANSIBLE_STEPS]


def test_skip_options(stack, argv):
    argv("--auto-approve", "--skip-nat", "--no-docker")
    assert deploy.main() == 0
    assert stack.playbooks == [
        "configure-vms.yml",
        "k3s_install.yml",
        "install_openfaas.yml",
    ]


def test_skip_ansible(stack, argv):
    argv("--auto-approve", "--skip-ansible")
    assert deploy.main() == 0
    assert stack.playbooks == []


def test_playbook_failure_is_reported(stack, argv):
    stack.failing.add("k3s_install.yml")
    argv("--auto-approve")
    assert deploy.main() == 1
    assert "docker_install.yml" in stack.playbooks, "the others still run"


def test_apply_failure_stops_the_run(stack, argv):
    stack.tofu.codes["apply"] = 1
    argv("--auto-approve")
    assert deploy.main() == 1
    assert stack.playbooks == []


@pytest.mark.parametrize("code", [1, 127])
def test_plan_failure_never_applies(tofu, code):
    tofu.codes["plan"] = code
    with pytest.raises(SystemExit) as error:
        terraform.run_terraform_workflow(auto_approve=True)
    assert error.value.code == 1
    assert "apply tfplan" not in tofu.calls


def test_plan_without_changes(tofu):
    tofu.codes["plan"] = 0
    terraform.run_terraform_workflow(auto_approve=True)
    assert "apply tfplan" not in tofu.calls


@pytest.mark.parametrize("answer, applied", [("y", True), ("", False)])
def test_plan_confirmation(tofu, answer, applied):
    with patch("builtins.input", return_value=answer):
        try:
            terraform.run_terraform_workflow()
        except SystemExit as error:
            assert error.code == 0
    assert ("apply tfplan" in tofu.calls) is applied


def test_missing_workspace_is_created(tofu):
    tofu.codes["workspace"] = 1
    with pytest.raises(subprocess.CalledProcessError):
        terraform.select_terraform_workspace("new")
    assert tofu.calls == ["workspace select new", "workspace new new"]


@pytest.mark.parametrize(
    "flags, runs",
    [
        ([], False),
        (["--force-redeploy"], True),
        (["--continue-if-deployed"], True),
    ],
)
def test_existing_deployment(stack, argv, monkeypatch, flags, runs):
    monkeypatch.setattr(deploy, "read_state", lambda _: {"resources": [1]})
    argv("--auto-approve", *flags)
    assert deploy.main() == 0
    assert bool(stack.tofu.calls) is runs


# --- Destroy ---------------------------------------------------------------


def test_destroy_uses_the_workspace(stack, argv):
    deploy.NAT_INVENTORY.write_text("x")
    argv("--destroy", "--auto-approve", "--workspace", "prod")
    assert deploy.main() == 0
    assert stack.playbooks == ["remove_nat_rules.yml"]
    assert stack.tofu.calls[-2:] == [
        "workspace select prod",
        "destroy -auto-approve",
    ]
    assert not deploy.NAT_INVENTORY.exists()


def test_destroy_never_creates_a_workspace(stack, argv):
    stack.tofu.codes["workspace"] = 1
    argv("--destroy", "--auto-approve", "--workspace", "typo")
    assert deploy.main() == 1
    assert stack.tofu.calls[-1] == "workspace select typo"


def test_destroy_asks_before_touching_anything(stack, argv):
    argv("--destroy")
    with patch("builtins.input", return_value="n"):
        assert deploy.main() == 0
    assert stack.playbooks == stack.tofu.calls == []


def test_failed_destroy_keeps_the_inventory(stack, argv):
    deploy.NAT_INVENTORY.write_text("x")
    stack.tofu.codes["destroy"] = 1
    argv("--destroy", "--auto-approve")
    assert deploy.main() == 1
    assert deploy.NAT_INVENTORY.exists()


# --- Ansible ---------------------------------------------------------------


@pytest.mark.parametrize(
    "status, expected", [("successful", True), ("failed", False)]
)
def test_run_ansible_playbook(tmp_path, status, expected):
    inventory = tmp_path / "inventory.ini"
    inventory.write_text("[all]\n")
    events = [
        {
            "event": "runner_on_failed",
            "event_data": {"task": "t", "host": "h", "res": {"msg": "no"}},
        }
    ]
    result = SimpleNamespace(status=status, events=events)
    with patch("ansible_runner.run", return_value=result) as run:
        assert (
            deploy.run_ansible_playbook("x", "k3s_install.yml", inventory)
            is expected
        )
    assert run.call_args.kwargs["inventory"] == str(inventory)


def test_run_ansible_playbook_without_inventory(tmp_path):
    with patch("ansible_runner.run") as run:
        assert not deploy.run_ansible_playbook(
            "x", "k3s_install.yml", tmp_path / "missing.ini"
        )
    run.assert_not_called()


# --- SSH keys --------------------------------------------------------------


def test_ssh_keys(tmp_path, monkeypatch):
    private = tmp_path / ".ssh" / "id_rsa"
    public = tmp_path / ".ssh" / "id_rsa.pub"
    monkeypatch.setattr(prereq, "SSH_KEY_PATH", private)

    assert prereq.setup_ssh_keys(), "generates a new pair"
    original, original_public = private.read_text(), public.read_text()
    assert stat.S_IMODE(private.stat().st_mode) == 0o600

    public.unlink()
    assert prereq.setup_ssh_keys(), "derives the missing public key"
    assert private.read_text() == original, "the private key is untouched"
    assert public.read_text().split()[:2] == original_public.split()[:2]


def test_unusable_private_key_is_preserved(tmp_path, monkeypatch):
    private = tmp_path / "id_rsa"
    private.write_text("not a key")
    monkeypatch.setattr(prereq, "SSH_KEY_PATH", private)
    assert not prereq.setup_ssh_keys()
    assert private.read_text() == "not a key"


# --- terraform.tfvars and state --------------------------------------------


def test_parse_tfvars(tmp_path):
    path = tmp_path / "terraform.tfvars"
    path.write_text(r"""
# proxmox_user = "commented@pam"
proxmox_user = "real@pve"  # comment
url = "https://host:8006/api2/json" // comment
password = "a#b//c\"d"
/* vm_count = 9 */
vm_count=2
one_line = { "a" = "k3s", b = "docker" }
vm_roles = {
  "vm-1" = "k3s" # first
  vm-2   = "docker"
}
last = "x"
""")
    assert parse_tfvars(path) == {
        "proxmox_user": "real@pve",
        "url": "https://host:8006/api2/json",
        "password": 'a#b//c"d',
        "vm_count": "2",
        "one_line": {"a": "k3s", "b": "docker"},
        "vm_roles": {"vm-1": "k3s", "vm-2": "docker"},
        "last": "x",
    }
    assert parse_tfvars(tmp_path / "missing") == {}


def test_validate_tfvars_file(tmp_path, monkeypatch):
    monkeypatch.setattr(prereq, "TERRAFORM_DIR", tmp_path)
    assert not prereq.validate_tfvars_file()
    path = tmp_path / "terraform.tfvars"
    path.write_text('ci_user = "ubuntu"\n# proxmox_host = "x"\n')
    assert not prereq.validate_tfvars_file()
    path.write_text('ci_user = "ubuntu"\nproxmox_host = "x"\n')
    assert prereq.validate_tfvars_file()


def test_read_state_follows_the_workspace(tmp_path):
    prod = tmp_path / "terraform.tfstate.d" / "prod"
    prod.mkdir(parents=True)
    (prod / "terraform.tfstate").write_text('{"name": "prod"}')
    (tmp_path / "terraform.tfstate").write_text('{"name": "default"}')

    def name(workspace=None):
        return read_state(workspace, tmp_path).get("name")

    assert name() == "default"
    assert name("prod") == "prod"
    assert name("missing") is None
    (tmp_path / ".terraform").mkdir()
    (tmp_path / ".terraform" / "environment").write_text("prod")
    assert name() == "prod"
    assert name("default") == "default"


def test_vm_inventory_has_the_nat_ports_of_each_k3s_vm():
    jinja2 = pytest.importorskip("jinja2")
    vms = {"vm-1": "k3s", "vm-2": "k3s", "vm-3": "docker"}
    ports = {"SSH": 22, "k3s": 6443, "OpenFaaS": 31112}
    hostvars = {"pve": {"ansible_ssh_private_key_file": "key"}}
    for vm, role in vms.items():
        for service, port in ports.items():
            if role == "k3s" or service == "SSH":
                hostvars[f"{vm}_{service.lower()}"] = {
                    "vm_name": vm,
                    "vm_role": role,
                    "vm_port": port,
                    "vm_user": "ubuntu",
                }
    services = [name for name in hostvars if name != "pve"]
    template = deploy.BASE_DIR / "templates" / "ssh_inventory.ini.j2"
    inventory = jinja2.Template(
        template.read_text(), undefined=jinja2.StrictUndefined
    ).render(
        ansible_host="pve",
        groups={"port_mappings": services},
        hostvars=hostvars,
        vm_port_mappings={name: f"port-of-{name}" for name in services},
    )

    lines = {
        line.split()[0]: line
        for line in inventory.splitlines()
        if "ansible_port=" in line
    }
    assert lines.keys() == vms.keys()
    for vm in ("vm-1", "vm-2"):
        assert f"ansible_port=port-of-{vm}_ssh " in lines[vm]
        assert f"k3s_api_port_external=port-of-{vm}_k3s " in lines[vm]
        assert f"openfaas_port_external=port-of-{vm}_openfaas " in lines[vm]
    assert "openfaas_port_external" not in lines["vm-3"]
