"""Shared paths, logging and command helpers for the deployment scripts."""

import atexit
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from lib.tfconfig import TERRAFORM_DIR

BASE_DIR = Path(__file__).resolve().parents[1]
PLAN_FILE = "tfplan"
SSH_KEY_PATH = Path.home() / ".ssh" / "id_rsa"
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"

LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / f"deployment_{datetime.now():%Y%m%d_%H%M%S}.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if DEBUG else logging.INFO)

# ANSI color codes for output formatting
RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
BLUE = "\033[0;34m"
PURPLE = "\033[0;35m"
CYAN = "\033[0;36m"
NC = "\033[0m"


def print_status(message):
    """Print an informational status message."""
    logger.info(f"{GREEN}[INFO]{NC} {message}")


def print_warning(message):
    """Print a warning message."""
    logger.warning(f"{YELLOW}[WARNING]{NC} {message}")


def print_error(message):
    """Print an error message."""
    logger.error(f"{RED}[ERROR]{NC} {message}")


def print_header(message):
    """Print a section header."""
    logger.info(f"{BLUE}=== {message} ==={NC}")


def print_ansible(message):
    """Print an Ansible-related message."""
    logger.info(f"{CYAN}[ANSIBLE]{NC} {message}")


def print_debug(message):
    """Print a debug message (only visible with DEBUG=true)."""
    logger.debug(f"{PURPLE}[DEBUG]{NC} {message}")


def check_command_exists(command):
    """Check if a command exists in the system PATH."""
    return shutil.which(command) is not None


def run_command(command, check=True, capture_output=False, cwd=None):
    """Run `command` (a list of arguments, no shell involved).

    Raises subprocess.CalledProcessError on failure unless check is False.
    """
    print_debug(f"Executing: {' '.join(map(str, command))}")
    return subprocess.run(
        command, check=check, capture_output=capture_output, text=True, cwd=cwd
    )


@atexit.register
def cleanup():
    """Remove the plan file (it embeds credentials) and show the log path."""
    try:
        (TERRAFORM_DIR / PLAN_FILE).unlink()
    except FileNotFoundError:
        pass
    print_status(f"Log saved to: {LOG_FILE}")
