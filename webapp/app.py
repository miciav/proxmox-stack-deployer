#!/usr/bin/env python3
"""Simple Flask server that exposes a UI to run deploy.py."""

from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List
from urllib.parse import urlsplit

from flask import Flask, jsonify, request, send_from_directory

try:
    from proxmoxer import ProxmoxAPI

    HAS_PROXMOXER = True
except ImportError:
    HAS_PROXMOXER = False

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

from lib.tfconfig import parse_tfvars, read_state  # noqa: E402

DEPLOY_SCRIPT = BASE_DIR / "deploy.py"
TFVARS_FILE = BASE_DIR / "terraform-opentofu" / "terraform.tfvars"
ANSI_ESCAPE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
ANSIBLE_TASK = re.compile(r"TASK\s+\[(.+)\]")
RESOURCE_STARTED = re.compile(r"^(\S+): (Creating|Destroying|Modifying)\.\.\.")
RESOURCE_DONE = re.compile(
    r"^(\S+): (?:Creation|Destruction|Modifications) complete"
)


def planned_vms() -> List[Dict]:
    """List the VMs that terraform.tfvars asks for, like main.tf does."""
    tfvars = parse_tfvars(TFVARS_FILE)
    prefix = tfvars.get("vm_name_prefix", "terraform-vm")
    default_role = tfvars.get("default_vm_role", "k3s")
    explicit_roles = tfvars.get("vm_roles", {})
    count = str(tfvars.get("vm_count", "1"))
    names = [
        f"{prefix}-{i + 1}"
        for i in range(int(count) if count.isdigit() else 1)
    ]
    return [
        {
            "id": None,
            "name": name,
            "node": tfvars.get("target_node"),
            "ip": None,
            "role": explicit_roles.get(name, default_role),
        }
        for name in names
    ]


def determine_vm_role_usage() -> Dict[str, bool]:
    """Tell which roles the VMs will get."""
    roles = {vm["role"] for vm in planned_vms()}
    return {"k3s": "k3s" in roles, "docker": "docker" in roles}


def parse_proxmox_credentials() -> Dict[str, str]:
    """Extract Proxmox connection details from terraform.tfvars."""
    tfvars = parse_tfvars(TFVARS_FILE)
    user = (
        tfvars.get("proxmox_user") or tfvars.get("proxmox_host_user") or "root"
    )
    return {
        "url": tfvars.get("proxmox_api_url", ""),
        "host": tfvars.get("proxmox_host", ""),
        "user": user if "@" in user else f"{user}@pam",
        "password": tfvars.get("proxmox_password", ""),
    }


def _parse_tfstate_outputs(outputs: Dict) -> List[Dict]:
    """Parse VM info from Terraform/OpenTofu outputs."""
    summary = outputs.get("vm_summary")
    if isinstance(summary, dict):
        data = summary.get("value") if "value" in summary else summary
        if isinstance(data, dict):
            items = []
            for name, info in data.items():
                vm_id = info.get("id") or info.get("vm_id")
                if vm_id is None:
                    continue
                items.append(
                    {
                        "id": str(vm_id),
                        "name": name,
                        "node": info.get("node"),
                        "ip": info.get("ip"),
                        "role": info.get("role"),
                    }
                )
            if items:
                return items

    vm_ids = outputs.get("vm_ids")
    if isinstance(vm_ids, dict):
        data = vm_ids.get("value") if "value" in vm_ids else vm_ids
        if isinstance(data, dict):
            return [
                {
                    "id": str(vm_id),
                    "name": name,
                    "node": None,
                    "ip": None,
                    "role": None,
                }
                for name, vm_id in data.items()
                if vm_id is not None
            ]
    return []


def get_tfstate_vm_info() -> List[Dict]:
    """Read the state of the selected workspace to build a VM inventory."""
    data = read_state()
    vms = _parse_tfstate_outputs(data.get("outputs", {}))
    if vms:
        return vms

    resources = data.get("resources", [])
    for res in resources:
        if res.get("type") not in {
            "proxmox_virtual_environment_vm",
            "proxmox_vm_qemu",
        }:
            continue
        for instance in res.get("instances", []):
            attributes = instance.get("attributes", {})
            vm_id = (
                attributes.get("vm_id")
                or attributes.get("vmid")
                or attributes.get("id")
            )
            name = attributes.get("name")
            if vm_id and name:
                vms.append(
                    {
                        "id": str(vm_id),
                        "name": name,
                        "node": attributes.get("node_name")
                        or attributes.get("node")
                        or attributes.get("hostname"),
                        "ip": attributes.get("ip"),
                        "role": None,
                    }
                )
    return vms


