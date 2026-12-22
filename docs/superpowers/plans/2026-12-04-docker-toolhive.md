# Docker image for osw CLI and MCP server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Docker image that runs `osw-mcp` by default and the `osw` CLI on request, with all osw files in a bind-mounted host folder per container, usable from Docker Compose and from ToolHive.

**Architecture:** A multi-stage `Dockerfile` installs `.[mcp]` into `/opt/venv` and replaces `<site-packages>/osw/model` with a symbolic link to `/data/model`. A POSIX `sh` entrypoint prepares `/data` and seeds the model directory from `/opt/osw/model-seed` when the seed key changes, then `exec`s the command. A Compose file with a specific name gives the `mcp` and `cli` services separate folders.

**Tech Stack:** Docker (Desktop 29 on Windows), `python:3.12-slim`, uv, POSIX sh, pytest (subprocess calls to the `docker` CLI).

**Spec:** `docs/superpowers/specs/2026-12-04-docker-toolhive-design.md`

## Global Constraints

- Python in the image: 3.12 (`requires-python = ">=3.10,<3.14"`, `pyproject.toml:8`).
- No change to osw Python code under `src/`.
- No credentials in the image, in `.dockerignore`-passed context, or in committed files.
- Image user: UID 1000, owns `/data`. `WORKDIR /data/work`.
- Image env defaults: `OSW_DOWNLOAD_DIR=/data/downloads`, `OSW_STATE_DIR=/data/state`.
- `ENTRYPOINT ["osw-entrypoint"]`, `CMD ["osw-mcp"]`. Entrypoint installed at `/usr/local/bin/osw-entrypoint`.
- Seed files: `__init__.py`, `entity.py`, `page_package.py` from `src/osw/model`. Seed key: SHA-256 over the three files, computed at build time, stored at `/opt/osw/seed-key`, written to `/data/model/.seed-version`.
- Compose file name: `mcp-server-docker-compose.yaml`. Every documented command passes `-f mcp-server-docker-compose.yaml`.
- Compose volumes: `${OSW_MCP_DATA_DIR:-./osw-data/mcp}:/data` (service `mcp`), `${OSW_CLI_DATA_DIR:-./osw-data/cli}:/data` (service `cli`).
- No permission profile file. No registry entry. No image publishing.
- Target host: Windows with Docker Desktop. The entrypoint must have LF line endings in the image even when the checkout uses CRLF.
- Docs and comments: no em or en dashes.

## Review Focus

1. Entrypoint with CRLF line endings after a Windows checkout: the container must still start. Pinned by the `\r` strip in the Dockerfile and the Task 1 test `test_entrypoint_has_lf_endings`. The `.gitattributes` rule only keeps the repository file in LF; the test does not depend on it.
2. A host folder that already has `model/` with generated `*.json` files but no `.seed-version`: seeding must add the seed files and keep the JSON files. Test `test_seed_keeps_generated_json` in Task 1.
3. No volume mounted: the image must still run (`/data` exists in the image). Test `test_runs_without_volume` in Task 1.
4. `/data` not writable for the container user: the entrypoint must exit non-zero with a message that names the UID. Test `test_unwritable_data_fails_clearly` in Task 1.
5. CLI arguments with spaces passed through the entrypoint unchanged (`exec "$@"`). Test `test_cli_args_pass_through` in Task 1.

---

### Task 1: Image, entrypoint and image tests

**Files:**
- Create: `Dockerfile`
- Create: `.dockerignore`
- Create: `docker/entrypoint.sh`
- Create: `.gitattributes`
- Create: `tests/docker/__init__.py` (empty), `tests/docker/test_image.py`

**Interfaces:**
- Consumes: nothing.
- Produces: image tag `osw:local` built with `docker build -t osw:local .`; entrypoint behavior described below; test helper fixture `image` (session scope) and helper `run(args: list[str], data_dir: Path | None = None, stdin: str | None = None, extra: list[str] = ()) -> subprocess.CompletedProcess` in `tests/docker/test_image.py`, reused by Task 2 tests by import.

