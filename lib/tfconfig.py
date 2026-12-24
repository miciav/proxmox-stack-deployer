"""Read-only helpers for terraform.tfvars and the OpenTofu/Terraform state.

Stdlib only and free of side effects, so the web UI can import it without
pulling in the logging setup of lib.common.
"""

import json
import re
from pathlib import Path

TERRAFORM_DIR = Path(__file__).resolve().parents[1] / "terraform-opentofu"

_STRING = r'"(?:\\.|[^"\\\n])*"'
_COMMENT = re.compile(rf"{_STRING}|#[^\n]*|//[^\n]*|/\*.*?\*/", re.DOTALL)
_MAP = re.compile(r"^[ \t]*([\w-]+)\s*=\s*\{(.*?)\}", re.DOTALL | re.MULTILINE)
_MAP_ITEM = re.compile(rf'("?)([\w.-]+)\1\s*[=:]\s*({_STRING}|[^\s,}}]+)')
_SCALAR = re.compile(
    rf"^[ \t]*([\w-]+)[ \t]*=[ \t]*({_STRING}|[^\s\[{{]+)", re.MULTILINE
)


def _value(raw):
    if not raw.startswith('"'):
        return raw
    try:
        return json.loads(raw)  # HCL escapes are (almost) JSON escapes
    except ValueError:
        return raw[1:-1]


def parse_tfvars(path):
    """Return the scalars (as str) and flat maps found in a tfvars file.

    A missing file yields an empty dict.
    """
    # ponytail: regex, not HCL: lists and nested maps are not supported.
    # Switch to python-hcl2 if we ever need to read those.
    path = Path(path)
    if not path.is_file():
        return {}
    text = _COMMENT.sub(
        lambda m: m[0] if m[0].startswith('"') else "",
        path.read_text(encoding="utf-8"),
    )
    result = {
        name: {key: _value(val) for _, key, val in _MAP_ITEM.findall(body)}
        for name, body in _MAP.findall(text)
    }
    for name, raw in _SCALAR.findall(_MAP.sub("", text)):
        result[name] = _value(raw)
    return result


def state_file(workspace=None, terraform_dir=TERRAFORM_DIR):
    """Path of the local state for `workspace` (default: the selected one)."""
    terraform_dir = Path(terraform_dir)
    if not workspace:
        selected = terraform_dir / ".terraform" / "environment"
        workspace = selected.read_text().strip() if selected.exists() else ""
    if workspace in ("", "default"):
        return terraform_dir / "terraform.tfstate"
    return (
        terraform_dir / "terraform.tfstate.d" / workspace / "terraform.tfstate"
    )


def read_state(workspace=None, terraform_dir=TERRAFORM_DIR):
    """Return the parsed state, or an empty dict if there is none."""
    path = state_file(workspace, terraform_dir)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
