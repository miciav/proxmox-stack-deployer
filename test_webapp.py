"""Tests for the web dashboard."""

import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from webapp import app as web

HEADERS = {"X-Requested-With": "test"}


@pytest.fixture
def client():
    return web.app.test_client()


@pytest.fixture
def tfvars(tmp_path, monkeypatch):
    path = tmp_path / "terraform.tfvars"
    path.write_text('vm_roles = { "terraform-vm-1" = "docker" }\nvm_count=2\n')
    monkeypatch.setattr(web, "TFVARS_FILE", path)
    return path


@pytest.fixture
def run(tmp_path, tfvars, monkeypatch):
    """Run a fake deploy.py printing `lines` and return the final status."""

    def run(mode, lines, code=0):
        script = tmp_path / "fake_deploy.py"
        script.write_text(
            "import sys\n"
            "print('ARGS', *sys.argv[1:], 'STDIN', repr(sys.stdin.read()))\n"
            f"print({chr(10).join(lines)!r})\nsys.exit({code})\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(web, "DEPLOY_SCRIPT", script)
        runner = web.DeploymentRunner()
        assert runner.start(mode)
        runner._thread.join(timeout=20)
        status = runner.status_snapshot()
        status["stages"] = {s["id"]: s for s in status["stages"]}
        return status

    return run


def tasks(stage):
    return {task["label"]: task["status"] for task in stage["tasks"]}


def test_deploy_progress(run):
    status = run(
        "deploy",
        [
            "=== INITIAL SETUP AND VALIDATION ===",
            "=== CHECK PREREQUISITES ===",
            "=== TERRAFORM DEPLOYMENT ===",
            "[INFO] Using OpenTofu: OpenTofu v1",
            "[INFO] Creating VM with tofu...",
            "vm[0]: Creating...",
            "vm[1]: Creating...",
            "vm[0]: Creation complete after 3s [id=1]",
            "[INFO] Running Ansible NAT configuration",
            "TASK [Add rules [v4]] ****",
            "TASK [Add rules [v4]] ****",
            "[INFO] Ansible NAT configuration completed successfully",
            "[INFO] Running Ansible K3s installation",
            "TASK [Install] ****",
            "[ERROR] K3s installation failed. Continuing with deployment...",
            "[ERROR] Deployment finished with errors in: K3s installation",
        ],
        code=1,
    )
    assert (
        "ARGS --auto-approve --no-destroy STDIN ''" in status["logs"]
    ), "explicit mode, no prompts"
    assert (status["running"], status["return_code"]) == (False, 1)
    stages = status["stages"]
    assert {name: stage["status"] for name, stage in stages.items()} == {
        "setup": "completed",
        "terraform": "completed",
        "nat": "completed",
        "vm": "skipped",
        "k3s": "failed",
        "docker": "skipped",
        "openfaas": "skipped",
    }
    assert tasks(stages["terraform"])["Creating vm[1]"] == "completed"
    assert tasks(stages["nat"]) == {
        "Add rules [v4]": "completed",
        "Add rules [v4] (2)": "completed",
    }
    assert tasks(stages["k3s"]) == {"Install": "failed"}


def test_parallel_resources_end_on_their_own(run):
    status = run(
        "destroy",
        [
            "[INFO] Using OpenTofu: OpenTofu v1",
            "[INFO] Performing tofu destroy",
            "vm[0]: Destroying... [id=1]",
            "vm[1]: Destroying... [id=2]",
            "vm[1]: Destruction complete after 1s",
        ],
        code=1,
    )
    assert "ARGS --auto-approve --destroy STDIN ''" in status["logs"]
    assert tasks(status["stages"]["destroy_tf"]) == {
        "Select Terraform/OpenTofu": "completed",
        "Destroy VM resources": "failed",
        "Destroying vm[0]": "failed",
        "Destroying vm[1]": "completed",
    }


def test_runner_recovers_when_deploy_cannot_start(tfvars):
    runner = web.DeploymentRunner()
    with patch.object(web.subprocess, "Popen", side_effect=OSError("boom")):
        runner.start("deploy")
        runner._thread.join(timeout=20)
    status = runner.status_snapshot()
    assert not status["running"]
    assert "boom" in status["logs"][-1]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", {"k3s": True, "docker": False}),
        ('default_vm_role = "docker"', {"k3s": False, "docker": True}),
        (
            'vm_count = 2\nvm_name_prefix = "a"\n'
            'vm_roles = { "a-1" = "k3s", "a-2" = "docker" }',
            {"k3s": True, "docker": True},
        ),
        # A role given to a VM that does not exist does not count
        ('vm_roles = { "a-9" = "docker" }', {"k3s": True, "docker": False}),
    ],
)
def test_role_usage(tfvars, text, expected):
    tfvars.write_text(text)
    assert web.determine_vm_role_usage() == expected