def connect_proxmox(creds: Dict) -> ProxmoxAPI | None:
    """Create a proxmoxer client from credentials."""
    if not HAS_PROXMOXER:
        return None

    address = creds["url"] or creds["host"]
    if not address or not creds["password"]:
        return None
    if "//" not in address:
        address = f"//{address}"

    try:
        target = urlsplit(address)
        return ProxmoxAPI(
            target.hostname,
            user=creds["user"],
            password=creds["password"],
            verify_ssl=False,
            port=target.port or 8006,
        )
    except Exception:
        return None


STAGE_DEFINITIONS: Dict[str, List[Dict[str, Any]]] = {
    "deploy": [
        {
            "id": "setup",
            "title": "Initial Setup",
            "description": "Checks tools, terraform.tfvars and SSH keys.",
            "tool": "Setup",
            "tasks": [
                "Check prerequisites",
                "Validate terraform.tfvars",
                "Ensure SSH keys",
            ],
        },
        {
            "id": "terraform",
            "title": "Terraform Deployment",
            "description": "Creates or updates the VMs with OpenTofu.",
            "tool": "Terraform",
            "tasks": [
                "Initialize & validate",
                "Create execution plan",
                "Apply infrastructure",
            ],
        },
        {
            "id": "nat",
            "title": "NAT Rules",
            "description": "Configures port forwarding on the Proxmox host.",
            "tool": "Ansible",
            "tasks": [
                "Build inventories",
                "Configure SSH NAT rules",
                "Configure service NAT rules",
                "Validate NAT connectivity",
                "Summarize port mappings",
            ],
        },
        {
            "id": "vm",
            "title": "VM Preparation",
            "description": "Runs the base VM configuration playbook.",
            "tool": "Ansible",
            "tasks": [
                "Update package cache",
                "Install base packages",
                "Configure firewall",
                "Create system directories",
                "Apply timezone",
                "Reboot if required",
            ],
        },
        {
            "id": "k3s",
            "title": "K3s Installation",
            "description": "Installs the lightweight Kubernetes distribution.",
            "tool": "Ansible",
            "requires_role": "k3s",
            "tasks": [
                "Install K3s binaries",
                "Start K3s service",
                "Verify API server",
                "Fetch kubeconfig",
                "Update kubeconfig endpoint",
                "Set kubeconfig permissions",
            ],
        },
        {
            "id": "docker",
            "title": "Docker Installation",
            "description": "Installs Docker Engine on the nodes.",
            "tool": "Ansible",
            "requires_role": "docker",
            "tasks": [
                "Install prerequisites",
                "Deploy Docker packages",
                "Enable Docker services",
            ],
        },
        {
            "id": "openfaas",
            "title": "OpenFaaS Installation",
            "description": "Deploys OpenFaaS workloads on K3s.",
            "requires_role": "k3s",
            "tool": ["Ansible", "Helm"],
            "tasks": [
                "Install Helm if needed",
                "Add OpenFaaS repo",
                "Install OpenFaaS chart",
                "Wait for gateway pods",
                "Retrieve admin password",
                "Verify OpenFaaS pods",
            ],
        },
    ],
    "destroy": [
        {
            "id": "destroy_nat",
            "title": "Remove NAT Rules",
            "description": "Reverts NAT and port forwarding rules on Proxmox.",
            "tool": "Ansible",
            "tasks": [
                "Load inventories",
                "Remove SSH NAT rules",
                "Remove service NAT rules",
                "Validate removal",
            ],
        },
        {
            "id": "destroy_tf",
            "title": "Terraform Destroy",
            "description": "Destroys all Terraform-managed infrastructure.",
            "tool": "Terraform",
            "tasks": [
                "Select Terraform/OpenTofu",
                "Destroy VM resources",
            ],
        },
    ],
}
DEFAULT_MODE = "deploy"

# For each stage with a fixed list of tasks, in the same order as "tasks":
# output that starts the task, output that completes it.
TASK_KEYWORDS: Dict[str, List[Any]] = {
    "setup": [
        (["CHECK PREREQUISITES"], ["All requirements are satisfied"]),
        (["FILE VALIDATION TERRAFORM.TFVARS"], []),
        (["SSH CONFIGURATION"], []),
    ],
    "terraform": [
        (["Initializing", "Validating config"], ["✓ Configuration valid"]),
        (["Planning deployment"], ["✓ Plan created", "✓ No changes needed"]),
        (["Creating VM with"], ["✓ Infrastructure created successfully"]),
    ],
    "destroy_tf": [
        ([], ["Using Terraform", "Using OpenTofu"]),
        (["Performing"], ["Destroy complete!"]),
    ],
}

