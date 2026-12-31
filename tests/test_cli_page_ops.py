"""Tests for the CLI-only page operations: ``osw page copy`` and ``save-package``.

Offline: ``Context.osw_for`` is patched to return a fake connection per domain,
built on the fake sites of ``tests.page_fakes``. The ledgers are real files in
``tmp_path``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

import osw.cli.ops  # noqa: F401  registers the CLI-only operations
from osw.cli.main import app
from osw.service import config, errors
from osw.service.config import Settings
from osw.service.context import Context, Policy
from osw.service.ledger import Ledger
from osw.service.ops import pages
from osw.service.registry import REGISTRY, bind, iter_operations
from tests.page_fakes import (
    CAT1,
    DST,
    FILE,
    ITEM,
    PNG,
    SRC,
    FakeSite,
    fake_read_file_bytes,
    make_ctx,
    make_source,
)

_ENV_VARS = [
    "OSW_DOMAIN",
    "OSL_DOMAIN",
    "OSW_USERNAME",
    "OSL_USERNAME",
    "OSW_PASSWORD",
    "OSL_PASSWORD",
    "OSW_CRED_FILEPATH",
    "OSL_CRED_FILEPATH",
    "OSW_READ_ONLY",
    "OSW_STATE_DIR",
    "OSW_ENV_FILE",
]


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    """Only the settings that ``config.load`` needs; no real .env, no network."""
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("OSW_ENV_FILE", str(empty))
    monkeypatch.setenv("OSW_DOMAIN", SRC)
    monkeypatch.setenv("OSW_USERNAME", "u")
    monkeypatch.setenv("OSW_PASSWORD", "p")
    monkeypatch.setenv("OSW_STATE_DIR", str(tmp_path / "state"))
    config.reset()
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)
    yield
    config.reset()


def _connections(monkeypatch, source, target):
    """Patch ``Context.osw_for`` to serve fake connections by domain."""
    osws = {}
    for domain, site in ((SRC, source), (DST, target)):
        osw_ = MagicMock()
        osw_.site = site
        osws[domain] = osw_
    monkeypatch.setattr(Context, "osw_for", lambda self, domain: osws[domain])
    return osws


def _cli_ctx(tmp_path, **settings):
    """The context ``osw`` builds for a command; no connection of its own."""
    return Context(
        Settings(
            domain=SRC,
            username="u",
            password="p",
            state_dir=str(tmp_path / "state"),
            **settings,
        ),
        Policy(),
        osw=MagicMock(),
    )


def _run_copy(ctx, **kwargs):
    kwargs.setdefault("source", SRC)
    kwargs.setdefault("target", DST)
    return bind(REGISTRY["copy_page"], ctx)([ITEM], **kwargs)


def _ledger_entries(ledger, drop=("first_created_at", "last_modified_at")):
    """Ledger entries without their timestamps (and other ``drop`` keys)."""
    return {
        title: {k: v for k, v in entry.items() if k not in drop}
        for title, entry in ledger.entries()["entries"].items()
    }


def _site_state(site):
    return {
        "log": [e for e in site.log if e[0] in ("upload", "edit")],
        "store": site.store,
        "files": site.files,
    }


@pytest.mark.parametrize("dry_run", [True, False])
def test_cli_copy_matches_import_page(monkeypatch, tmp_path, dry_run):
    # copy: source and target connection, one ledger on the target domain
    source, target = make_source(), FakeSite(DST)
    _connections(monkeypatch, source, target)
    copied = _run_copy(
        _cli_ctx(tmp_path), include_files=True, overwrite=False, dry_run=dry_run
    )

    # export_page on an identical source, import_page on an identical fresh target
    source2, target2 = make_source(), FakeSite(DST)
    other = tmp_path / "other"
    ledger2 = Ledger(domain=DST, state_dir=str(other))
    exported = pages.export_page(make_ctx(source2), [ITEM], include_files=True)
    target_ctx = Context(
        Settings(domain=DST, username="u", password="p", state_dir=str(other)),
        Policy(),
        osw=MagicMock(site=target2),
        ledger=ledger2,
    )
    imported = pages.import_page(
        target_ctx,
        exported["package"],
        exported["sha256"],
        overwrite=False,
        dry_run=dry_run,
    )

    assert copied == imported
    assert copied["dry_run"] is dry_run
    assert _site_state(target) == _site_state(target2)
    ledger = Ledger(domain=DST, state_dir=str(tmp_path / "state"))
    # the records are the same except for the name of the tool
    drop = ("first_created_at", "last_modified_at", "tools")
    assert _ledger_entries(ledger, drop) == _ledger_entries(ledger2, drop)
    for entry in _ledger_entries(ledger).values():
        assert entry["tools"] == ["copy_page"]
    for entry in _ledger_entries(ledger2).values():
        assert entry["tools"] == ["import_page"]
    if dry_run:
        assert _site_state(target)["log"] == [] and _ledger_entries(ledger) == {}
    else:
        # the file is uploaded before the edits, edits carry slots and summary
        kinds = [e[0] for e in target.log if e[0] in ("upload", "edit")]
        assert kinds == ["upload", "edit", "edit"]
        edits = {e[1]: e for e in target.log if e[0] == "edit"}
        assert edits[ITEM][2].startswith("[osw import_page] copied from ")
        assert edits[ITEM][3] == ["jsondata", "jsonschema", "main"]
        assert target.files[FILE] == PNG
        assert set(_ledger_entries(ledger)) == {ITEM, FILE}
    # nothing of this reached the source wiki
    assert _site_state(source) == _site_state(source2)
    assert [e for e in source.log if e[0] in ("upload", "edit", "ledger")] == []


def test_cli_copy_records_on_the_target_ledger_only(monkeypatch, tmp_path):
    source, target = make_source(), FakeSite(DST)
    _connections(monkeypatch, source, target)

    _run_copy(_cli_ctx(tmp_path), include_files=True, dry_run=False)

    state = tmp_path / "state"
    target_ledger = Ledger(domain=DST, state_dir=str(state))
    source_ledger = Ledger(domain=SRC, state_dir=str(state))
    assert target_ledger.path.is_file() and not source_ledger.path.exists()
    entries = _ledger_entries(target_ledger)
    assert set(entries) == {ITEM, FILE}
    assert entries[ITEM]["tools"] == ["copy_page"]
    assert entries[ITEM]["ops"] == ["create"]
    assert entries[ITEM]["slots_written"] == ["main", "jsondata", "jsonschema"]
    assert target_ledger.entries()["domain"] == DST


def test_cli_copy_has_no_size_limit_and_closes_both_connections(monkeypatch, tmp_path):
    source, target = make_source(), FakeSite(DST)
    osws = _connections(monkeypatch, source, target)
    source.store[ITEM]["main"] = "x" * 5000

    result = _run_copy(
        _cli_ctx(tmp_path, max_file_bytes=300), include_files=True, dry_run=False
    )

    assert [p["action"] for p in result["pages"]] == ["create", "create"]
    assert target.files[FILE] == PNG
    assert target.store[ITEM]["main"] == "x" * 5000
    osws[SRC].close_connection.assert_called_once()
    osws[DST].close_connection.assert_called_once()


def test_cli_copy_closes_connections_on_failure(monkeypatch, tmp_path):
    source, target = FakeSite(SRC), FakeSite(DST)
    osws = _connections(monkeypatch, source, target)

    with pytest.raises(errors.NotFound):
        _run_copy(_cli_ctx(tmp_path), dry_run=False)

    osws[SRC].close_connection.assert_called_once()
    osws[DST].close_connection.assert_called_once()
    assert target.log == []


def test_cli_copy_registration():
    op = REGISTRY["copy_page"]
    assert op.surfaces == frozenset({"cli"}) and op.writes is True
    assert (op.group, op.command) == ("page", "copy")
    assert op not in list(iter_operations(surface="mcp"))
    save = REGISTRY["save_package_to_dir"]
    assert save.surfaces == frozenset({"cli"}) and save.command == "save-package"


# -- the typer command ------------------------------------------------------
@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def test_cli_copy_options_and_dry_run_default(monkeypatch, runner):
    source, target = make_source(), FakeSite(DST)
    _connections(monkeypatch, source, target)

    result = runner.invoke(
        app, ["--json", "page", "copy", ITEM, "--source", SRC, "--target", DST]
    )

    assert result.exit_code == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["dry_run"] is True
    assert [p["action"] for p in out["pages"]] == ["create"]
    assert target.log == [] and target.store == {}

    result = runner.invoke(
        app,
        [
            "--json",
            "page",
            "copy",
            ITEM,
            "--source",
            SRC,
            "--target",
            DST,
            "--no-dry-run",
            "--include-files",
        ],
    )
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["dry_run"] is False
    assert set(target.store) == {ITEM, FILE}


@pytest.mark.parametrize(
    "args",
    [
        ["page", "copy", ITEM, "--target", DST],
        ["page", "copy", ITEM, "--source", SRC],
        ["page", "copy", ITEM, SRC, DST],
    ],
)
def test_cli_copy_needs_source_and_target_options(monkeypatch, runner, args):
    target = FakeSite(DST)
    _connections(monkeypatch, make_source(), target)

    result = runner.invoke(app, ["--json", *args])

    assert result.exit_code == 2
    assert target.log == []


def test_cli_copy_is_blocked_by_read_only(monkeypatch, runner):
    target = FakeSite(DST)
    _connections(monkeypatch, make_source(), target)

    result = runner.invoke(
        app,
        ["--read-only", "page", "copy", ITEM, "--source", SRC, "--target", DST],
    )

    assert result.exit_code != 0
    assert target.log == []


def test_cli_save_package_writes_a_directory(monkeypatch, runner, tmp_path):
    site = make_source()
    osw_ = MagicMock()
    osw_.site = site
    monkeypatch.setattr(Context, "osw", property(lambda self: osw_))
    out_dir = tmp_path / "pkg"

    result = runner.invoke(
        app,
        [
            "--json",
            "page",
            "save-package",
            ITEM,
            "--dir",
            str(out_dir),
            "--include-files",
        ],
    )

    assert result.exit_code == 0, result.stderr
    out = json.loads(result.stdout)
    assert "packages.json" in out["files"]
    assert (out_dir / "packages.json").is_file()
    assert (out_dir / "File" / FILE.split(":")[1]).read_bytes() == PNG


def test_cli_save_package_has_no_size_limit(tmp_path):
    ctx = make_ctx(make_source(), max_file_bytes=300)
    ctx.osw.site.store[ITEM]["main"] = "x" * 5000

    result = bind(REGISTRY["save_package_to_dir"], ctx)(
        [ITEM], target_dir=str(tmp_path / "pkg"), include_files=True
    )

    assert len(result["files"]) == 8
    assert (tmp_path / "pkg" / "File" / FILE.split(":")[1]).read_bytes() == PNG


# -- several titles, typed dependency options, load-package ------------------
def _two_page_source():
    source = make_source()
    source.add(CAT1, revid=3, jsondata={"label": "c"})
    source.store[ITEM]["jsondata"]["type"] = [CAT1]
    return source


def test_cli_copy_takes_several_titles_as_positional_arguments(monkeypatch, runner):
    source, target = _two_page_source(), FakeSite(DST)
    _connections(monkeypatch, source, target)

    result = runner.invoke(
        app,
        [
            "--json",
            "page",
            "copy",
            ITEM,
            CAT1,
            "--source",
            SRC,
            "--target",
            DST,
            "--no-dry-run",
        ],
    )

    assert result.exit_code == 0, result.stderr
    out = json.loads(result.stdout)
    assert [(p["title"], p["role"], p["action"]) for p in out["pages"]] == [
        (ITEM, "page", "create"),
        (CAT1, "page", "create"),
    ]
    assert set(target.store) == {ITEM, CAT1}


def test_cli_copy_names_the_missing_title(monkeypatch, runner):
    target = FakeSite(DST)
    _connections(monkeypatch, make_source(), target)

    result = runner.invoke(
        app,
        [
            *["--json", "page", "copy", ITEM, "Item:OSWgone"],
            *["--source", SRC, "--target", DST, "--no-dry-run"],
        ],
    )

    assert result.exit_code != 0
    assert "Item:OSWgone" in result.stdout + result.stderr
    assert target.log == []


def test_cli_copy_has_typed_dependency_options_and_no_depth_option(monkeypatch, runner):
    source, target = _two_page_source(), FakeSite(DST)
    _connections(monkeypatch, source, target)
    base = ["--json", "page", "copy", ITEM, "--source", SRC, "--target", DST]

    plain = json.loads(runner.invoke(app, base).stdout)
    categories = runner.invoke(
        app, [*base, "--include-categories", "--category-depth", "1"]
    )
    old = runner.invoke(app, [*base, "--dependency-depth", "1"])

    assert [p["title"] for p in plain["pages"]] == [ITEM]
    assert plain["dependencies"] == [{"title": CAT1, "status": "missing"}]
    assert categories.exit_code == 0, categories.stderr
    assert [p["title"] for p in json.loads(categories.stdout)["pages"]] == [CAT1, ITEM]
    assert old.exit_code == 2


def test_cli_copy_signature_has_titles_and_no_title():
    params = REGISTRY["copy_page"].fn.__annotations__
    assert "titles" in params and "title" not in params


def test_cli_save_then_load_package_round_trip(monkeypatch, runner, tmp_path):
    source = _two_page_source()
    src_osw = MagicMock()
    src_osw.site = source
    monkeypatch.setattr(Context, "osw", property(lambda self: src_osw))
    out_dir = tmp_path / "pkg"

    saved = runner.invoke(
        app,
        [
            *["--json", "page", "save-package", ITEM, CAT1],
            *["--dir", str(out_dir), "--include-files"],
        ],
    )
    assert saved.exit_code == 0, saved.stderr
    assert json.loads(saved.stdout)["titles"] == [ITEM, CAT1]
    assert (out_dir / "transfer.json").is_file()

    target = FakeSite(DST)
    dst_osw = MagicMock()
    dst_osw.site = target
    monkeypatch.setattr(Context, "osw", property(lambda self: dst_osw))
    dry = runner.invoke(app, ["--json", "page", "load-package", "--dir", str(out_dir)])

    assert dry.exit_code == 0, dry.stderr
    out = json.loads(dry.stdout)
    assert out["dry_run"] is True
    assert [(p["title"], p["role"], p["action"]) for p in out["pages"]] == [
        (FILE, "file", "create"),
        (ITEM, "page", "create"),
        (CAT1, "page", "create"),
    ]
    assert target.log == []

    written = runner.invoke(
        app, ["--json", "page", "load-package", "--dir", str(out_dir), "--no-dry-run"]
    )

    assert written.exit_code == 0, written.stderr
    kinds = [(e[0], e[1]) for e in target.log if e[0] in ("upload", "edit")]
    assert kinds.index(("upload", FILE[5:])) < kinds.index(("edit", FILE))
    assert set(target.store) == {ITEM, CAT1, FILE}
    ledger = Ledger(domain=SRC, state_dir=str(tmp_path / "state"))
    entries = _ledger_entries(ledger)
    assert set(entries) == {ITEM, CAT1, FILE}
    assert entries[ITEM]["tools"] == ["load_package_from_dir"]

    again = runner.invoke(
        app, ["--json", "page", "load-package", "--dir", str(out_dir), "--no-dry-run"]
    )
    assert [p["action"] for p in json.loads(again.stdout)["pages"]] == ["skip"] * 3


def test_cli_load_package_is_registered_and_blocked_by_read_only(
    monkeypatch, runner, tmp_path
):
    op = REGISTRY["load_package_from_dir"]
    assert op.surfaces == frozenset({"cli"}) and op.writes is True
    assert (op.group, op.command) == ("page", "load-package")
    assert op not in list(iter_operations(surface="mcp"))
    target = FakeSite(DST)
    dst_osw = MagicMock()
    dst_osw.site = target
    monkeypatch.setattr(Context, "osw", property(lambda self: dst_osw))

    result = runner.invoke(
        app, ["--read-only", "page", "load-package", "--dir", str(tmp_path)]
    )

    assert result.exit_code != 0
    assert target.log == []


def test_cli_load_package_reports_a_missing_directory(monkeypatch, runner, tmp_path):
    dst_osw = MagicMock()
    dst_osw.site = FakeSite(DST)
    monkeypatch.setattr(Context, "osw", property(lambda self: dst_osw))

    result = runner.invoke(
        app, ["page", "load-package", "--dir", str(tmp_path / "nothing")]
    )

    assert result.exit_code != 0


def test_cli_load_package_missing_directory_is_not_found(monkeypatch, runner, tmp_path):
    dst_osw = MagicMock()
    dst_osw.site = FakeSite(DST)
    monkeypatch.setattr(Context, "osw", property(lambda self: dst_osw))
    missing = str(tmp_path / "nothing")

    result = runner.invoke(app, ["--json", "page", "load-package", "--dir", missing])

    assert result.exit_code != 0
    assert "NotFound" in result.stderr and missing in result.stderr
    assert "InvalidInput" not in result.stderr


def test_cli_load_package_wraps_an_os_error(monkeypatch, runner, tmp_path):
    from osw.cli import ops as cli_ops

    def boom(site, source):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(cli_ops, "read_package_dir", boom)
    dst_osw = MagicMock()
    dst_osw.site = FakeSite(DST)
    monkeypatch.setattr(Context, "osw", property(lambda self: dst_osw))

    result = runner.invoke(
        app, ["--json", "page", "load-package", "--dir", str(tmp_path)]
    )

    assert result.exit_code != 0
    assert "PermissionError" not in result.stderr
    assert "Traceback" not in result.stderr
