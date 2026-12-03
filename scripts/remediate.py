#!/usr/bin/env python3
"""Run local Python remediation for nasa-mcp.

Install nasa-mcp and Pylint in the Python environment running this script
(`python -m pip install -e . pylint`). Install Pyright on PATH or in that
environment. Ruff is optional and enables automatic fixes and formatting.

A clean checkout lets the runner stage fixes under src/nasa_mcp for review.
Use --check to run Pylint and Pyright without changes, or --allow-dirty to
apply fixes to a dirty checkout and leave them unstaged.
"""

import argparse
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from importlib.util import find_spec
from pathlib import Path

SOURCE_DIR = "src/nasa_mcp"
PYTHON_TARGETS = (SOURCE_DIR, "scripts/remediate.py")
SUPPRESSION = re.compile(
    r"#\s*(?:pylint\s*:\s*disable\b|(?:pyright|type)\s*:\s*ignore\b"
    r"|(?:ruff\s*:\s*)?noqa\b)",
    re.IGNORECASE,
)


def _git(cwd: Path, *args: str) -> str:
    """Return Git output and raise if the command fails."""
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return result.stdout


def _tool_command(name: str) -> list[str]:
    """Resolve a local tool from the Python environment or PATH."""
    if find_spec(name) is not None:
        return [sys.executable, "-m", name]
    executable = shutil.which(name)
    return [executable] if executable else []


def _run(cwd: Path, command: list[str], label: str) -> int:
    """Show tool output and return its exit status."""
    print(f"Running {label}...", flush=True)
    return subprocess.run(command, cwd=cwd, check=False).returncode


def _fix_sources(repo_root: Path, ruff: list[str]) -> int:
    """Apply Ruff's safe fixes and format the nasa-mcp package."""
    status = _run(
        repo_root,
        [*ruff, "check", "--fix", "--no-unsafe-fixes", SOURCE_DIR],
        "Ruff fixes",
    )
    if status not in (0, 1):
        return 2
    if _run(repo_root, [*ruff, "format", SOURCE_DIR], "Ruff formatter"):
        return 2
    return status


def _check_sources(repo_root: Path, pyright: list[str]) -> int:
    """Run both checks, distinguishing diagnostics from command failures."""
    pylint_status = _run(
        repo_root,
        [sys.executable, "-m", "pylint", "--persistent=no", *PYTHON_TARGETS],
        "Pylint",
    )
    pyright_status = _run(
        repo_root,
        [*pyright, "--pythonpath", sys.executable, *PYTHON_TARGETS],
        "Pyright",
    )

    # Pylint uses the low five status bits for diagnostics and 32 for usage errors.
    if not 0 <= pylint_status < 32 or pyright_status not in (0, 1):
        return 2
    return int(bool(pylint_status or pyright_status))


def _stage_fixes(repo_root: Path) -> None:
    """Stage package edits from a clean checkout after checking added lines."""
    diff = _git(
        repo_root,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--unified=0",
        "--",
        SOURCE_DIR,
    )
    if not diff:
        return
    if any(
        line.startswith("+")
        and not line.startswith("+++ ")
        and SUPPRESSION.search(line)
        for line in diff.splitlines()
    ):
        raise RuntimeError("The fixes added a lint suppression. Review git diff.")
    _git(repo_root, "add", "-u", "--", SOURCE_DIR)
    print("Review staged fixes with git diff --staged.")


def _remediate(repo_root: Path, *, check: bool, allow_dirty: bool) -> int:
    """Run the requested passes and stage eligible fixes."""
    dirty = not check and bool(_git(repo_root, "status", "--porcelain"))
    if dirty and not allow_dirty:
        raise RuntimeError(
            "The working tree has changes. Use --check to review diagnostics "
            "or --allow-dirty to apply fixes and leave them unstaged."
        )

    if find_spec("pylint") is None:
        raise RuntimeError("Install Pylint with python -m pip install -e . pylint.")
    pyright = _tool_command("pyright")
    if not pyright:
        raise RuntimeError("Install Pyright with python -m pip install pyright.")

    ruff = [] if check else _tool_command("ruff")
    fix_status = 0
    if ruff:
        fix_status = _fix_sources(repo_root, ruff)
    elif not check:
        print("Ruff is unavailable. Running Pylint and Pyright.", file=sys.stderr)

    check_status = _check_sources(repo_root, pyright)
    status = max(fix_status, check_status)
    if ruff and dirty:
        print("Ruff fixes are unstaged.")
    elif ruff and status < 2:
        _stage_fixes(repo_root)
    return status


def main(argv: Sequence[str] | None = None) -> int:
    """Run the local nasa-mcp remediation workflow."""
    parser = argparse.ArgumentParser(
        description="Run local nasa-mcp Python remediation."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run Pylint and Pyright without modifying or staging files.",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Apply fixes to a dirty working tree and leave them unstaged.",
    )
    args = parser.parse_args(argv)
    try:
        script_dir = Path(__file__).resolve().parent
        repo_root = Path(_git(script_dir, "rev-parse", "--show-toplevel").strip())
        return _remediate(repo_root, check=args.check, allow_dirty=args.allow_dirty)
    except subprocess.CalledProcessError as exc:
        print(f"Git failed: {exc.stderr.strip()}", file=sys.stderr)
    except (OSError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
