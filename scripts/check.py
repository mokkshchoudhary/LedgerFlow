"""Run the repository's CI checks locally, one named step at a time."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def executable(name: str) -> str:
    """Resolve platform command shims, including npm's Windows .cmd file."""
    names = [name]
    if os.name == "nt" and name in {"npm", "npx"}:
        names = [f"{name}.cmd", f"{name}.exe", name]
    for candidate in names:
        found = shutil.which(candidate)
        if found:
            return found
    return names[0]


def web_types_drift() -> int:
    npm = executable("npm")
    with tempfile.TemporaryDirectory(prefix="ledgerflow-api-types-") as temp:
        output = Path(temp) / "openapi.d.ts"
        result = subprocess.run(  # noqa: S603 - fixed executable and arguments, no shell or user input
            [
                npm,
                "exec",
                "--",
                "openapi-typescript",
                str(ROOT / "contracts/openapi.json"),
                "-o",
                str(output),
            ],
            cwd=ROOT / "apps/web",
            check=False,
        )
        if result.returncode:
            return result.returncode
        tracked = ROOT / "apps/web/src/lib/openapi.d.ts"
        if not tracked.exists() or tracked.read_bytes() != output.read_bytes():
            print(
                "Generated API types differ from contracts/openapi.json; run npm run api:types.",
                file=sys.stderr,
            )
            return 1
    return 0


STEPS: dict[str, list[str] | None] = {
    "python-lint": ["uv", "run", "ruff", "check", "."],
    "python-format": ["uv", "run", "ruff", "format", "--check", "."],
    "python-types": ["uv", "run", "mypy"],
    "unit": [
        "uv",
        "run",
        "pytest",
        "tests/unit",
        "tests/property",
        "-q",
        "--junitxml=test-results/unit.xml",
    ],
    "integration": [
        "uv",
        "run",
        "pytest",
        "tests/integration",
        "tests/contract",
        "tests/processor_sim",
        "-q",
        "--junitxml=test-results/integration.xml",
    ],
    "release": [
        "uv",
        "run",
        "pytest",
        "tests/release/test_local_release.py",
        "-q",
        "--junitxml=test-results/release.xml",
    ],
    "web-format": ["npm", "run", "format:check"],
    "web-lint": ["npm", "run", "lint"],
    "web-types": ["npm", "run", "typecheck"],
    "web-test": ["npm", "run", "test"],
    "web-build": ["npm", "run", "build"],
    # Screens run against intercepted responses; live needs the Compose stack at LEDGERFLOW_WEB_URL.
    "web-screens": ["npx", "playwright", "test", "--project=screens"],
    "web-live": ["npm", "run", "e2e:live"],
    "web-types-drift": None,
    "compose-config": ["docker", "compose", "config", "--quiet"],
    "scale-benchmark": [
        "uv",
        "run",
        "python",
        "benchmarks/run.py",
        "--profile",
        "scale",
        "--impairment",
        "none",
        "--seed",
        "1042",
        "--workers",
        "8",
        "--out",
        "benchmark-results",
    ],
    "backup-restore": ["uv", "run", "pytest", "tests/release/test_backup_restore.py", "-q"],
}


# These need the running release or a long time, so they run only when named with --only.
ON_REQUEST = {"web-live", "scale-benchmark", "backup-restore"}


def run_step(name: str) -> int:
    command = STEPS[name]
    print(f"\n== {name} ==", flush=True)
    if command is None:
        try:
            return web_types_drift()
        except OSError as exc:
            print(f"Could not run {name}: {exc}", file=sys.stderr)
            return 127
    actual = [executable(command[0]), *command[1:]]
    cwd = ROOT / "apps/web" if name.startswith("web-") else ROOT
    if os.name == "nt" and actual[0].lower().endswith(".cmd"):
        actual = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *actual]
    try:
        if name in {"unit", "integration", "release"}:
            (ROOT / "test-results").mkdir(exist_ok=True)
        if name == "scale-benchmark":
            (ROOT / "benchmark-results").mkdir(exist_ok=True)
        return subprocess.run(  # noqa: S603 - command comes only from the fixed STEPS table
            actual, cwd=cwd, check=False
        ).returncode
    except OSError as exc:
        print(f"Could not run {name}: {exc}", file=sys.stderr)
        return 127


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print check names and exit")
    parser.add_argument(
        "--only",
        help=f"comma-separated check names; default runs all but {', '.join(sorted(ON_REQUEST))}",
    )
    args = parser.parse_args()
    if args.list:
        print("\n".join(STEPS))
        return 0
    selected = (
        [name for name in STEPS if name not in ON_REQUEST]
        if args.only is None
        else [part.strip() for part in args.only.split(",")]
    )
    unknown = [name for name in selected if name not in STEPS]
    if unknown or not selected:
        parser.error(f"unknown or empty step selection: {', '.join(unknown) or args.only}")
    results = [(name, run_step(name)) for name in selected]
    width = max(map(len, (name for name, _ in results)))
    print("\nSummary")
    print(f"{'STEP':<{width}}  RESULT")
    for name, code in results:
        print(f"{name:<{width}}  {'PASS' if code == 0 else f'FAIL ({code})'}")
    return int(any(code != 0 for _, code in results))


if __name__ == "__main__":
    raise SystemExit(main())