def test_vms_lists_existing_then_planned(client, tfvars):
    tfvars.write_text(
        'vm_count = 2\nproxmox_host = "pve"\nproxmox_password = "secret"\n'
        'vm_roles = { "terraform-vm-1" = "docker" }'
    )
    state = {
        "resources": [
            {
                "type": "proxmox_virtual_environment_vm",
                "instances": [
                    {"attributes": {"vm_id": 100, "name": "terraform-vm-1"}}
                ],
            }
        ]
    }
    with patch.object(web, "read_state", return_value=state):
        response = client.get("/api/vms")
    payload = response.get_json()
    assert payload["host"] == "pve" and payload["configured"]
    assert [
        (vm["name"], vm["role"], vm["created"]) for vm in payload["vms"]
    ] == [("terraform-vm-1", "docker", True), ("terraform-vm-2", "k3s", False)]
    assert "secret" not in response.get_data(as_text=True)


def test_vms_without_configuration(client, tfvars):
    tfvars.unlink()
    with patch.object(web, "read_state", return_value={}):
        payload = client.get("/api/vms").get_json()
    assert (payload["configured"], payload["vms"]) == (False, [])


@pytest.mark.parametrize("url", ["/api/run", "/api/destroy"])
def test_post_requires_custom_header(client, url):
    with patch.object(web.runner, "start", return_value=True) as start:
        assert client.post(url).status_code == 403
        start.assert_not_called()
        assert client.post(url, headers=HEADERS).status_code == 200
        start.assert_called_once()


def test_busy_runner_returns_conflict(client):
    with patch.object(web.runner, "start", return_value=False):
        assert client.post("/api/run", headers=HEADERS).status_code == 409


def test_metrics(client):
    vms = [{"id": str(i), "name": f"vm{i}"} for i in range(3)]
    stats = [
        {"vmid": 0, "status": "running", "cpu": 0.5, "mem": 1, "maxmem": 4},
        {"vmid": 1, "status": "stopped", "maxmem": 4},
    ]
    resources = SimpleNamespace(get=lambda type: stats)
    proxmox = SimpleNamespace(cluster=SimpleNamespace(resources=resources))
    with patch.object(web, "get_tfstate_vm_info", return_value=vms):
        with patch.object(web, "connect_proxmox", return_value=proxmox):
            payload = client.get("/api/vm-metrics").get_json()
    assert [vm["online"] for vm in payload["vms"]] == [True, False, False]
    assert payload["vms"][0]["cpu_pct"] == 50
    assert payload["vms"][0]["mem"]["used_pct"] == 25


@pytest.mark.parametrize(
    "url, host, port",
    [
        ("https://pve.lan:8443/api2/json", "pve.lan", 8443),
        ("pve.lan", "pve.lan", 8006),
    ],
)
def test_connect_proxmox(url, host, port):
    creds = {"url": url, "host": "", "user": "root@pam", "password": "x"}
    with patch.object(web, "ProxmoxAPI", create=True) as api:
        with patch.object(web, "HAS_PROXMOXER", True):
            web.connect_proxmox(creds)
    assert api.call_args.args == (host,)
    assert api.call_args.kwargs["port"] == port


def test_app_starts_as_a_script():
    """`python webapp/app.py` must find lib without the cwd on sys.path."""
    code = (
        "import runpy, sys; sys.path = [p for p in sys.path if p];"
        f"runpy.run_path({web.__file__!r}, run_name='not_main')"
    )
    web.subprocess.run([sys.executable, "-c", code], check=True, cwd="/")