HEADER_STAGE_MAP = {
    "INITIAL SETUP AND VALIDATION": "setup",
    "TERRAFORM DEPLOYMENT": "terraform",
}

ANSIBLE_STAGE_KEYWORDS = {
    "NAT configuration": "nat",
    "VM configuration": "vm",
    "K3s installation": "k3s",
    "Docker installation": "docker",
    "OpenFaaS installation": "openfaas",
    "NAT rule removal": "destroy_nat",
}


class DeploymentRunner:
    """Background runner that executes deploy.py and tracks stage progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.running = False
        self.logs: Deque[str] = deque(maxlen=200)
        self.stage_state: List[Dict] = []
        self.current_stage: str | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.return_code: int | None = None
        self.mode = DEFAULT_MODE
        self._stage_lookup: Dict[str, int] = {}
        self.role_usage = determine_vm_role_usage()
        self._reset_state()

    def start(self, mode: str = DEFAULT_MODE) -> bool:
        """Start a new deployment run if one is not already active."""
        with self._lock:
            if self.running:
                return False

            if mode not in STAGE_DEFINITIONS:
                mode = DEFAULT_MODE
            self.mode = mode
            self.role_usage = determine_vm_role_usage()
            self._reset_state()
            self.running = True
            self.started_at = time.time()
            self._thread = threading.Thread(
                target=self._run_deploy, name="deploy-runner", daemon=True
            )
            self._thread.start()
            return True

    def status_snapshot(self) -> Dict:
        """Return a copy of the current status for API responses."""
        with self._lock:
            return {
                "running": self.running,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "return_code": self.return_code,
                "mode": self.mode,
                "stages": copy.deepcopy(self.stage_state),
                "logs": list(self.logs),
            }

    # Internal helpers -----------------------------------------------------
    def _reset_state(self) -> None:
        self.stage_state = []
        definitions = STAGE_DEFINITIONS.get(self.mode, [])
        for stage in definitions:
            required_role = stage.get("requires_role")
            if required_role and not self.role_usage.get(required_role, False):
                continue
            stage_entry = {
                "id": stage["id"],
                "title": stage["title"],
                "description": stage["description"],
                "tool": stage.get("tool", "Ansible"),
                "tasks": [
                    {"label": task, "status": "pending"}
                    for task in stage.get("tasks", [])
                ],
                "status": "pending",
                "note": "Waiting to start.",
            }
            stage_entry["base_task_count"] = len(stage_entry["tasks"])
            self.stage_state.append(stage_entry)
        self._stage_lookup = {
            stage["id"]: idx for idx, stage in enumerate(self.stage_state)
        }
        self.logs.clear()
        self.current_stage = None
        self.started_at = None
        self.finished_at = None
        self.return_code = None

    def _append_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)

    def _run_deploy(self) -> None:
        # The mode is always explicit: deploy.config must not be able to turn
        # "Start Deployment" into a destroy. Nobody can answer a prompt here,
        # hence --auto-approve and no stdin.
        cmd = [sys.executable, "-u", str(DEPLOY_SCRIPT), "--auto-approve"]
        cmd.append("--destroy" if self.mode == "destroy" else "--no-destroy")
        return_code = None
        try:
            with subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            ) as process:
                for raw_line in process.stdout or ():
                    line = ANSI_ESCAPE.sub("", raw_line).strip()
                    if line:
                        self._handle_line(line)
            return_code = process.returncode
            if return_code != 0:
                self._append_log(f"deploy.py exited with code {return_code}")
        except Exception as exc:
            self._append_log(f"Unable to run deploy.py: {exc}")
        finally:
            self._finalize_run(return_code)

    def _handle_line(self, line: str) -> None:
        self._append_log(line)
        self._update_stage(line)
        self._record_progress(line)

    def _update_stage(self, line: str) -> None:
        """Start or complete a stage when deploy.py announces it."""
        for header_text, stage_id in HEADER_STAGE_MAP.items():
            if header_text in line:
                self._start_stage(stage_id)
                return

        for label, stage_id in ANSIBLE_STAGE_KEYWORDS.items():
            if f"Running Ansible {label}" in line:
                self._start_stage(stage_id)
                return
            if f"Ansible {label} completed successfully" in line:
                self._complete_stage(stage_id, "completed", "Finished.")
                return
            if f"{label} failed" in line:
                self._complete_stage(
                    stage_id, "failed", "Failed. Check deployment logs."
                )
                return

        if "Using Terraform" in line or "Using OpenTofu" in line:
            self._start_stage("destroy_tf")  # ignored when deploying

    def _start_stage(self, stage_id: str) -> None:
        with self._lock:
            if stage_id not in self._stage_lookup:
                return
            if self.current_stage and self.current_stage != stage_id:
                previous = self.stage_state[
                    self._stage_lookup[self.current_stage]
                ]
                previous["status"] = "completed"
                previous["note"] = "Finished."
                self._mark_tasks(previous, "complete")
            stage = self.stage_state[self._stage_lookup[stage_id]]
            stage["status"] = "running"
            stage["note"] = "In progress..."
            self._mark_tasks(stage, "start")
            self.current_stage = stage_id

    def _complete_stage(self, stage_id: str, status: str, note: str) -> None:
        with self._lock:
            if stage_id not in self._stage_lookup:
                return
            stage = self.stage_state[self._stage_lookup[stage_id]]
            stage["status"] = status
            stage["note"] = note
            if status == "completed":
                self._mark_tasks(stage, "complete")
            elif status == "failed":
                self._mark_tasks(stage, "fail")
            elif status == "skipped":
                self._mark_tasks(stage, "skip")
            if self.current_stage == stage_id:
                self.current_stage = None

    def _finalize_run(self, return_code: int | None) -> None:
        success = return_code == 0
        with self._lock:
            if self.current_stage:
                stage = self.stage_state[
                    self._stage_lookup[self.current_stage]
                ]
                stage["status"] = "completed" if success else "failed"
                stage["note"] = (
                    "Finished." if success else "Deployment stopped."
                )
                self._mark_tasks(stage, "complete" if success else "fail")
                self.current_stage = None

            for stage in self.stage_state:
                if stage["status"] == "pending":
                    stage["status"] = "skipped"
                    stage["note"] = "Not executed in this run."
                    self._mark_tasks(stage, "skip")

            self.running = False
            self.finished_at = time.time()
            self.return_code = return_code

    def _record_progress(self, line: str) -> None:
        """Update the tasks of the running stage from a line of output."""
        with self._lock:
            if not self.current_stage:
                return
            stage = self.stage_state[self._stage_lookup[self.current_stage]]
            keywords = TASK_KEYWORDS.get(stage["id"])
            if keywords:
                self._advance_fixed_tasks(stage, keywords, line)
            else:
                self._advance_ansible_task(stage, line)

    def _advance_ansible_task(self, stage: Dict, line: str) -> None:
        match = ANSIBLE_TASK.search(line)
        if not match:
            return
        tasks = stage["tasks"]
        if stage["base_task_count"]:
            # The predefined tasks are only a preview: show the real ones
            tasks.clear()
            stage["base_task_count"] = 0
        self._finish_running(tasks)
        self._add_running_task(tasks, match.group(1).strip())

    def _advance_fixed_tasks(
        self, stage: Dict, keywords: List[Any], line: str
    ) -> None:
        base_tasks = stage["tasks"][: stage["base_task_count"]]
        for idx, (started, completed) in enumerate(keywords):
            done = any(keyword in line for keyword in completed)
            if done or any(keyword in line for keyword in started):
                self._finish_tasks(base_tasks[: idx + done])
                if not done and base_tasks[idx]["status"] == "pending":
                    base_tasks[idx]["status"] = "running"
                break

        # Resources are handled in parallel: each one ends on its own
        match = RESOURCE_STARTED.match(line)
        if match:
            address, verb = match.groups()
            self._add_running_task(stage["tasks"], f"{verb} {address}")
        match = RESOURCE_DONE.match(line)
        if match:
            self._finish_running(stage["tasks"], suffix=f" {match.group(1)}")

    @staticmethod
    def _add_running_task(tasks: List[Dict], label: str) -> None:
        labels = {task["label"] for task in tasks}
        unique, number = label, 2
        while unique in labels:
            unique, number = f"{label} ({number})", number + 1
        tasks.append({"label": unique, "status": "running"})

    @staticmethod
    def _finish_running(tasks: List[Dict], suffix: str = "") -> None:
        for task in tasks:
            if task["status"] == "running" and task["label"].endswith(suffix):
                task["status"] = "completed"

    @staticmethod
    def _finish_tasks(tasks: List[Dict]) -> None:
        for task in tasks:
            if task["status"] in {"pending", "running"}:
                task["status"] = "completed"

    def _mark_tasks(self, stage: Dict, action: str) -> None:
        tasks = stage.get("tasks", [])
        if not tasks:
            return

        if action == "start":
            for task in tasks:
                if task["status"] == "pending":
                    task["status"] = "running"
                    break
            return

        if action == "complete":
            self._finish_tasks(tasks)
            return

        if action == "fail":
            for task in tasks:
                if task["status"] == "running":
                    task["status"] = "failed"
                elif task["status"] == "pending":
                    task["status"] = "skipped"
            return

        if action == "skip":
            for task in tasks:
                if task["status"] == "pending":
                    task["status"] = "skipped"


runner = DeploymentRunner()

app = Flask(__name__, static_folder="static")


@app.before_request
def reject_cross_site_requests():
    """Block other web sites from triggering a deploy or a destroy.

    Browsers never send a custom header cross-origin without a CORS preflight,
    which this server does not grant.
    """
    if request.method == "POST" and "X-Requested-With" not in request.headers:
        return jsonify({"message": "Missing X-Requested-With header."}), 403
    return None


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/status")
def get_status():
    return jsonify(runner.status_snapshot())


@app.route("/api/run", methods=["POST"])
def run_deploy():
    if not runner.start("deploy"):
        return (
            jsonify(
                {"started": False, "message": "Deployment already running."}
            ),
            409,
        )
    return jsonify({"started": True})


@app.route("/api/destroy", methods=["POST"])
def destroy_infrastructure():
    if not runner.start("destroy"):
        return (
            jsonify(
                {"started": False, "message": "Deployment already running."}
            ),
            409,
        )
    return jsonify({"started": True})


@app.route("/api/vms")
def list_vms():
    """Return the existing VMs, then the ones that are only planned."""
    configured = TFVARS_FILE.exists()
    planned = {vm["name"]: vm for vm in planned_vms()} if configured else {}
    vms = []
    for vm in get_tfstate_vm_info():
        plan = planned.pop(vm["name"], {})
        role = vm["role"] or plan.get("role")
        vms.append({**vm, "role": role, "created": True})
    vms += [{**vm, "created": False} for vm in planned.values()]
    return jsonify(
        {
            "configured": configured,
            "host": parse_proxmox_credentials()["host"],
            "vms": vms,
        }
    )


@app.route("/api/vm-metrics")
def vm_metrics():
    """Return CPU and memory usage for VMs created by OpenTofu."""
    vms = get_tfstate_vm_info()
    if not vms:
        return jsonify({"available": False, "message": "No VMs found."}), 404

    creds = parse_proxmox_credentials()
    client = connect_proxmox(creds)
    if client is None:
        message = (
            "Proxmox client unavailable. "
            "Check proxmoxer installation and credentials in terraform.tfvars."
        )
        return jsonify({"available": False, "message": message}), 503

    try:
        stats = client.cluster.resources.get(type="vm")
    except Exception:
        return (
            jsonify(
                {"available": False, "message": "Unable to reach Proxmox API."}
            ),
            502,
        )

    stats_by_id = {
        str(entry.get("vmid")): entry
        for entry in stats
        if entry.get("vmid") is not None
    }

    enriched = []
    for vm in vms:
        vm_stat = stats_by_id.get(str(vm["id"]))
        if not vm_stat:
            enriched.append(
                {**vm, "cpu_pct": None, "mem": None, "online": False}
            )
            continue

        maxmem = vm_stat.get("maxmem") or 0
        mem = vm_stat.get("mem") or 0
        mem_pct = round(mem / maxmem * 100, 2) if maxmem else 0.0
        cpu_pct = round((vm_stat.get("cpu") or 0) * 100, 2)
        enriched.append(
            {
                **vm,
                "cpu_pct": cpu_pct,
                "mem": {
                    "used_bytes": mem,
                    "total_bytes": maxmem,
                    "used_pct": mem_pct,
                },
                "online": vm_stat.get("status") == "running",
                "node": vm.get("node") or vm_stat.get("node"),
            }
        )

    return jsonify({"available": True, "vms": enriched})


if __name__ == "__main__":
    port = int(os.environ.get("DEPLOY_UI_PORT", "5000"))
    # No authentication: anyone who can reach the UI can destroy the stack.
    host = os.environ.get("DEPLOY_UI_HOST", "127.0.0.1")
    app.run(host=host, port=port, debug=False)
