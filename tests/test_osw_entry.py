"""Offline tests for osw_entry, the shim behind the osw and osw-mcp console
scripts.

osw writes a one-off notice to stderr at import time (see
src/osw/__init__.py), unless OSW_LOG_LEVEL is already in the environment.
osw_entry sets that variable before osw is imported, so the console scripts
stay quiet while a plain `import osw` still gets the notice. Nothing inside
the osw package could do this itself: importing any of its submodules
imports the package first, and the notice would already be written by then.
So this has to be proven with a real subprocess, one for each side of the
comparison, rather than by importing osw in this process.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

NOTICE = "osw logs at INFO"

# Every subprocess below is read with these. text=True alone decodes with the
# locale encoding, which on a German Windows system is cp1252, and the reader
# thread then raises UnicodeDecodeError on the box-drawing bytes rich writes
# into --help output. The exception happens in the thread, so the test still
# passes and only a PytestUnhandledThreadExceptionWarning shows it. Decoding
# as UTF-8 matches what the child actually writes. errors="replace" keeps a
# byte outside UTF-8 from ending a test, which is safe because every
# assertion here searches for ASCII text.
_DECODE = {"text": True, "encoding": "utf-8", "errors": "replace"}


def _console_script(name: str) -> str:
    """Path to a console script installed next to the running interpreter."""
    suffix = ".exe" if os.name == "nt" else ""
    return str(Path(sys.executable).parent / f"{name}{suffix}")


def _env_without_log_level() -> dict:
    """A copy of the environment with OSW_LOG_LEVEL removed, so a subprocess
    starts exactly as an interpreter that never set it would."""
    env = dict(os.environ)
    env.pop("OSW_LOG_LEVEL", None)
    return env


def test_the_osw_console_script_does_not_print_the_import_notice_on_stderr():
    """The shim sets OSW_LOG_LEVEL before osw is imported, so the console
    script stays quiet even though the environment it starts from does not
    set the variable itself."""
    result = subprocess.run(
        [_console_script("osw"), "--help"],
        capture_output=True,
        **_DECODE,
        env=_env_without_log_level(),
    )

    assert result.returncode == 0, result.stderr
    assert not any(NOTICE in line for line in result.stderr.splitlines())


def test_the_osw_console_script_version_flag_prints_only_the_version_line():
    """--version must not carry the import notice either, and nothing else
    on stdout (Change: issue #199)."""
    result = subprocess.run(
        [_console_script("osw"), "--version"],
        capture_output=True,
        **_DECODE,
        env=_env_without_log_level(),
    )

    assert result.returncode == 0, result.stderr
    assert not any(NOTICE in line for line in result.stderr.splitlines())
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("osw ")


def test_importing_osw_directly_still_prints_the_notice_on_stderr():
    """Without the shim, library behaviour is unchanged: the notice is still
    written, proving the console script above is quiet because of osw_entry
    and not because the notice stopped firing altogether."""
    result = subprocess.run(
        [sys.executable, "-c", "import osw"],
        capture_output=True,
        **_DECODE,
        env=_env_without_log_level(),
    )

    assert result.returncode == 0, result.stderr
    assert any(NOTICE in line for line in result.stderr.splitlines())


def test_the_osw_mcp_console_script_stays_quiet_and_leaves_stdout_empty():
    """The second console script needs its own check, because it is the one
    where a stray line is destructive rather than untidy.

    osw-mcp speaks JSON-RPC over stdout. A single non-JSON line there breaks
    the client's parser. The notice goes to stderr today, so the risk is
    about a future change moving it, which is what the stdout assertion
    catches. Dummy credentials are enough: building the server does not
    contact the wiki. Empty stdin gives the transport an immediate EOF, so
    the server serves nothing and exits by itself.
    """
    env = _env_without_log_level()
    # Set explicitly so the run does not depend on the developer's own
    # configuration, and so it can never reach a real wiki.
    env.pop("OSW_ENV_FILE", None)
    env.pop("OSW_CRED_FILEPATH", None)
    env["OSW_DOMAIN"] = "wiki.example.org"
    env["OSW_USERNAME"] = "not-a-real-user"
    env["OSW_PASSWORD"] = "not-a-real-secret"
    env["OSW_READ_ONLY"] = "true"

    result = subprocess.run(
        [_console_script("osw-mcp")],
        input="",
        capture_output=True,
        **_DECODE,
        env=env,
        timeout=180,
    )

    assert result.returncode == 0, result.stderr
    assert not any(NOTICE in line for line in result.stderr.splitlines())
    assert result.stdout.strip() == ""


def test_the_level_the_mcp_shim_sets_is_osws_own_default():
    """osw_entry writes the level name out instead of importing it, so a
    change to osw.DEFAULT_LOG_LEVEL would otherwise leave the osw-mcp shim
    setting a different level than osw would have picked, and silently change
    what the server logs. The server's stderr goes to the MCP client's log
    file, not to the model, so it keeps osw's default."""
    import logging

    import osw
    import osw_entry

    assert logging.getLevelName(osw.DEFAULT_LOG_LEVEL) == osw_entry._DEFAULT_LEVEL


def _run_cli_shim_without_the_app(monkeypatch):
    """Calls osw_entry.cli() with the typer app replaced by a no-op, so only
    the environment setup of the shim runs. The filter cli() installs on the
    oold.model logger is removed again, so later tests see the logger as it was."""
    import logging

    import osw.cli.main
    import osw_entry

    logger = logging.getLogger("oold.model")
    before = list(logger.filters)
    monkeypatch.setattr(osw.cli.main, "app", lambda: None)
    try:
        osw_entry.cli()
    finally:
        logger.filters[:] = before


def test_the_cli_shim_defaults_to_warning(monkeypatch):
    """The osw CLI starts at WARNING, so a successful call does not write
    INFO records such as "Connecting to ..." to stderr (issue #242)."""
    monkeypatch.delenv("OSW_LOG_LEVEL", raising=False)

    _run_cli_shim_without_the_app(monkeypatch)

    assert os.environ["OSW_LOG_LEVEL"] == "WARNING"


def test_the_cli_shim_keeps_a_level_the_caller_set(monkeypatch):
    """OSW_LOG_LEVEL=INFO restores the INFO records for the CLI."""
    monkeypatch.setenv("OSW_LOG_LEVEL", "INFO")

    _run_cli_shim_without_the_app(monkeypatch)

    assert os.environ["OSW_LOG_LEVEL"] == "INFO"


def test_the_helper_does_not_override_an_already_set_log_level(monkeypatch):
    """setdefault is what makes this safe: a value the caller chose on
    purpose must survive, since overriding it would silently change what the
    caller asked osw to log at."""
    monkeypatch.setenv("OSW_LOG_LEVEL", "DEBUG")
    import osw_entry

    osw_entry._suppress_import_notice()

    assert os.environ["OSW_LOG_LEVEL"] == "DEBUG"


# oold writes a WARNING to the oold.model logger whenever a model class or
# controller replaces an earlier registration for the same category. Nothing
# configures that logger, so Python's last-resort handler prints the records
# to stderr. The osw console script hides them unless
# OSW_LOG_MODEL_REGISTRATION asks for them. osw-mcp leaves them alone.
REGISTRATION_MARKERS = (" replaces ", " takes precedence over ")


def _registration_lines(stderr: str) -> list[str]:
    return [
        line
        for line in stderr.splitlines()
        if line.startswith(("Type ", "Controller "))
        and any(marker in line for marker in REGISTRATION_MARKERS)
    ]


def _env_without_registration_flag() -> dict:
    env = _env_without_log_level()
    env.pop("OSW_LOG_MODEL_REGISTRATION", None)
    return env


def test_the_osw_console_script_hides_the_model_registration_messages():
    result = subprocess.run(
        [_console_script("osw"), "--help"],
        capture_output=True,
        **_DECODE,
        env=_env_without_registration_flag(),
    )

    assert result.returncode == 0, result.stderr
    assert _registration_lines(result.stderr) == []


def test_the_osw_mcp_console_script_keeps_the_model_registration_messages():
    """The server's stderr goes to the MCP client's log file, not to the
    model, so the messages cost no context there and stay as they were."""
    result = subprocess.run(
        [_console_script("osw-mcp"), "--version"],
        capture_output=True,
        **_DECODE,
        env=_env_without_registration_flag(),
    )

    assert result.returncode == 0, result.stderr
    assert _registration_lines(result.stderr) != []


def test_the_registration_messages_return_when_the_variable_asks_for_them():
    """The installed model packages register classes for the same categories,
    so loading them always writes at least one of these messages. Without
    that, this test could not tell 'shown' from 'never written'."""
    env = _env_without_registration_flag()
    env["OSW_LOG_MODEL_REGISTRATION"] = "1"
    result = subprocess.run(
        [_console_script("osw"), "--help"],
        capture_output=True,
        **_DECODE,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert _registration_lines(result.stderr) != []


def test_the_filter_drops_only_the_registration_messages(monkeypatch):
    """Other WARNING records of oold.model, such as removed extra attributes,
    must still reach the user."""
    import logging

    import osw_entry

    monkeypatch.delenv("OSW_LOG_MODEL_REGISTRATION", raising=False)
    logger = logging.getLogger("oold.model")
    seen: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    handler = _Collect()
    logger.addHandler(handler)
    before = list(logger.filters)
    try:
        osw_entry._quiet_model_registration()
        logger.warning("Type %s: %s replaces %s", "Category:A", "x.B", "y.B")
        logger.warning(
            "Controller %s: %s takes precedence over %s", "Category:A", "x.C", "y.C"
        )
        logger.warning("Removed extra attributes: %s", ["z"])
        logger.error("Type %s: something else failed", "Category:A")
    finally:
        logger.removeHandler(handler)
        logger.filters[:] = before

    assert seen == [
        "Removed extra attributes: ['z']",
        "Type Category:A: something else failed",
    ]


def test_the_filter_is_installed_once_however_often_the_helper_runs(monkeypatch):
    import logging

    import osw_entry

    monkeypatch.delenv("OSW_LOG_MODEL_REGISTRATION", raising=False)
    logger = logging.getLogger("oold.model")
    before = list(logger.filters)
    try:
        osw_entry._quiet_model_registration()
        osw_entry._quiet_model_registration()
        added = [f for f in logger.filters if f not in before]
    finally:
        logger.filters[:] = before

    assert len(added) == 1