Test gating: every test in `tests/docker/` is skipped unless the environment variable `OSW_TEST_DOCKER=1` is set (module-level `pytestmark = pytest.mark.skipif(...)`). The default `pytest` run in CI therefore skips them. The session fixture `image` runs `docker build -t osw:local .` from the repository root once.

- [ ] **Step 1: Write the failing tests in `tests/docker/test_image.py`**

Each test uses `tmp_path` as the host folder unless stated.

- `test_build_succeeds`: the `image` fixture completes (returncode 0).
- `test_cli_and_server_start`: `run(["osw", "--help"])` and `run(["osw-mcp", "--version"])` both return 0.
- `test_first_start_creates_layout`: `run(["true"], data_dir=tmp_path)` returns 0; then these exist on the host: `model/__init__.py`, `model/entity.py`, `model/page_package.py`, `model/.seed-version`, `downloads/`, `work/`, `state/`. `model/.seed-version` content (stripped) equals the output of `run(["cat", "/opt/osw/seed-key"])` (stripped).
- `test_import_model_with_mount`: `run(["python", "-c", "import osw.model.entity"], data_dir=tmp_path)` returns 0.
- `test_second_start_keeps_entity`: start once, append the line `# marker` to `model/entity.py` on the host, start again; `entity.py` still ends with `# marker`.
- `test_seed_key_change_reseeds`: start once, append `# marker`, write `old` to `model/.seed-version`, start again; `entity.py` no longer contains `# marker` and `.seed-version` equals the image seed key.
- `test_seed_keeps_generated_json`: create `model/Item.json` with `{}` on the host and no `.seed-version`; start; `model/Item.json` still contains `{}` and `model/entity.py` exists.
- `test_runs_as_uid_1000`: `run(["id", "-u"])` stdout stripped equals `1000`.
- `test_model_dir_writes_reach_host`: `run(["python", "-c", "import os, osw.core as c; d = c.get_model_dir_path(); print(d); open(os.path.join(d, 'probe.json'), 'w').write('{}')"], data_dir=tmp_path)` returns 0; stdout first line equals `/opt/venv/lib/python3.12/site-packages/osw/model` (the link path, because `os.path.abspath` does not resolve links, `src/osw/core.py:80-82`); and `tmp_path/model/probe.json` exists on the host. This is the same directory `fetch_schema` writes to (`src/osw/core.py:1158,1163`); a real `fetch_schema` call needs a wiki and stays a manual check.
- `test_runs_without_volume`: `run(["python", "-c", "import osw.model.entity"])` with no `data_dir` returns 0.
- `test_unwritable_data_fails_clearly`: `run(["true"], extra=["--user", "12345:12345"])` with no `data_dir` returns non-zero, and stderr contains `12345` and `not writable`.
- `test_cli_args_pass_through`: `run(["python", "-c", "import sys; print(sys.argv[1])", "a b"])` stdout stripped equals `a b`.
- `test_env_defaults`: `run(["sh", "-c", "echo $OSW_DOWNLOAD_DIR $OSW_STATE_DIR $PWD"])` stdout stripped equals `/data/downloads /data/state /data/work`.
- `test_entrypoint_has_lf_endings`: `run(["sh", "-c", "grep -c $(printf '\\r') /usr/local/bin/osw-entrypoint || true"])` stdout stripped equals `0`.
- `test_mcp_initialize`: `run([], stdin=<one JSON-RPC line>, extra=["-i", "-e", "OSW_DOMAIN=example.invalid", "-e", "OSW_USERNAME=x", "-e", "OSW_PASSWORD=y"])` where the line is an `initialize` request (`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"0"}}}`). Parse each non-empty stdout line as JSON; one object has `id == 1` and a `result` with a `serverInfo` key. This test shows only that stdio framing and the server start work in the container; tool calls need a wiki and stay a manual check. The server logs in lazily (`src/osw/service/context.py`, `osw` built on first access), so dummy credentials are enough. Use a timeout of 60 s; the container ends when stdin closes.

