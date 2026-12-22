"""Tests for the compose file. Skipped unless OSW_TEST_DOCKER=1."""

import json
import os
import shutil
import subprocess

import pytest

from .test_image import IMAGE, REPO_ROOT, image  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("OSW_TEST_DOCKER") != "1",
    reason="set OSW_TEST_DOCKER=1 to run the Docker image tests",
)

COMPOSE_FILE = "mcp-server-docker-compose.yaml"


def compose(args, tmp_path, cwd=REPO_ROOT, compose_file=COMPOSE_FILE):
    env = {
        **os.environ,
        "OSW_MCP_DATA_DIR": str(tmp_path / "mcp"),
        "OSW_CLI_DATA_DIR": str(tmp_path / "cli"),
    }
    return subprocess.run(
        ["docker", "compose", "-f", str(compose_file), *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
    )


def test_compose_config_valid(tmp_path):
    r = compose(["config", "--format", "json"], tmp_path)
    assert r.returncode == 0, r.stderr
    services = json.loads(r.stdout)["services"]
    assert {"mcp", "cli"} <= set(services)

    def data_source(name):
        for vol in services[name]["volumes"]:
            if vol["target"] == "/data":
                return vol["source"]
        raise AssertionError(f"no /data volume in {name}")

    assert data_source("mcp") != data_source("cli")
    assert services["mcp"]["image"] == IMAGE
    assert services["cli"]["image"] == IMAGE
    assert services["mcp"]["stdin_open"] is True


def test_compose_cli_runs(image, tmp_path):  # noqa: F811
    r = compose(["run", "--rm", "cli", "osw", "--help"], tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "cli" / "model" / ".seed-version").is_file()
    assert not (tmp_path / "mcp" / "model").exists()


def test_compose_env_file_optional(tmp_path):
    # Compose resolves env_file against the project directory. A copy of the
    # compose file in an empty directory is its own project directory, so the
    # developer's real .env in the repository root is not read.
    project = tmp_path / "project"
    project.mkdir()
    copy = project / COMPOSE_FILE
    shutil.copy(REPO_ROOT / COMPOSE_FILE, copy)
    assert not (project / ".env").exists()
    r = compose(
        ["config", "--format", "json"], tmp_path, cwd=project, compose_file=copy
    )
    assert r.returncode == 0, r.stderr
