"""OpenTofu/Terraform workflow: workspace selection, apply and destroy."""

import sys

from lib.common import (
    PLAN_FILE,
    TERRAFORM_DIR,
    check_command_exists,
    print_error,
    print_header,
    print_status,
    print_warning,
    run_command,
)


def terraform_command():
    """Prefer OpenTofu, fall back to Terraform."""
    return "tofu" if check_command_exists("tofu") else "terraform"


def _tf(*args, **kwargs):
    return run_command(
        [terraform_command(), *args], cwd=TERRAFORM_DIR, **kwargs
    )


def _print_version():
    name = "OpenTofu" if terraform_command() == "tofu" else "Terraform"
    lines = _tf("version", capture_output=True).stdout.splitlines()
    print_status(f"Using {name}: {lines[0] if lines else 'Unknown version'}")


def select_terraform_workspace(workspace, create=True):
    """Select a workspace, creating it if missing and `create` is set."""
    if not workspace:
        return
    print_status(f"Selecting workspace: {workspace}")
    result = _tf("workspace", "select", workspace, check=not create)
    if result.returncode != 0:
        _tf("workspace", "new", workspace)


def run_terraform_workflow(auto_approve=False):
    """Init, validate, plan and apply the infrastructure.

    Exits the program if planning fails or the user declines the plan.
    """
    print_header("WORKFLOW TERRAFORM/OPENTOFU")
    tf_cmd = terraform_command()
    _print_version()

    print_status(f"Initializing {tf_cmd}...")
    _tf("init", "-upgrade")

    print_status("Validating configuration...")
    _tf("validate")
    print_status("✓ Configuration valid")

    print_status("Checking formatting...")
    if _tf("fmt", "-check", "-recursive", check=False).returncode != 0:
        print_warning("Formatting code...")
        _tf("fmt", "-recursive")
    print_status("✓ Code formatted correctly")

    print_status("Planning deployment...")
    plan = _tf("plan", f"-out={PLAN_FILE}", "-detailed-exitcode", check=False)
    if plan.returncode == 0:
        print_status("✓ No changes needed")
        return
    if plan.returncode != 2:  # 2 = success, with changes to apply
        print_error("✗ Error during planning")
        sys.exit(1)
    print_status("✓ Plan created with changes to apply")

    print_header("PLAN SUMMARY")
    _tf("show", PLAN_FILE)

    if not auto_approve:
        answer = input("\nDo you want to proceed with VM creation? (y/N): ")
        if not answer.lower().startswith("y"):
            print_warning("Deployment canceled by user")
            sys.exit(0)

    print_status(f"Creating VM with {tf_cmd}...")
    _tf("apply", PLAN_FILE)  # a saved plan is applied without prompting
    print_status("✓ Infrastructure created successfully!")


def run_terraform_destroy(workspace=None):
    """Destroy everything in the workspace. The caller asks for consent."""
    _print_version()
    # Never create the workspace here: a typo must fail, not "succeed" on an
    # empty state (or worse, fall through to the wrong one).
    select_terraform_workspace(workspace, create=False)
    print_status(f"Performing {terraform_command()} destroy")
    _tf("destroy", "-auto-approve")