`run` builds: `docker run --rm [ -v <data_dir>:/data ] [*extra] osw:local *args`, with `text=True`, `capture_output=True`, `input=stdin`.

- [ ] **Step 2: Run the tests to verify they fail**

Run (Git Bash): `OSW_TEST_DOCKER=1 uv run pytest tests/docker -o addopts="" -v`
Run (PowerShell): `$env:OSW_TEST_DOCKER='1'; uv run pytest tests/docker -o addopts="" -v`
Expected: FAIL in the `image` fixture (no `Dockerfile`).

`tmp_path` lies under `%LOCALAPPDATA%\Temp` on drive C:, which Docker Desktop with the WSL2 backend shares by default. `test_first_start_creates_layout` therefore also shows that a real Windows bind mount is writable for UID 1000.

- [ ] **Step 3: Create `.gitattributes`**

One rule: `docker/entrypoint.sh text eol=lf`. Also strip `\r` in the Dockerfile when copying the script (`sed -i 's/\r$//'`), because an existing checkout keeps CRLF until it is checked out again.

- [ ] **Step 4: Create `docker/entrypoint.sh`**

POSIX `sh`, `set -eu`. Behavior, in order:
1. If `/data` is not writable (`[ -w /data ]` fails, or `mkdir -p` of the subfolders fails), print to stderr `osw-entrypoint: /data is not writable for UID <id -u>. Make the host folder writable for this UID.` and exit 1.
2. `mkdir -p /data/model /data/downloads /data/work /data/state`.
3. Read the key from `/opt/osw/seed-key`. If `/data/model/.seed-version` is missing or its content differs, copy the three files from `/opt/osw/model-seed/` into `/data/model/` (overwrite), then write the key to `/data/model/.seed-version`. Leave all other files.
4. `exec "$@"`.

- [ ] **Step 5: Create `.dockerignore`**

Exclude: `.git`, `.venv*`, `**/__pycache__`, `.pytest_cache`, `.ruff_cache`, `.env`, `*.env` except `.env.example`, `accounts.pwd.yaml`, `**/accounts.pwd.yaml`, `osw_files/`, `osw-data/`, `site/`, `graphify-out/`, `dist/`, `build/`, `src/osw/model/*.json`, `tests/`, `docs/`.

- [ ] **Step 6: Create `Dockerfile`**

- Builder stage `FROM python:3.12-slim AS builder`: copy uv from `ghcr.io/astral-sh/uv` (pinned tag), `uv venv /opt/venv`, copy the build context to `/src`, `uv pip install --python /opt/venv/bin/python "/src[mcp]"` (non-editable).
- In the builder: copy `/opt/venv/lib/python3.12/site-packages/osw/model/{__init__.py,entity.py,page_package.py}` to `/opt/osw/model-seed/`; write `sha256sum` of the three files (in that fixed order, concatenated output) piped through `sha256sum | cut -d' ' -f1` to `/opt/osw/seed-key`; remove the installed `osw/model` directory and create the symbolic link `osw/model -> /data/model`.
- Runtime stage `FROM python:3.12-slim`: create user `osw` with UID 1000 and GID 1000; copy `/opt/venv` and `/opt/osw`; copy `docker/entrypoint.sh` to `/usr/local/bin/osw-entrypoint`, strip `\r`, `chmod 0755`; create `/data` and `/data/work` owned by 1000:1000.
- `ENV PATH=/opt/venv/bin:$PATH OSW_DOWNLOAD_DIR=/data/downloads OSW_STATE_DIR=/data/state`, `WORKDIR /data/work`, `USER 1000:1000`, `ENTRYPOINT ["osw-entrypoint"]`, `CMD ["osw-mcp"]`.

- [ ] **Step 7: Run the tests to verify they pass**

Run: `OSW_TEST_DOCKER=1 uv run pytest tests/docker -o addopts="" -v` (or the PowerShell form from Step 2)
Expected: all tests in `tests/docker/test_image.py` PASS.

