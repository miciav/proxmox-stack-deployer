#!/usr/bin/env python3
"""Run the test suite and the code quality checks."""

import argparse
import subprocess
import sys

SOURCES = ["deploy.py", "lib", "webapp", "run_tests.py"]
SOURCES += ["test_deploy.py", "test_webapp.py"]
TESTS = [["pytest", "-v"]]
COVERAGE = [
    ["pytest", "-v", "--cov=deploy", "--cov=lib", "--cov=webapp"]
    + ["--cov-report=html", "--cov-report=term-missing"]
]
LINT = [
    ["black", "--check", *SOURCES],
    ["flake8", *SOURCES],
    ["mypy", "deploy.py", "webapp/app.py"],
]


def run(module_args):
    """Run a Python module; a tool that is not installed is a failure."""
    print(f"\n=== {' '.join(module_args)} ===", flush=True)
    return subprocess.run([sys.executable, "-m", *module_args]).returncode == 0


def main():
    """Parse the options and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for option, commands, help_text in (
        ("--coverage", COVERAGE, "Run the tests with a coverage report"),
        ("--lint", LINT, "Run the code quality checks only"),
        ("--all", TESTS + LINT, "Run the tests and the quality checks"),
    ):
        group.add_argument(
            option,
            dest="commands",
            action="store_const",
            const=commands,
            help=help_text,
        )
    commands = parser.parse_args().commands or TESTS
    results = [run(command) for command in commands]
    print("\n✅ All good" if all(results) else "\n❌ Some checks failed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
