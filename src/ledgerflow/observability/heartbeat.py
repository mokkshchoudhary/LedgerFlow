"""Atomic progress markers for independently supervised background processes."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

COMPONENTS = frozenset({"relay", "worker", "scheduler"})
DEFAULT_MAX_AGE_SECONDS = 30.0


def heartbeat_directory() -> Path:
    selected = os.getenv("LEDGERFLOW_HEARTBEAT_DIR", "").strip()
    return Path(selected) if selected else Path(tempfile.gettempdir())


def heartbeat_path(component: str) -> Path:
    if component not in COMPONENTS:
        raise ValueError("unknown_background_component")
    return heartbeat_directory() / f"ledgerflow-{component}.heartbeat.json"


def record_heartbeat(component: str, *, state: str = "running") -> None:
    """Record a completed loop iteration or an explicitly retried failed iteration."""
    path = heartbeat_path(component)
    record = {
        "component": component,
        "state": state,
        "completed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "completed_epoch": time.time(),
    }
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    # An unwritable marker goes stale and fails the health check. It must not stop the loop.
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)


def inspect_heartbeat(
    component: str, *, max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS
) -> dict[str, Any]:
    if max_age_seconds <= 0:
        raise ValueError("max_age_must_be_positive")
    path = heartbeat_path(component)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        completed = float(record["completed_epoch"])
        state = str(record.get("state", "unknown"))
    except (OSError, ValueError, TypeError, KeyError):
        return {"component": component, "healthy": False, "state": "missing"}
    age = max(0.0, time.time() - completed)
    return {
        "component": component,
        "healthy": age <= max_age_seconds,
        "state": state,
        "age_seconds": round(age, 3),
        "max_age_seconds": max_age_seconds,
        "completed_at": record.get("completed_at"),
    }


if __name__ == "__main__":
    # Container health checks run every few seconds, so they skip the imports of the full CLI.
    raise SystemExit(0 if inspect_heartbeat(sys.argv[1])["healthy"] else 1)
