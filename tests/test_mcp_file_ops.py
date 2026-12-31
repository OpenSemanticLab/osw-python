"""Offline tests for the MCP file operations and resources (issue #246).

Covers upload_file_content, the opt-in files_dir tools, the ``osw-file://``
resource template and the ``osw-ledger://`` resource. No network: the wiki
file controller and the connection are replaced by mocks.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import pathlib
from unittest.mock import MagicMock

import pytest
from mcp.server.mcpserver.exceptions import ResourceError
from mcp.shared.exceptions import MCPError

import osw.core
from osw.core import OverwriteOptions
from osw.mcp import server
from osw.service import config, errors
from osw.service.config import Settings
from osw.service.context import Context, Policy
from osw.service.ledger import Ledger
from osw.service.ops import files, files_dir, model_files
from osw.service.registry import REGISTRY, bind

_ENV_VARS = [
    "OSW_DOMAIN",
    "OSL_DOMAIN",
    "OSW_USERNAME",
    "OSL_USERNAME",
    "OSW_PASSWORD",
    "OSL_PASSWORD",
    "OSW_CRED_FILEPATH",
    "OSW_MCP_CRED_FILEPATH",
    "OSL_CRED_FILEPATH",
    "OSW_READ_ONLY",
    "OSW_MCP_READ_ONLY",
    "OSW_FILES_DIR",
    "OSW_MCP_FILES_DIR",
    "OSW_MAX_FILE_BYTES",
    "OSW_MCP_MAX_FILE_BYTES",
    "OSW_STATE_DIR",
    "OSW_MCP_STATE_DIR",
    "OSW_VERBOSE",
    "OSW_MCP_VERBOSE",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("OSW_MCP_ENV_FILE", str(empty))
    config.reset()
    yield
    config.reset()


@pytest.fixture
def files_path(tmp_path):
    path = tmp_path / "files"
    path.mkdir()
    return path


def _configure(monkeypatch, *, read_only=False, files_path=None) -> None:
    monkeypatch.setenv("OSW_DOMAIN", "wiki.example.org")
    monkeypatch.setenv("OSW_USERNAME", "u")
    monkeypatch.setenv("OSW_PASSWORD", "p")
    monkeypatch.setenv("OSW_READ_ONLY", "true" if read_only else "false")
    if files_path is not None:
        monkeypatch.setenv("OSW_FILES_DIR", str(files_path))
    config.reset()


def _tool_names(mcp) -> set[str]:
    return {t.name for t in asyncio.run(mcp.list_tools())}


class _WfFactory:
    """Stands in for ``WikiFileController``, recording every instance made."""

    def __init__(self):
        self.created: list = []
        self.stream = None

    def __call__(self, **kwargs):
        wf = MagicMock()
        wf.namespace = kwargs.get("namespace") or "File"
        wf.title = kwargs.get("title") or "OSWgenerated.bin"
        wf.url = f"https://wiki.example.org/wiki/{wf.namespace}:{wf.title}"
        if self.stream is not None:
            wf.get.return_value = self.stream
        self.created.append(wf)
        return wf


@pytest.fixture
def wf_factory(monkeypatch) -> _WfFactory:
    factory = _WfFactory()
    for module in (files, files_dir):
        monkeypatch.setattr(
            module, "WikiFileController", MagicMock(side_effect=factory)
        )
    return factory


def _stream(data: bytes, content_type="application/octet-stream"):
    stream = io.BytesIO(data)
    stream.headers = {"Content-Type": content_type}
    return stream


def _ctx(files_path=None, **settings_kwargs) -> Context:
    settings = Settings(
        domain="wiki.example.org",
        username="u",
        password="p",
        files_dir=str(files_path) if files_path is not None else None,
        **settings_kwargs,
    )
    ctx = Context(
        settings,
        Policy(errors_as_dicts=True),
        osw=MagicMock(),
        ledger=MagicMock(),
    )
    _set_page_exists(ctx, True)
    return ctx


def _set_page_exists(ctx: Context, exists: bool) -> None:
    page = MagicMock()
    page.exists = exists
    ctx.osw.site.get_page.return_value.pages = [page]


# -- tool registration ------------------------------------------------------------
def test_tool_set_without_files_dir(monkeypatch):
    _configure(monkeypatch)
    full = _tool_names(server.create_server())

    _configure(monkeypatch, read_only=True)
    read_only = _tool_names(server.create_server())

    assert "upload_file_content" in full
    assert "upload_file_content" not in read_only
    assert "read_file_text" in read_only  # a reader survives, so this is not vacuous
    for names in (full, read_only):
        assert "download_file_to_dir" not in names
        assert "upload_file_from_dir" not in names


def test_tool_set_with_files_dir(monkeypatch, files_path):
    _configure(monkeypatch, files_path=files_path)
    full = _tool_names(server.create_server())

    _configure(monkeypatch, read_only=True, files_path=files_path)
    read_only = _tool_names(server.create_server())

    assert {"download_file_to_dir", "upload_file_from_dir"} <= full
    assert "download_file_to_dir" in read_only
    assert "upload_file_from_dir" not in read_only


def test_startup_fails_when_files_dir_is_missing(monkeypatch, tmp_path):
    _configure(monkeypatch, files_path=tmp_path / "does-not-exist")

    with pytest.raises(RuntimeError, match="OSW_FILES_DIR"):
        server.create_server()


# -- upload_file_content ------------------------------------------------------------
def test_upload_file_content_uploads_the_decoded_bytes(wf_factory):
    ctx = _ctx()
    payload = bytes(range(256))

    result = files.upload_file_content(
        ctx, "File:OSWabc.bin", base64.b64encode(payload).decode("ascii")
    )

    wf = wf_factory.created[-1]
    (stream_arg,), put_kwargs = wf.put.call_args
    assert stream_arg.read() == payload
    assert stream_arg.name == "OSWabc.bin"
    assert put_kwargs == {"overwrite": OverwriteOptions.false}
    assert result == {"title": "File:OSWabc.bin", "url": wf.url}


def test_upload_file_content_rejects_invalid_base64(wf_factory):
    with pytest.raises(errors.InvalidInput):
        files.upload_file_content(_ctx(), "File:OSWabc.bin", "not base64!!")
    assert wf_factory.created == []


def test_upload_file_content_rejects_oversize_content(wf_factory):
    ctx = _ctx(max_file_bytes=4)

    with pytest.raises(errors.TooLarge, match="OSW_MAX_FILE_BYTES"):
        files.upload_file_content(
            ctx, "File:OSWabc.bin", base64.b64encode(b"12345").decode("ascii")
        )
    assert wf_factory.created == []


def test_upload_file_content_records_ledger_entry():
    op = REGISTRY["upload_file_content"]

    records = op.records({"title": "File:OSWabc.bin", "url": "u"})

    assert [(r.title, r.op, r.slots) for r in records] == [
        ("File:OSWabc.bin", "create", ["jsondata"])
    ]


# -- _resolve_name ------------------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "..\\x",
        "a/b",
        "a\\b",
        "C:x",
        "a.txt:stream",
        "/etc/passwd",
        "",
        ".",
        "..",
        "CON",
        "COM1",
        "lpt9.txt",
        "a*b",
        "a?b",
        'a"b',
        "a<b",
        "a>b",
        "a|b",
        "nul.txt",
        "a.txt.",
        "a.txt ",
        "a\x01b",
    ],
)
def test_resolve_name_rejects(files_path, name):
    settings = _ctx(files_path).settings

    with pytest.raises(errors.InvalidInput):
        files_dir._resolve_name(settings, name)


@pytest.mark.parametrize("name", ["report.pdf", "a b.txt", "Ümlaut.csv", ".hidden"])
def test_resolve_name_accepts(files_path, name):
    settings = _ctx(files_path).settings

    resolved = files_dir._resolve_name(settings, name)

    assert resolved.parent == files_path.resolve()
    assert resolved.name == name


def test_resolve_name_needs_an_existing_files_dir(tmp_path):
    with pytest.raises(errors.NotConfigured):
        files_dir._resolve_name(_ctx().settings, "a.txt")
    with pytest.raises(errors.NotConfigured):
        files_dir._resolve_name(_ctx(tmp_path / "missing").settings, "a.txt")


def test_resolve_name_rejects_a_symlink_pointing_outside(files_path, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = files_path / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")

    with pytest.raises(errors.InvalidInput):
        files_dir._resolve_name(_ctx(files_path).settings, "link.txt")


# -- download_file_to_dir -----------------------------------------------------------
def test_download_writes_the_file(wf_factory, files_path):
    ctx = _ctx(files_path)
    wf_factory.stream = _stream(b"hello world")

    result = files_dir.download_file_to_dir(ctx, "File:OSWabc.txt")

    assert (files_path / "OSWabc.txt").read_bytes() == b"hello world"
    assert result == {"title": "File:OSWabc.txt", "file_name": "OSWabc.txt", "size": 11}
    assert str(files_path) not in json.dumps(result)


def test_download_builds_the_controller_from_the_page_jsondata(wf_factory, files_path):
    # As the CLI download and the read paths do: the stored name and meta of
    # the page reach the controller, the title still wins.
    ctx = _ctx(files_path)
    page = ctx.osw.site.get_page.return_value.pages[0]
    page.get_slot_content.return_value = {"name": "Stored", "title": "ignored"}
    wf_factory.stream = _stream(b"x")

    files_dir.download_file_to_dir(ctx, "File:OSWabc.txt")

    kwargs = files.WikiFileController.call_args.kwargs
    assert kwargs["name"] == "Stored"
    assert kwargs["title"] == "OSWabc.txt"
    assert kwargs["namespace"] == "File"
    page.get_slot_content.assert_called_with("jsondata")


def test_download_uses_the_given_file_name(wf_factory, files_path):
    wf_factory.stream = _stream(b"x")

    result = files_dir.download_file_to_dir(
        _ctx(files_path), "File:OSWabc.txt", file_name="renamed.txt"
    )

    assert (files_path / "renamed.txt").read_bytes() == b"x"
    assert result["file_name"] == "renamed.txt"


def test_download_refuses_an_existing_file_without_overwrite(wf_factory, files_path):
    ctx = _ctx(files_path)
    wf_factory.stream = _stream(b"new")
    (files_path / "OSWabc.txt").write_bytes(b"old")

    with pytest.raises(errors.InvalidInput, match="overwrite"):
        files_dir.download_file_to_dir(ctx, "File:OSWabc.txt")
    assert (files_path / "OSWabc.txt").read_bytes() == b"old"

    files_dir.download_file_to_dir(ctx, "File:OSWabc.txt", overwrite=True)
    assert (files_path / "OSWabc.txt").read_bytes() == b"new"


def test_download_missing_page_raises_not_found(wf_factory, files_path):
    ctx = _ctx(files_path)
    _set_page_exists(ctx, False)

    with pytest.raises(errors.NotFound):
        files_dir.download_file_to_dir(ctx, "File:nope.txt")
    assert list(files_path.iterdir()) == []


@pytest.mark.parametrize("name", ["../x", "..\\x", "a/b", "CON", "a.txt:stream"])
def test_rejected_download_writes_nothing(wf_factory, files_path, tmp_path, name):
    wf_factory.stream = _stream(b"data")
    before = {p for p in tmp_path.rglob("*")}

    result = bind(REGISTRY["download_file_to_dir"], _ctx(files_path))(
        "File:OSWabc.txt", file_name=name
    )

    assert result["type"] == "InvalidInput"
    assert {p for p in tmp_path.rglob("*")} == before


def test_download_with_an_unusable_title_name_asks_for_file_name(
    wf_factory, files_path
):
    with pytest.raises(errors.InvalidInput, match="file_name"):
        files_dir.download_file_to_dir(_ctx(files_path), "File:CON")


def test_download_onto_a_directory_name_leaks_no_path(wf_factory, files_path):
    (files_path / "sub").mkdir()
    wf_factory.stream = _stream(b"data")

    result = bind(REGISTRY["download_file_to_dir"], _ctx(files_path))(
        "File:x.bin", file_name="sub", overwrite=True
    )

    assert result["type"] == "InvalidInput"
    assert str(files_path) not in json.dumps(result)


def test_download_oserror_leaks_no_path(monkeypatch, wf_factory, files_path):
    wf_factory.stream = _stream(b"data")

    def _boom(wf, dest):
        raise PermissionError(13, "Permission denied", str(files_path / "x"))

    monkeypatch.setattr(files_dir, "download_to_file", _boom)

    result = bind(REGISTRY["download_file_to_dir"], _ctx(files_path))(
        "File:x.bin", file_name="x"
    )

    assert result["type"] == "FileAccessError"
    assert "Permission denied" in result["error"]
    assert str(files_path) not in json.dumps(result)


def test_failed_overwrite_keeps_the_existing_file(monkeypatch, wf_factory, files_path):
    (files_path / "x").write_bytes(b"old")
    wf_factory.stream = _stream(b"data")

    def _partial(wf, dest):
        dest.write_bytes(b"par")
        raise OSError("stream broke")

    monkeypatch.setattr(files_dir, "download_to_file", _partial)

    result = bind(REGISTRY["download_file_to_dir"], _ctx(files_path))(
        "File:x.bin", file_name="x", overwrite=True
    )

    assert result["type"] == "FileAccessError"
    assert (files_path / "x").read_bytes() == b"old"
    assert [p.name for p in files_path.iterdir()] == ["x"]
    assert list(files_path.glob("*.part")) == []


def test_download_leaves_no_part_file(wf_factory, files_path):
    wf_factory.stream = _stream(b"data")

    files_dir.download_file_to_dir(_ctx(files_path), "File:x.bin", file_name="x")

    assert [p.name for p in files_path.iterdir()] == ["x"]


@pytest.mark.parametrize("method", ["exists", "is_dir"])
def test_download_stat_oserror_leaks_no_path(
    monkeypatch, wf_factory, files_path, method
):
    wf_factory.stream = _stream(b"data")
    target = str(files_path / "x")
    original = getattr(pathlib.Path, method)

    def _boom(self, *args, **kwargs):
        if self.name == "x":
            raise OSError(36, "File name too long", target)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, method, _boom)

    result = bind(REGISTRY["download_file_to_dir"], _ctx(files_path))(
        "File:x.bin", file_name="x"
    )

    assert result["type"] == "FileAccessError"
    assert str(files_path) not in json.dumps(result)


def test_download_is_not_a_wiki_write():
    op = REGISTRY["download_file_to_dir"]

    assert op.writes is False
    assert op.destructive_hint is True


# -- upload_file_from_dir -----------------------------------------------------------
def test_upload_from_dir_uploads_the_file(wf_factory, files_path):
    ctx = _ctx(files_path)
    (files_path / "photo.png").write_bytes(b"binarydata")
    captured = {}

    def _put(stream, **kwargs):
        captured.update(name=stream.name, content=stream.read(), kwargs=kwargs)

    original = wf_factory.__call__

    def _factory(**kwargs):
        wf = original(**kwargs)
        wf.put.side_effect = _put
        return wf

    files_dir.WikiFileController.side_effect = _factory

    result = files_dir.upload_file_from_dir(ctx, "photo.png", title="File:OSWx.png")

    assert captured == {
        "name": "photo.png",
        "content": b"binarydata",
        "kwargs": {"overwrite": OverwriteOptions.false},
    }
    assert result["title"] == "File:OSWx.png"
    assert result["file_name"] == "photo.png"
    assert result["size"] == 10
    assert str(files_path) not in json.dumps(result)


def test_upload_from_dir_missing_file_is_a_not_found_dict(wf_factory, files_path):
    bound = bind(REGISTRY["upload_file_from_dir"], _ctx(files_path))

    result = bound("nope.png")

    assert result["type"] == "NotFound"
    assert str(files_path) not in json.dumps(result)
    assert wf_factory.created == []


def test_upload_from_dir_oserror_leaks_no_path(monkeypatch, wf_factory, files_path):
    (files_path / "a.bin").write_bytes(b"x")

    def _boom(wf, src, name, overwrite, overwrite_meta, labels):
        raise PermissionError(13, "Permission denied", str(files_path / "a.bin"))

    monkeypatch.setattr(files_dir, "upload_from_file", _boom)

    result = bind(REGISTRY["upload_file_from_dir"], _ctx(files_path))("a.bin")

    assert result["type"] == "FileAccessError"
    assert str(files_path) not in json.dumps(result)


def test_upload_from_dir_stat_oserror_leaks_no_path(
    monkeypatch, wf_factory, files_path
):
    (files_path / "a.bin").write_bytes(b"x")
    target = str(files_path / "a.bin")
    original = pathlib.Path.is_file

    def _boom(self, *args, **kwargs):
        if self.name == "a.bin":
            raise OSError(36, "File name too long", target)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "is_file", _boom)

    result = bind(REGISTRY["upload_file_from_dir"], _ctx(files_path))("a.bin")

    assert result["type"] == "FileAccessError"
    assert str(files_path) not in json.dumps(result)


def test_files_dir_check_oserror_leaks_no_path(monkeypatch, wf_factory, files_path):
    original = pathlib.Path.is_dir

    def _boom(self, *args, **kwargs):
        if self == files_path:
            raise OSError(13, "Permission denied", str(files_path))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "is_dir", _boom)

    result = bind(REGISTRY["upload_file_from_dir"], _ctx(files_path))("a.bin")

    assert result["type"] == "FileAccessError"
    assert str(files_path) not in json.dumps(result)


def test_upload_file_content_rejects_oversize_before_decoding(wf_factory):
    ctx = _ctx(max_file_bytes=4)

    with pytest.raises(errors.TooLarge):
        files.upload_file_content(ctx, "File:OSWabc.bin", "A" * 1000)


def test_upload_from_dir_rejects_a_path(wf_factory, files_path):
    result = bind(REGISTRY["upload_file_from_dir"], _ctx(files_path))("../x.png")

    assert result["type"] == "InvalidInput"


def test_upload_from_dir_records_ledger_entry():
    op = REGISTRY["upload_file_from_dir"]

    records = op.records({"title": "File:OSWx.png"})

    assert [(r.title, r.op, r.slots) for r in records] == [
        ("File:OSWx.png", "create", ["jsondata"])
    ]


# -- resources ----------------------------------------------------------------------
def _built(monkeypatch, tmp_path, **kwargs):
    monkeypatch.setenv("OSW_STATE_DIR", str(tmp_path / "state"))
    _configure(monkeypatch, **kwargs)
    mcp, ctx = server._build_server()
    ctx.osw = MagicMock()
    ctx.ledger = Ledger("wiki.example.org", state_dir=str(tmp_path / "state"))
    return mcp, ctx


def _read(mcp, uri):
    contents = list(asyncio.run(mcp.read_resource(uri)))
    assert len(contents) == 1
    return contents[0]


def test_resource_template_is_listed(monkeypatch, tmp_path):
    mcp, _ = _built(monkeypatch, tmp_path)

    templates = asyncio.run(mcp.list_resource_templates())

    by_template = {t.uri_template: t for t in templates}
    assert set(by_template) == {"osw-file://{title}", "osw-model://{file_name}"}
    assert by_template["osw-file://{title}"].mime_type == "application/octet-stream"
    assert by_template["osw-model://{file_name}"].mime_type == "text/plain"


def test_resource_read_returns_the_bytes(monkeypatch, tmp_path, wf_factory):
    mcp, ctx = _built(monkeypatch, tmp_path)
    _set_page_exists(ctx, True)
    wf_factory.stream = _stream(b"\x00\x01\x02binary")

    content = _read(mcp, "osw-file://File%3AOSW%20abc.bin")

    assert content.content == b"\x00\x01\x02binary"
    assert wf_factory.created[-1].title == "OSW abc.bin"


def test_resource_read_missing_file_is_invalid_params(
    monkeypatch, tmp_path, wf_factory
):
    mcp, ctx = _built(monkeypatch, tmp_path)
    _set_page_exists(ctx, False)

    with pytest.raises(MCPError) as exc_info:
        _read(mcp, "osw-file://File%3Anope.bin")

    assert exc_info.value.code == -32602


def test_resource_read_oversize_keeps_the_message(monkeypatch, tmp_path, wf_factory):
    monkeypatch.setenv("OSW_MAX_FILE_BYTES", "4")
    mcp, ctx = _built(monkeypatch, tmp_path)
    _set_page_exists(ctx, True)
    wf_factory.stream = _stream(b"12345")

    with pytest.raises(ResourceError, match="OSW_MAX_FILE_BYTES"):
        _read(mcp, "osw-file://File%3Abig.bin")


def test_ledger_resource_is_listed_and_holds_no_path(monkeypatch, tmp_path):
    mcp, ctx = _built(monkeypatch, tmp_path)
    ctx.ledger.record("File:OSWabc.bin", op="create", tool="upload_file_content")

    resources = asyncio.run(mcp.list_resources())
    by_uri = {str(r.uri): r for r in resources}
    assert set(by_uri) == {"osw-ledger://current", "osw-model://entity"}
    assert by_uri["osw-ledger://current"].mime_type == "application/json"

    text = _read(mcp, "osw-ledger://current").content
    data = json.loads(text)
    assert data["domain"] == "wiki.example.org"
    assert "File:OSWabc.bin" in data["entries"]
    assert str(tmp_path) not in text
    assert "ledger-" not in text


SOURCE = "class Entity:" + chr(10) + "    pass" + chr(10)


def test_entity_model_resource_returns_the_source(monkeypatch, tmp_path):
    mcp, _ = _built(monkeypatch, tmp_path)
    module = tmp_path / "entity_stub.py"
    module.write_text(SOURCE, encoding="utf-8")
    monkeypatch.setattr(server, "_entity_model_path", lambda: module)

    resources = {str(r.uri): r for r in asyncio.run(mcp.list_resources())}
    assert resources["osw-model://entity"].mime_type == "text/x-python"

    text = _read(mcp, "osw-model://entity").content
    assert text == SOURCE
    assert str(tmp_path) not in text


def test_entity_model_resource_reads_the_real_module(monkeypatch, tmp_path):
    monkeypatch.setenv("OSW_MAX_CHARS", "100000000")
    mcp, _ = _built(monkeypatch, tmp_path)

    text = _read(mcp, "osw-model://entity").content

    assert "import" in text
    assert text == pathlib.Path(server._entity_model_path()).read_text(encoding="utf-8")


def test_entity_model_resource_oversize_names_the_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("OSW_MAX_CHARS", "10")
    mcp, _ = _built(monkeypatch, tmp_path)
    module = tmp_path / "entity_stub.py"
    module.write_text("x" * 50, encoding="utf-8")
    monkeypatch.setattr(server, "_entity_model_path", lambda: module)

    with pytest.raises(ResourceError, match="OSW_MAX_CHARS") as exc_info:
        _read(mcp, "osw-model://entity")

    assert "50" in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


def test_entity_model_resource_oserror_leaks_no_path(monkeypatch, tmp_path):
    mcp, _ = _built(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_entity_model_path", lambda: tmp_path / "gone.py")

    with pytest.raises(ResourceError) as exc_info:
        _read(mcp, "osw-model://entity")

    assert str(tmp_path) not in str(exc_info.value)


# -- model files --------------------------------------------------------------------
@pytest.fixture
def model_path(monkeypatch, tmp_path):
    path = tmp_path / "model"
    path.mkdir()
    (path / "entity.py").write_text(SOURCE, encoding="utf-8")
    (path / "Category_Foo.json").write_text("{}", encoding="utf-8")
    (path / "Bar Baz.json").write_text('{"a": "ü"}', encoding="utf-8")
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "entity.pyc").write_bytes(b"\x00")
    (path / "sub.json").mkdir()
    monkeypatch.setattr(osw.core, "get_model_dir_path", lambda: str(path))
    return path


def test_list_model_files_lists_regular_files(model_path, tmp_path):
    result = model_files.list_model_files(_ctx())

    assert [f["name"] for f in result["files"]] == [
        "Bar Baz.json",
        "Category_Foo.json",
        "entity.py",
    ]
    assert result["count"] == 3
    by_name = {f["name"]: f for f in result["files"]}
    assert by_name["entity.py"]["size"] == (model_path / "entity.py").stat().st_size
    assert by_name["Bar Baz.json"]["uri"] == "osw-model://Bar%20Baz.json"
    assert by_name["Category_Foo.json"]["uri"] == "osw-model://Category_Foo.json"
    assert str(tmp_path) not in json.dumps(result)


def test_list_model_files_oserror_leaks_no_path(monkeypatch, tmp_path):
    monkeypatch.setattr(osw.core, "get_model_dir_path", lambda: str(tmp_path / "gone"))

    with pytest.raises(errors.FileAccessError) as exc_info:
        model_files.list_model_files(_ctx())

    assert str(tmp_path) not in str(exc_info.value)


@pytest.mark.parametrize("read_only", [False, True])
def test_list_model_files_is_registered_in_both_modes(monkeypatch, tmp_path, read_only):
    mcp, _ = _built(monkeypatch, tmp_path, read_only=read_only)

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}

    assert "list_model_files" in tools
    assert tools["list_model_files"].annotations.read_only_hint is True


def test_model_file_resource_returns_the_text(monkeypatch, tmp_path, model_path):
    mcp, _ = _built(monkeypatch, tmp_path)

    content = _read(mcp, "osw-model://Bar%20Baz.json")
    assert content.content == '{"a": "ü"}'
    assert content.mime_type == "text/plain"
    assert _read(mcp, "osw-model://Category_Foo.json").content == "{}"


def test_entity_resources_return_the_source(monkeypatch, tmp_path, model_path):
    mcp, _ = _built(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_entity_model_path", lambda: model_path / "entity.py")

    assert _read(mcp, "osw-model://entity").content == SOURCE
    assert _read(mcp, "osw-model://entity.py").content == SOURCE


@pytest.mark.parametrize(
    "uri",
    [
        "osw-model://..%2Fx",
        "osw-model://a%2Fb",
        "osw-model://a%5Cb",
        "osw-model://..",
        "osw-model://%2E%2E",
        "osw-model://x.json%20",
    ],
)
def test_model_file_resource_rejects_unsafe_names(
    monkeypatch, tmp_path, model_path, uri
):
    mcp, _ = _built(monkeypatch, tmp_path)

    with pytest.raises(Exception) as exc_info:
        _read(mcp, uri)

    assert str(tmp_path) not in str(exc_info.value)


@pytest.mark.parametrize("uri", ["osw-model://a%2Fb", "osw-model://x.json%20"])
def test_model_file_resource_invalid_name_is_a_resource_error(
    monkeypatch, tmp_path, model_path, uri
):
    mcp, _ = _built(monkeypatch, tmp_path)

    with pytest.raises(ResourceError):
        _read(mcp, uri)


def test_model_file_resource_missing_file_is_invalid_params(
    monkeypatch, tmp_path, model_path
):
    mcp, _ = _built(monkeypatch, tmp_path)

    with pytest.raises(MCPError) as exc_info:
        _read(mcp, "osw-model://missing.json")

    assert exc_info.value.code == -32602
    assert str(tmp_path) not in str(exc_info.value)


def test_model_file_resource_oversize_names_the_variable(
    monkeypatch, tmp_path, model_path
):
    monkeypatch.setenv("OSW_MAX_CHARS", "10")
    mcp, _ = _built(monkeypatch, tmp_path)
    (model_path / "big.json").write_text("x" * 50, encoding="utf-8")

    with pytest.raises(ResourceError, match="OSW_MAX_CHARS") as exc_info:
        _read(mcp, "osw-model://big.json")

    assert "50" in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


def test_model_file_resource_oserror_leaks_no_path(monkeypatch, tmp_path, model_path):
    mcp, _ = _built(monkeypatch, tmp_path)

    def boom(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(pathlib.Path, "read_text", boom)

    with pytest.raises(ResourceError) as exc_info:
        _read(mcp, "osw-model://Category_Foo.json")

    assert "Permission denied" in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


# -- filename_mode and the file name parsing ------------------------------------------
OSW_ID_TXT = "OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt"
NAME_AND_ID_TXT = "My_textfile_OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt"


def _download_ctx(files_path, stored_name):
    ctx = _ctx(files_path)
    ctx.osw.load_entity.return_value.name = stored_name
    return ctx


def test_download_default_mode_is_name_and_osw_id(wf_factory, files_path):
    wf_factory.stream = _stream(b"x")

    result = files_dir.download_file_to_dir(
        _download_ctx(files_path, "My_textfile"), f"File:{OSW_ID_TXT}"
    )

    assert result["file_name"] == NAME_AND_ID_TXT
    assert (files_path / NAME_AND_ID_TXT).read_bytes() == b"x"
    assert str(files_path) not in json.dumps(result)


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("osw_id", OSW_ID_TXT),
        ("name", "My_textfile.txt"),
        ("name_and_osw_id", NAME_AND_ID_TXT),
    ],
)
def test_download_filename_mode(wf_factory, files_path, mode, expected):
    wf_factory.stream = _stream(b"x")

    result = files_dir.download_file_to_dir(
        _download_ctx(files_path, "My_textfile"),
        f"File:{OSW_ID_TXT}",
        filename_mode=mode,
    )

    assert result["file_name"] == expected
    assert (files_path / expected).exists()


@pytest.mark.parametrize("mode", ["name", "name_and_osw_id"])
def test_download_without_stored_name_uses_osw_id(wf_factory, files_path, mode):
    wf_factory.stream = _stream(b"x")

    result = files_dir.download_file_to_dir(
        _download_ctx(files_path, None), f"File:{OSW_ID_TXT}", filename_mode=mode
    )

    assert result["file_name"] == OSW_ID_TXT


def test_download_explicit_file_name_wins_over_mode(wf_factory, files_path):
    wf_factory.stream = _stream(b"x")

    result = files_dir.download_file_to_dir(
        _download_ctx(files_path, "My_textfile"),
        f"File:{OSW_ID_TXT}",
        file_name="renamed.txt",
        filename_mode="name",
    )

    assert result["file_name"] == "renamed.txt"


def test_download_unknown_filename_mode_is_invalid_input(wf_factory, files_path):
    with pytest.raises(errors.InvalidInput, match="filename_mode"):
        files_dir.download_file_to_dir(
            _download_ctx(files_path, "x"), f"File:{OSW_ID_TXT}", filename_mode="bogus"
        )


def _upload_kwargs(files_path, file_name, *, page_exists=True, **params):
    ctx = _ctx(files_path)
    _set_page_exists(ctx, page_exists)
    (files_path / file_name).write_bytes(b"data")
    factory = MagicMock(side_effect=lambda **kw: MagicMock(namespace="File", title="t"))
    files_dir.WikiFileController = factory
    result = files_dir.upload_file_from_dir(ctx, file_name, **params)
    assert str(files_path) not in json.dumps(result, default=str)
    return factory.call_args.kwargs


@pytest.fixture
def _restore_wf(monkeypatch):
    monkeypatch.setattr(files_dir, "WikiFileController", files_dir.WikiFileController)


def test_upload_name_and_osw_id_file_name(_restore_wf, files_path):
    kwargs = _upload_kwargs(files_path, NAME_AND_ID_TXT)

    assert kwargs["title"] == OSW_ID_TXT
    assert kwargs["namespace"] == "File"
    assert "name" not in kwargs  # the controller derives the default name
    assert str(kwargs["uuid"]) == "02a0e8a9-1759-4129-b3b8-f2f48e2c3f7f"


def test_upload_osw_id_file_name_of_existing_page(_restore_wf, files_path):
    kwargs = _upload_kwargs(files_path, OSW_ID_TXT, page_exists=True)

    assert kwargs["title"] == OSW_ID_TXT
    assert "uuid" not in kwargs and "name" not in kwargs


def test_upload_osw_id_file_name_creates_missing_page(_restore_wf, files_path):
    kwargs = _upload_kwargs(files_path, OSW_ID_TXT, page_exists=False)

    assert kwargs["title"] == OSW_ID_TXT
    assert str(kwargs["uuid"]) == "02a0e8a9-1759-4129-b3b8-f2f48e2c3f7f"
    assert "name" not in kwargs


def test_upload_osw_id_file_name_with_explicit_name(_restore_wf, files_path):
    ctx = _ctx(files_path)
    _set_page_exists(ctx, False)
    (files_path / OSW_ID_TXT).write_bytes(b"data")
    wf = MagicMock(namespace="File", title="t")
    files_dir.WikiFileController = MagicMock(return_value=wf)

    files_dir.upload_file_from_dir(ctx, OSW_ID_TXT, name="mine.txt")

    assert wf.name == "mine.txt"
    assert wf.put.call_args.args[0].name == OSW_ID_TXT


def test_upload_plain_file_name_creates_new_page(_restore_wf, files_path):
    kwargs = _upload_kwargs(files_path, "photo.png")

    assert set(kwargs) == {"osw"}


def test_upload_explicit_title_and_name_win(_restore_wf, files_path):
    kwargs = _upload_kwargs(
        files_path, NAME_AND_ID_TXT, title="File:OSWother.txt", name="mine.txt"
    )

    assert kwargs["title"] == "OSWother.txt"
    assert "uuid" not in kwargs and "name" not in kwargs


def test_new_parameter_names_are_not_path_like():
    import inspect

    from osw.service.registry import PATH_LIKE_NAMES

    for op in ("download_file_to_dir", "upload_file_from_dir"):
        params = set(inspect.signature(REGISTRY[op].fn).parameters)
        assert "filename_mode" in params or op == "upload_file_from_dir"
        assert not params & PATH_LIKE_NAMES


def test_upload_plain_file_name_stores_the_name_without_its_extension():
    """Intentional: the controller stores 'photo' for 'photo.png', not the full name."""
    from unittest.mock import MagicMock as _MM

    from osw.controller.file.wiki import WikiFileController
    from osw.core import OSW

    osw_mock = _MM(spec=OSW)
    osw_mock.site = _MM()
    wf = WikiFileController(osw=osw_mock)
    wf._init("photo.png", ".png")

    assert wf.name == "photo"


def test_download_invalid_filename_mode_is_rejected_with_file_name(
    wf_factory, files_path
):
    with pytest.raises(errors.InvalidInput, match="filename_mode"):
        files_dir.download_file_to_dir(
            _ctx(files_path),
            "File:OSWabc.txt",
            file_name="x.txt",
            filename_mode="bogus",
        )


def test_download_missing_page_does_not_look_up_the_name(wf_factory, files_path):
    ctx = _ctx(files_path)
    _set_page_exists(ctx, False)

    with pytest.raises(errors.NotFound):
        files_dir.download_file_to_dir(ctx, "File:OSWabc.txt")
    ctx.osw.load_entity.assert_not_called()
