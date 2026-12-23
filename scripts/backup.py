"""Save both databases of the running release at a moment when no work is open.

uv run python scripts/backup.py --out backups
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "ledgerflow"
DATABASES = ("ledgerflow", "processor")
FORMAT = "ledgerflow-backup-v1"

ROW_COUNTS = """(SELECT json_object_agg(tablename, (xpath('/row/n/text()', query_to_xml(
    format('SELECT count(*) AS n FROM public.%I', tablename), false, true, '')))[1]::text::bigint)
  FROM pg_tables WHERE schemaname = 'public')"""
FACTS = {
    "ledgerflow": f"""SELECT json_build_object(
      'revision', (SELECT version_num FROM alembic_version),
      'rows', {ROW_COUNTS},
      'debit_minus_credit_minor', (SELECT coalesce(json_object_agg(account, balance), '{{}}') FROM (
        SELECT a.merchant_id || ' ' || a.code AS account,
          sum(CASE p.side WHEN 'debit' THEN p.amount_minor ELSE -p.amount_minor END) AS balance
        FROM accounts a JOIN postings p ON p.account_id = a.id GROUP BY 1) balances))""",  # noqa: S608 - constant text
    "processor": f"""SELECT json_build_object(
      'revision', (SELECT version_num FROM alembic_version),
      'rows', {ROW_COUNTS})""",  # noqa: S608 - constant text
}
OPEN_WORK = {
    "ledgerflow": """SELECT json_build_object(
      'unpublished_events', (SELECT count(*) FROM outbox_events WHERE published_at IS NULL),
      'unfinished_operations', (SELECT count(*) FROM operations
        WHERE status NOT IN ('succeeded', 'failed')))""",
    "processor": """SELECT json_build_object(
      'undelivered_callbacks', (SELECT count(*) FROM callback_events WHERE state = 'queued'))""",
}


def compose(
    *args: str,
    project: str = PROJECT,
    stdin: bytes | None = None,
    env: dict[str, str] | None = None,
) -> bytes:
    result = subprocess.run(  # noqa: S603 - fixed program, no shell
        ["docker", "compose", "-p", project, *args],  # noqa: S607
        cwd=ROOT,
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True,
        env=env,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[-800:]
        raise RuntimeError(f"docker compose {args[0]} failed: {detail}")
    return result.stdout


def query(database: str, sql: str, *, project: str = PROJECT) -> Any:
    # The superuser signs in through the container's local socket, so no password is passed.
    psql = ("psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database)
    return json.loads(compose("exec", "-T", "db", *psql, "-c", sql, project=project))


def open_work() -> dict[str, int]:
    counts: dict[str, int] = {}
    for database, sql in OPEN_WORK.items():
        counts.update(query(database, sql))
    return {name: count for name, count in counts.items() if count}


def wait_until_quiet(deadline: float) -> None:
    """Stop the API at a moment with no open work.

    The API must run while work finishes, because it receives the callbacks. A new order can
    arrive just before it stops, so look again afterwards.
    """
    while True:
        left = open_work()
        if not left:
            compose("stop", "api")
            left = open_work()
            if not left:
                return
            compose("start", "--wait", "api")
        if time.monotonic() > deadline:
            raise RuntimeError(f"work was still open at the deadline: {json.dumps(left)}")
        time.sleep(1)


def save(folder: Path) -> None:
    folder.mkdir(parents=True)
    checksums = {}
    for database in DATABASES:
        dump = compose("exec", "-T", "db", "pg_dump", "-Fc", "-U", "postgres", "-d", database)
        (folder / f"{database}.dump").write_bytes(dump)
        checksums[f"{database}.dump"] = hashlib.sha256(dump).hexdigest()
    manifest = {
        "format": FORMAT,
        "created_at": datetime.now(UTC).isoformat(),
        "postgres": compose("exec", "-T", "db", "postgres", "--version").decode().strip(),
        "sha256": checksums,
        "facts": {database: query(database, sql) for database, sql in FACTS.items()},
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def backup(out: Path, wait_seconds: float) -> Path:
    running = compose("ps", "--services", "--status", "running").decode().split()
    if "db" not in running:
        raise RuntimeError("the release is not running; start it with: docker compose up -d --wait")
    writers = [name for name in running if name not in {"db", "rabbitmq"}]
    folder = out.resolve() / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        if "web" in running:
            compose("stop", "web")
        wait_until_quiet(time.monotonic() + wait_seconds)
        # Nothing may write between the two dumps, so the background services stop as well.
        compose("stop", *writers)
        save(folder)
    finally:
        compose("start", "--wait", *writers)
    return folder


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("backups"))
    parser.add_argument("--wait-seconds", type=float, default=120, help="time for open work to end")
    args = parser.parse_args()
    try:
        folder = backup(args.out, args.wait_seconds)
    except (RuntimeError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, "backup": str(folder)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