Run: `uv run pytest -q`
Expected: the existing suite passes; `tests/docker` tests show as skipped.

- [ ] **Step 8: Commit**

```bash
git add Dockerfile .dockerignore .gitattributes docker/entrypoint.sh tests/docker
git commit -m "build: add Docker image for osw CLI and MCP server"
```

---

### Task 2: Compose file and environment example

**Files:**
- Create: `mcp-server-docker-compose.yaml`
- Create: `.env.example`
- Modify: `.gitignore` (add `osw-data/`)
- Create: `tests/docker/test_compose.py`

**Interfaces:**
- Consumes: image build from Task 1 (`build: .`, `image: osw:local`), and `run`/`image` helpers from `tests/docker/test_image.py`.
- Produces: services `mcp` and `cli`; variables `OSW_MCP_DATA_DIR`, `OSW_CLI_DATA_DIR`.

- [ ] **Step 1: Write the failing tests in `tests/docker/test_compose.py`**

Same `OSW_TEST_DOCKER=1` gate. Run compose with `cwd` = repository root and env `OSW_MCP_DATA_DIR=<tmp_path>/mcp`, `OSW_CLI_DATA_DIR=<tmp_path>/cli`.

- `test_compose_config_valid`: `docker compose -f mcp-server-docker-compose.yaml config --format json` returns 0. Parsed JSON: services `mcp` and `cli` exist; the `/data` volume source of `mcp` differs from that of `cli`; both use image `osw:local`; `mcp` has `stdin_open: true`.
- `test_compose_cli_runs`: `docker compose -f mcp-server-docker-compose.yaml run --rm cli osw --help` returns 0, and `<tmp_path>/cli/model/.seed-version` exists while `<tmp_path>/mcp/model` does not.
- `test_compose_env_file_optional`: the config command from the first test succeeds when no `.env` file exists next to the compose file (test runs it with a temporary copy of the compose file in `tmp_path` and `--project-directory` set to the repository root, so the real `.env` of the developer is not read).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `OSW_TEST_DOCKER=1 uv run pytest tests/docker/test_compose.py -o addopts="" -v` (PowerShell form as in Task 1)
Expected: FAIL, compose file not found.

- [ ] **Step 3: Create `mcp-server-docker-compose.yaml`**

Shared settings for both services: `build: .`, `image: osw:local`, `env_file: [{path: .env, required: false}]`. Service `mcp`: `stdin_open: true`, volume `${OSW_MCP_DATA_DIR:-./osw-data/mcp}:/data`, default command. Service `cli`: volume `${OSW_CLI_DATA_DIR:-./osw-data/cli}:/data`, no command override. A header comment states the purpose and the `-f` usage, and that each service must keep its own folder.

- [ ] **Step 4: Create `.env.example`**

Lines with comments for `OSW_DOMAIN`, `OSW_USERNAME`, `OSW_PASSWORD`, `OSW_READ_ONLY`, `OSW_MAX_RESULTS`, `OSW_SPARQL_ENDPOINT`, `OSW_MCP_DATA_DIR`, `OSW_CLI_DATA_DIR`. Placeholder values only.

- [ ] **Step 5: Add `osw-data/` to `.gitignore`**

- [ ] **Step 6: Run the tests to verify they pass**

Run: `OSW_TEST_DOCKER=1 uv run pytest tests/docker -o addopts="" -v` (PowerShell form as in Task 1)
Expected: all tests PASS.

- [ ] **Step 7: Commit**

```bash
git add mcp-server-docker-compose.yaml .env.example .gitignore tests/docker/test_compose.py
git commit -m "build: add compose file for the osw MCP server image"
```

---

### Task 3: Documentation

**Files:**
- Create: `docs/tools/docker.md`
- Modify: `docs/tools/index.md:47-53` (table row)
- Modify: `zensical.toml:18-21` (nav entry `{ "Docker" = "tools/docker.md" }` after MCP)

**Interfaces:**
- Consumes: all names from Tasks 1 and 2.
- Produces: nothing for code.

