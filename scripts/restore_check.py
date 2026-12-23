"""Restore a backup into a separate, temporary Compose project and compare everything.

uv run python scripts/restore_check.py --from backups/<time>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import socket
import sys
from pathlib import Path
from typing import Any

from backup import DATABASES, FACTS, FORMAT, compose, query

PREFIX = "ledgerflow-restore-"
OPERATIONS = """SELECT coalesce(json_object_agg({reference},
    json_build_array(merchant_id, kind, amount_minor, currency, status)), '{{}}') FROM operations"""


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def read_backup(folder: Path) -> dict[str, Any]:
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != FORMAT:
        raise ValueError("manifest.json is not a LedgerFlow backup manifest")
    for database in DATABASES:
        name = f"{database}.dump"
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"{name} does not match its checksum")
    return manifest


def compare_operations(project: str) -> dict[str, Any]:
    ours = query("ledgerflow", OPERATIONS.format(reference="provider_reference"), project=project)
    theirs = query("processor", OPERATIONS.format(reference="reference"), project=project)
    known = set(
        query("ledgerflow", "SELECT coalesce(json_agg(id), '[]') FROM merchants", project=project)
    )
    extra = {ref: row for ref, row in theirs.items() if ref not in ours}
    return {
        "compared": len(ours),
        "missing_at_processor": sorted(ours.keys() - theirs.keys()),
        "different": sorted(ref for ref in ours.keys() & theirs.keys() if ours[ref] != theirs[ref]),
        "missing_in_application": sorted(ref for ref, row in extra.items() if row[0] in known),
        # The simulator also serves callers that never used this application.
        "of_other_callers": sum(row[0] not in known for row in extra.values()),
    }


def remove(project: str, env: dict[str, str]) -> None:
    if not project.startswith(PREFIX):
        raise ValueError(f"refusing to remove the Compose project {project}")
    compose("down", "--volumes", "--remove-orphans", project=project, env=env)


def check(folder: Path) -> dict[str, Any]:
    manifest = read_backup(folder)
    project = PREFIX + secrets.token_hex(4)
    env = {**os.environ, "DB_PORT": str(free_port())}
    try:
        compose("up", "-d", "--wait", "db", project=project, env=env)
        for database in DATABASES:
            restore = ("pg_restore", "--exit-on-error", "-U", "postgres", "-d", database)
            dump = (folder / f"{database}.dump").read_bytes()
            compose("exec", "-T", "db", *restore, project=project, stdin=dump)
        # `ledgerflow verify` signs in as the application, so this also proves roles and grants.
        verify = json.loads(
            compose(
                *("run", "--rm", "-T", "--no-deps", "api"),
                *("sh", "-c", "ledgerflow verify --json || true"),
                project=project,
                env=env,
            )
        )
        restored = {name: query(name, sql, project=project) for name, sql in FACTS.items()}
        operations = compare_operations(project)
    finally:
        remove(project, env)
    differences = [
        f"{database}.{fact}"
        for database, facts in manifest["facts"].items()
        for fact, value in facts.items()
        if restored[database][fact] != value
    ]
    unmatched = ("missing_at_processor", "different", "missing_in_application")
    return {
        "ok": verify["ok"] and not differences and not any(operations[name] for name in unmatched),
        "backup": folder.name,
        "verify_ok": verify["ok"],
        "verify_checks": len(verify["checks"]),
        "differences_from_manifest": differences,
        "accounts_compared": len(restored["ledgerflow"]["debit_minus_credit_minor"]),
        "rows": {database: sum(facts["rows"].values()) for database, facts in restored.items()},
        "operations": operations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="folder", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = check(args.folder.resolve())
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
