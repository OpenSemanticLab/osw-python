"""Tests for the Docker image. Skipped unless OSW_TEST_DOCKER=1."""

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("OSW_TEST_DOCKER") != "1",
    reason="set OSW_TEST_DOCKER=1 to run the Docker image tests",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE = "osw:local"
ENTITY_LINK_DIR = "/opt/venv/lib/python3.12/site-packages/osw/model"
MCP_INIT = (
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
    '{"protocolVersion":"2025-06-18","capabilities":{},'
    '"clientInfo":{"name":"test","version":"0"}}}'
)


@pytest.fixture(scope="session")
def image(tmp_path_factory):
    log = tmp_path_factory.mktemp("docker-build") / "build.log"
    with open(log, "w", encoding="utf-8") as f:
        result = subprocess.run(
            ["docker", "build", "-t", IMAGE, "."],
            cwd=REPO_ROOT,
            stdout=f,
            stderr=subprocess.STDOUT,
        )
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    tail = chr(10).join(lines[-40:])
    assert result.returncode == 0, f"docker build failed ({log}):{chr(10)}{tail}"
    return IMAGE


def run(args, data_dir=None, stdin=None, extra=(), timeout=120):
    cmd = ["docker", "run", "--rm"]
    if data_dir is not None:
        cmd += ["-v", f"{data_dir}:/data"]
    cmd += [*extra, IMAGE, *args]
    return subprocess.run(
        cmd, text=True, capture_output=True, input=stdin, timeout=timeout
    )


def test_build_succeeds(image):
    assert image == IMAGE


def test_cli_and_server_start(image):
    assert run(["osw", "--help"]).returncode == 0
    assert run(["osw-mcp", "--version"]).returncode == 0


def test_first_start_creates_layout(image, tmp_path):
    assert run(["true"], data_dir=tmp_path).returncode == 0
    for name in (
        "model/__init__.py",
        "model/entity.py",
        "model/page_package.py",
        "model/.seed-version",
    ):
        assert (tmp_path / name).is_file(), name
    for name in ("downloads", "files", "work", "state"):
        assert (tmp_path / name).is_dir(), name
    key = run(["cat", "/opt/osw/seed-key"]).stdout.strip()
    assert key
    assert (tmp_path / "model/.seed-version").read_text().strip() == key


def test_import_model_with_mount(image, tmp_path):
    r = run(["python", "-c", "import osw.model.entity"], data_dir=tmp_path)
    assert r.returncode == 0, r.stderr


def test_second_start_keeps_entity(image, tmp_path):
    assert run(["true"], data_dir=tmp_path).returncode == 0
    entity = tmp_path / "model/entity.py"
    with open(entity, "a", encoding="utf-8", newline="\n") as f:
        f.write("\n# marker\n")
    assert run(["true"], data_dir=tmp_path).returncode == 0
    assert entity.read_text(encoding="utf-8").rstrip().endswith("# marker")


def test_seed_key_change_reseeds(image, tmp_path):
    assert run(["true"], data_dir=tmp_path).returncode == 0
    entity = tmp_path / "model/entity.py"
    with open(entity, "a", encoding="utf-8", newline="\n") as f:
        f.write("\n# marker\n")
    (tmp_path / "model/.seed-version").write_text("old")
    assert run(["true"], data_dir=tmp_path).returncode == 0
    assert "# marker" not in entity.read_text(encoding="utf-8")
    key = run(["cat", "/opt/osw/seed-key"]).stdout.strip()
    assert (tmp_path / "model/.seed-version").read_text().strip() == key


def test_seed_keeps_generated_json(image, tmp_path):
    (tmp_path / "model").mkdir()
    item = tmp_path / "model/Item.json"
    item.write_text("{}")
    assert run(["true"], data_dir=tmp_path).returncode == 0
    assert "{}" in item.read_text()
    assert (tmp_path / "model/entity.py").is_file()


def test_runs_as_uid_1000(image):
    assert run(["id", "-u"]).stdout.strip() == "1000"


def test_model_dir_writes_reach_host(image, tmp_path):
    code = (
        "import os, osw.core as c; d = c.get_model_dir_path(); print(d); "
        "open(os.path.join(d, 'probe.json'), 'w').write('{}')"
    )
    r = run(["python", "-c", code], data_dir=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0] == ENTITY_LINK_DIR
    assert (tmp_path / "model/probe.json").is_file()


def test_runs_without_volume(image):
    r = run(["python", "-c", "import osw.model.entity"])
    assert r.returncode == 0, r.stderr


def test_unwritable_data_fails_clearly(image):
    r = run(["true"], extra=["--user", "12345:12345"])
    assert r.returncode != 0
    assert "12345" in r.stderr
    assert "not writable" in r.stderr
    assert "user:" in r.stderr


def test_cli_args_pass_through(image):
    r = run(["python", "-c", "import sys; print(sys.argv[1])", "a b"])
    assert r.stdout.strip() == "a b"


def test_env_defaults(image):
    r = run(["sh", "-c", "echo $OSW_DOWNLOAD_DIR $OSW_STATE_DIR $PWD"])
    assert r.stdout.strip() == "/data/downloads /data/state /data/work"


def test_entrypoint_has_lf_endings(image):
    r = run([
        "sh",
        "-c",
        "grep -c $(printf '\r') /usr/local/bin/osw-entrypoint || true",
    ])
    assert r.stdout.strip() == "0"


def test_mcp_initialize(image):
    r = run(
        [],
        stdin=MCP_INIT + "\n",
        extra=[
            "-i",
            "-e",
            "OSW_DOMAIN=example.invalid",
            "-e",
            "OSW_USERNAME=x",
            "-e",
            "OSW_PASSWORD=y",
        ],
        timeout=60,
    )
    found = False
    for line in r.stdout.splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("id") == 1 and "serverInfo" in msg.get("result", {}):
            found = True
    assert found, (r.stdout, r.stderr)


def test_dependencies_match_lock(image):
    # tomllib is in the standard library from Python 3.11 on. A module-level
    # import breaks test collection on Python 3.10.
    import tomllib

    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = {
        p["name"]: p["version"]
        for p in lock["package"]
        if p["name"] in ("pydantic", "pydantic-core", "mcp")
    }
    assert set(locked) == {"pydantic", "pydantic-core", "mcp"}
    code = (
        "import importlib.metadata as m; "
        "[print(n, m.version(n)) for n in ('pydantic', 'pydantic-core', 'mcp')]"
    )
    r = run(["python", "-c", code])
    assert r.returncode == 0, r.stderr
    installed = dict(line.split() for line in r.stdout.splitlines())
    assert installed == locked


def test_import_without_entrypoint(image):
    r = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "python",
            IMAGE,
            "-c",
            "import osw.model.entity, osw.core",
        ],
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr


def test_missing_seed_file_is_restored(image, tmp_path):
    assert run(["true"], data_dir=tmp_path).returncode == 0
    entity = tmp_path / "model/entity.py"
    entity.unlink()
    r = run(["python", "-c", "import osw.model.entity"], data_dir=tmp_path)
    assert r.returncode == 0, r.stderr
    assert entity.is_file()