Required content of `docs/tools/docker.md` (wording is the builder's choice, facts are fixed):
- Build: `docker build -t osw:local .`. The build uses the checkout as it is, including uncommitted changes to `src/osw/model/entity.py`.
- Host folder rule: one folder per container, never shared; layout of `/data` (`model/`, `downloads/`, `work/`, `state/`); host path `%USERPROFILE%\osw-data\<name>` maps to `/data`; `<name>` is the ToolHive `--name` or the Compose service.
- Seeding: when it happens (missing or different seed key), what it overwrites (the three files), what it keeps.
- Do not run write operations from two containers on one folder at the same time (`src/osw/core.py:1158-1163` has no lock).
- The CLI searches for `.env` from its working directory upward (`src/osw/cli/main.py:137`, `dotenv.find_dotenv(usecwd=True)` in `src/osw/service/config.py:445`). In the container that is `/data/work`, then `/data`, then `/`. So a `.env` in the host folder root is loaded by the CLI. Do not put a `.env` there: the host folder is readable by the agent, and credentials belong in Compose's `.env` next to the compose file or in the ToolHive secret store. Variables set by Compose or ToolHive win over values from such a file (`override=False`).
- The `mcp` and `cli` Compose services have separate folders and therefore separate model states. This is intended (no shared state between containers). The agent reads the folder of the container whose output it needs.
- A seed key change overwrites `model/entity.py` and drops generated classes; `fetch_schema` regenerates them on the next write operation. Do not edit files in `model/` by hand.
- Compose: all commands with `-f mcp-server-docker-compose.yaml`; `cp .env.example .env`; `run --rm cli osw <args>`; MCP client registration with `docker compose -f ... run --rm -T mcp`; second parallel MCP session needs a different `OSW_MCP_DATA_DIR`.
- Plain Docker: `docker run --rm -v <host>:/data -e ... osw:local osw <args>`.
- ToolHive: `thv secret set`, the `thv run osw:local --name ... -e ... --secret ...,target=OSW_PASSWORD --volume C:\Users\<user>\osw-data\<name>:/data` command from the spec; read-only variant with its own name, folder and `-e OSW_READ_ONLY=true`; no permission profile, so the default `network` profile allows all outbound connections through ToolHive's egress proxy; if `export_entity_jsonld` fails under network isolation, remote JSON-LD context hosts may be blocked.
- Limits: stdio only, one client per container; Windows host tested, Linux needs the host folder owned by UID 1000; the ToolHive steps and the egress proxy are not tested by the test suite.
- Link to `mcp.md` for the tool surface and to `configuration.md` for the variable reference.

- [ ] **Step 1: Write `docs/tools/docker.md`, the index row and the nav entry**

Index row: `| [Docker](docker.md) | Running the CLI and the MCP server in a container, with Compose or ToolHive, and the host folder for generated models and downloads |`.

- [ ] **Step 2: Verify**

Run: `grep -c "[—–]" docs/tools/docker.md` Expected: `0`.
Run: `grep -n "docker.md" docs/tools/index.md zensical.toml` Expected: one hit in each file.
Run: `uv run zensical build` if the docs toolchain is installed (`Makefile` or `pyproject.toml` docs group); Expected: exit 0 without a warning about `tools/docker.md`. If the toolchain is not installed, report that this check was not run.

- [ ] **Step 3: Commit**

```bash
git add docs/tools/docker.md docs/tools/index.md zensical.toml
git commit -m "docs: describe the Docker image, compose file and ToolHive use"
```

---

## Checks outside the test suite (run by the user)

From the spec's acceptance checks 8 and 9. They need real credentials or ToolHive and are not automated:
- Against a real wiki: `osw file download` without `--target-dir` writes to `<host>/work/`; `create_or_update_entity` changes `<host>/model/entity.py`.
- With ToolHive: the documented `thv run` starts the workload, `thv list` shows it running, and `status` and `search_ask` tool calls through the ToolHive proxy succeed.
