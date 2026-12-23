"""Backup of the running release and restore into a separate, temporary Compose project."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import backup  # noqa: E402
import restore_check  # noqa: E402


@pytest.fixture(scope="module")
def saved(tmp_path_factory) -> Path:
    return backup.backup(tmp_path_factory.mktemp("backups"), 120)


def running_services() -> set[str]:
    return set(backup.compose("ps", "--services", "--status", "running").decode().split())


def test_round_trip_restores_every_balance_and_operation(saved):
    projects = json.loads(backup.compose("ls", "--all", "--format", "json"))
    report = restore_check.check(saved)

    assert report["ok"], report
    assert report["operations"]["compared"] > 0
    assert report["accounts_compared"] > 0
    assert {"api", "web", "relay", "worker", "scheduler", "processor"} <= running_services()
    after = json.loads(backup.compose("ls", "--all", "--format", "json"))
    assert {row["Name"] for row in after} == {row["Name"] for row in projects}


def test_manifest_holds_no_secret(saved):
    manifest = (saved / "manifest.json").read_text(encoding="utf-8")
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.endswith(("PASSWORD", "SECRET", "TOKEN")) and value:
            assert value not in manifest, name


def test_a_changed_balance_is_reported(saved, tmp_path):
    copy = shutil.copytree(saved, tmp_path / "copy")
    manifest = json.loads((copy / "manifest.json").read_text(encoding="utf-8"))
    balances = manifest["facts"]["ledgerflow"]["debit_minus_credit_minor"]
    balances[next(iter(balances))] += 1
    (copy / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    report = restore_check.check(copy)

    assert not report["ok"]
    assert report["differences_from_manifest"] == ["ledgerflow.debit_minus_credit_minor"]


def test_a_damaged_dump_is_refused_before_anything_starts(tmp_path, monkeypatch):
    for name in ("ledgerflow.dump", "processor.dump"):
        (tmp_path / name).write_bytes(b"damaged")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"format": backup.FORMAT, "sha256": {"ledgerflow.dump": "0" * 64}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(restore_check, "compose", lambda *_, **__: pytest.fail("Compose was used"))
    with pytest.raises(ValueError, match="does not match its checksum"):
        restore_check.check(tmp_path)


def test_open_work_at_the_deadline_saves_nothing_and_restarts_the_release(tmp_path, monkeypatch):
    before = running_services()
    monkeypatch.setattr(backup, "open_work", lambda: {"unfinished_operations": 2})
    with pytest.raises(RuntimeError, match="unfinished_operations"):
        backup.backup(tmp_path, 0)
    assert running_services() == before
    assert list(tmp_path.iterdir()) == []


def test_work_that_arrives_while_the_api_stops_is_waited_for(monkeypatch):
    seen = iter([{}, {"unpublished_events": 1}, {}, {}])
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(backup, "open_work", lambda: next(seen))
    monkeypatch.setattr(backup, "compose", lambda *args, **_: commands.append(args))
    monkeypatch.setattr(backup.time, "sleep", lambda _: None)
    backup.wait_until_quiet(float("inf"))
    assert commands == [("stop", "api"), ("start", "--wait", "api"), ("stop", "api")]


def test_only_a_temporary_project_can_be_removed(monkeypatch):
    monkeypatch.setattr(restore_check, "compose", lambda *_, **__: pytest.fail("Compose was used"))
    with pytest.raises(ValueError, match="refusing"):
        restore_check.remove("ledgerflow", {})
