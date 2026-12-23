from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _compose(project_dir: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "compose",
            "--project-directory",
            str(project_dir),
            "-f",
            str(ROOT / "compose.yaml"),
            *arguments,
        ],
        cwd=project_dir,
        text=True,
        capture_output=True,
        check=False,
    )


def test_compose_parses_without_env_and_all_published_ports_are_loopback(tmp_path: Path) -> None:
    result = _compose(tmp_path, "config", "--format", "json")
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    for service_name, service in config["services"].items():
        for port in service.get("ports", []):
            assert port.get("host_ip") == "127.0.0.1", (service_name, port)
        if service.get("ports"):
            # Docker silently drops published ports when every network of a service is internal.
            networks = [config["networks"][name] for name in service["networks"]]
            assert any(not network.get("internal") for network in networks), service_name
    for shared in ("data", "messaging"):
        assert shared not in config["services"]["web"]["networks"]


def test_compose_parses_with_setup_generated_env(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "infrastructure/docker/setup.py")],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    parsed = _compose(tmp_path, "config", "--quiet")
    assert parsed.returncode == 0, parsed.stderr


def test_compose_setup_command_runs_before_env_exists(tmp_path: Path) -> None:
    shutil.copy2(ROOT / "compose.yaml", tmp_path / "compose.yaml")
    script_dir = tmp_path / "infrastructure/docker"
    script_dir.mkdir(parents=True)
    shutil.copy2(ROOT / "infrastructure/docker/setup.py", script_dir / "setup.py")
    result = subprocess.run(
        ["docker", "compose", "run", "--rm", "--no-deps", "setup"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / ".env").is_file()
    assert (tmp_path / "secrets").is_dir()
    assert "POSTGRES_PASSWORD=" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_setup_is_idempotent_and_preserves_existing_values(tmp_path: Path) -> None:
    setup = ROOT / "infrastructure/docker/setup.py"
    (tmp_path / ".env").write_text(
        "PROCESSOR_API_TOKEN=keep-this\nCUSTOM_VALUE=untouched\n", encoding="utf-8"
    )
    first = subprocess.run(
        [sys.executable, str(setup)], cwd=tmp_path, capture_output=True, text=True
    )
    assert first.returncode == 0, first.stderr
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "PROCESSOR_API_TOKEN=keep-this\n" in content
    assert "CUSTOM_VALUE=untouched\n" in content
    assert content.count("PROCESSOR_API_TOKEN=") == 1
    assert "secrets" in os.listdir(tmp_path)
    first_content = content
    second = subprocess.run(
        [sys.executable, str(setup)], cwd=tmp_path, capture_output=True, text=True
    )
    assert second.returncode == 0, second.stderr
    assert (tmp_path / ".env").read_text(encoding="utf-8") == first_content
    assert "keep-this" not in first.stdout + second.stdout


def test_compose_has_no_default_credentials_and_limits_owner_secrets() -> None:
    result = _compose(ROOT, "--profile", "utility", "config", "--format", "json")
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert "depends_on" not in services["setup"]
    for name, service in services.items():
        environment = service.get("environment", {})
        assert not any(
            value in {"password", "changeme", "secret"} for value in environment.values()
        )
    app = {"LEDGERFLOW_DB_APP_PASSWORD", "RABBITMQ_PASSWORD"}
    expected = {
        "db": {
            "POSTGRES_PASSWORD",
            "LEDGERFLOW_DB_OWNER_PASSWORD",
            "LEDGERFLOW_DB_APP_PASSWORD",
            "PROCESSOR_DB_OWNER_PASSWORD",
            "PROCESSOR_DB_APP_PASSWORD",
        },
        "app-migrate": {"LEDGERFLOW_DB_OWNER_PASSWORD"},
        "processor-migrate": {"PROCESSOR_DB_OWNER_PASSWORD"},
        "processor": {
            "PROCESSOR_DB_APP_PASSWORD",
            "PROCESSOR_API_TOKEN",
            "PROCESSOR_ADMIN_TOKEN",
            "CALLBACK_SIGNING_SECRET",
        },
        # The admin token is here for the demo lab, which arms simulator faults.
        "api": app | {"PROCESSOR_API_TOKEN", "PROCESSOR_ADMIN_TOKEN", "CALLBACK_SIGNING_SECRET"},
        "relay": app,
        "worker": app | {"PROCESSOR_API_TOKEN"},
        "scheduler": app | {"PROCESSOR_API_TOKEN"},
    }
    names = set().union(*expected.values())
    for name, service in services.items():
        held = names & set(service.get("environment", {}))
        assert held == expected.get(name, set()), name


def test_dockerfiles_use_non_root_runtime_users() -> None:
    python = (ROOT / "infrastructure/docker/python.Dockerfile").read_text(encoding="utf-8")
    web = (ROOT / "infrastructure/docker/web.Dockerfile").read_text(encoding="utf-8")
    assert "USER 10001:10001" in python
    assert "USER 10001:10001" in web
    assert "uv sync --frozen --no-dev" in python
    assert "npm ci" in web


def test_prometheus_rules_validate_with_pinned_promtool() -> None:
    mount = f"{ROOT / 'infrastructure/prometheus'}:/rules:ro"
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/promtool",
            "-v",
            mount,
            "prom/prometheus:v3.7.3",
            "check",
            "rules",
            "/rules/alerts.yml",
        ],
        text=True,
        capture_output=True,
        check=False,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_setup_fills_empty_secrets_from_a_copied_example(tmp_path: Path) -> None:
    shutil.copy2(ROOT / ".env.example", tmp_path / ".env")
    subprocess.run(
        [sys.executable, str(ROOT / "infrastructure/docker/setup.py")],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
    values = [line.split("=", 1) for line in lines if "=" in line and not line.startswith("#")]
    assert all(value for _, value in values), [key for key, value in values if not value]
    assert len({key for key, _ in values}) == len(values)
