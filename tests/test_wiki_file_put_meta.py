"""Unit tests for the metadata a WikiFileController.put() writes.

Offline: the wiki is a MagicMock that records the upload and the stored entity.
"""

import base64
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from osw.cli.main import app
from osw.controller.file.wiki import WikiFileController
from osw.core import OverwriteOptions, model
from osw.service import config, errors
from osw.service.config import Settings
from osw.service.context import Context, Policy
from osw.service.registry import REGISTRY, bind


def _fake_osw(page_exists=False):
    fake = MagicMock()
    fake.mw_site.pages.__getitem__.return_value.exists = page_exists
    fake.mw_site.upload.return_value = {"result": "Success"}
    return fake


def _controller(fake, **kwargs):
    wf = WikiFileController(**kwargs)
    # pydantic copies a model on assignment, so set the session directly
    wf.__dict__["osw"] = fake
    return wf


def _stored(fake):
    return fake.store_entity.call_args[0][0].entities[0]


def _stream(name):
    stream = BytesIO(b"data")
    stream.name = name
    return stream


def test_label_defaults_to_the_file_name():
    fake = _fake_osw()
    wf = _controller(fake, title="OSWabc.png")

    wf.put(_stream("photo.png"))

    assert [label.text for label in _stored(fake).label] == ["photo.png"]


def test_an_explicit_label_is_kept():
    fake = _fake_osw()
    wf = _controller(fake, title="OSWabc.png")

    wf.put(_stream("photo.png"), label=[model.Label(text="Mine")])

    assert [label.text for label in _stored(fake).label] == ["Mine"]


def test_put_from_copies_the_source_label():
    fake = _fake_osw()
    wf = _controller(fake, title="OSWabc.png")
    source = MagicMock()
    source.label = [model.Label(text="Source label")]
    source.get.return_value.__enter__.return_value = _stream("photo.png")

    wf.put_from(source)

    assert [label.text for label in _stored(fake).label] == ["Source label"]


# -- re-upload to an existing page -------------------------------------------

STORED_UUID = "11111111-2222-4333-8444-555555555555"


def _fake_osw_with_stored(jsondata, page_exists=True):
    """A wiki whose File page exists and carries ``jsondata`` in its slot."""
    fake = _fake_osw(page_exists=page_exists)
    page = MagicMock()
    page.exists = page_exists
    page.get_slot_content.return_value = jsondata
    fake.site.get_page.return_value.pages = [page]
    return fake


def _stored_jsondata(**extra):
    return {
        "uuid": STORED_UUID,
        "type": ["Category:OSWcf6ed2c5e6b64ac2abbb4c1a2d1d3a4b"],
        "name": "old_name",
        "label": [{"text": "Old label", "lang": "en"}],
        **extra,
    }


def test_reupload_keeps_the_uuid_of_the_stored_page():
    fake = _fake_osw_with_stored(_stored_jsondata())
    wf = _controller(fake, title="old_name.txt")

    wf.put(_stream("old_name.txt"), overwrite=OverwriteOptions.true)

    assert str(_stored(fake).uuid) == STORED_UUID


# -- the overwrite / overwrite_meta table --------------------------------------

NEW_UUID_TITLE = "OSW0123456789abcdef0123456789abcdef.txt"
NEW_UUID = "01234567-89ab-cdef-0123-456789abcdef"
NEW = {"name": "new_name", "label": [model.Label(text="New label")]}
SAME = {"name": "old_name", "label": [model.Label(text="Old label")]}

TRUE = OverwriteOptions.true
FALSE = OverwriteOptions.false


def _put(fake, *, overwrite, overwrite_meta=None, meta=NEW, title="old_name.txt"):
    wf = _controller(fake, title=title)
    kwargs = {"overwrite": overwrite, **meta}
    if overwrite_meta is not None:
        kwargs["overwrite_meta"] = overwrite_meta
    wf.put(_stream("new_name.txt"), **kwargs)


def _refused(fake, **kwargs):
    with pytest.raises(errors.ValidationError) as exc_info:
        _put(fake, **kwargs)
    fake.mw_site.upload.assert_not_called()
    fake.store_entity.assert_not_called()
    return str(exc_info.value)


def test_overwrite_false_on_an_existing_page_is_refused():
    message = _refused(
        _fake_osw_with_stored(_stored_jsondata()), overwrite=FALSE, overwrite_meta=None
    )

    assert "overwrite=true" in message
    assert "File:old_name.txt" in message


def test_overwrite_false_with_overwrite_meta_false_on_an_existing_page_is_refused():
    message = _refused(
        _fake_osw_with_stored(_stored_jsondata()), overwrite=FALSE, overwrite_meta=False
    )

    assert "overwrite=true" in message


@pytest.mark.parametrize("exists", [True, False])
def test_overwrite_false_with_overwrite_meta_true_is_a_contradiction(exists):
    fake = _fake_osw_with_stored(_stored_jsondata(), page_exists=exists)

    message = _refused(fake, overwrite=FALSE, overwrite_meta=True)

    assert "overwrite=false" in message
    assert "overwrite_meta=true" in message


@pytest.mark.parametrize("overwrite_meta", [None, True])
def test_overwrite_true_replaces_file_and_metadata_and_keeps_the_uuid(
    overwrite_meta,
):
    fake = _fake_osw_with_stored(_stored_jsondata(description=[{"text": "Kept"}]))

    _put(fake, overwrite=TRUE, overwrite_meta=overwrite_meta)

    fake.mw_site.upload.assert_called_once()
    entity = _stored(fake)
    assert str(entity.uuid) == STORED_UUID
    assert entity.name == "new_name"
    assert [label.text for label in entity.label] == ["New label"]
    # The stored description survives because it is merged, not replaced: the
    # entity carries none, and the policy is "true", not "replace remote".
    assert not entity.description
    assert fake.store_entity.call_args[0][0].overwrite == TRUE


def test_overwrite_true_with_overwrite_meta_false_keeps_stored_metadata():
    fake = _fake_osw_with_stored(_stored_jsondata())

    _put(fake, overwrite=TRUE, overwrite_meta=False, meta=SAME)

    fake.mw_site.upload.assert_called_once()
    entity = _stored(fake)
    assert str(entity.uuid) == STORED_UUID
    assert entity.name == "old_name"
    assert [label.text for label in entity.label] == ["Old label"]
    assert not entity.description


def test_overwrite_true_with_overwrite_meta_false_refuses_a_conflict():
    message = _refused(
        _fake_osw_with_stored(_stored_jsondata()), overwrite=TRUE, overwrite_meta=False
    )

    assert "stored 'old_name', new 'new_name'" in message
    assert "stored 'Old label', new 'New label'" in message
    assert "overwrite_meta=true" in message


def test_a_label_only_conflict_is_refused():
    message = _refused(
        _fake_osw_with_stored(_stored_jsondata()),
        overwrite=TRUE,
        overwrite_meta=False,
        meta={"name": "old_name", "label": [model.Label(text="New label")]},
    )

    assert "label" in message
    assert "name:" not in message


@pytest.mark.parametrize(
    ("overwrite", "overwrite_meta"),
    [(TRUE, None), (TRUE, True), (TRUE, False), (FALSE, None), (FALSE, False)],
)
def test_a_new_page_is_created_with_the_uuid_of_an_osw_id_title(
    overwrite, overwrite_meta
):
    fake = _fake_osw_with_stored(None, page_exists=False)

    _put(fake, overwrite=overwrite, overwrite_meta=overwrite_meta, title=NEW_UUID_TITLE)

    fake.mw_site.upload.assert_called_once()
    entity = _stored(fake)
    assert str(entity.uuid) == NEW_UUID
    assert entity.name == "new_name"
    assert fake.store_entity.call_args[0][0].overwrite.value == "replace remote"


def test_a_new_page_with_another_title_gets_a_generated_uuid():
    fake = _fake_osw_with_stored(None, page_exists=False)

    _put(fake, overwrite=TRUE, title="plain.txt")

    assert str(_stored(fake).uuid) not in (STORED_UUID, NEW_UUID)


def test_an_existing_page_without_a_jsondata_slot_takes_the_uuid_from_the_title():
    fake = _fake_osw_with_stored(None)

    _put(fake, overwrite=TRUE, overwrite_meta=False, title=NEW_UUID_TITLE)

    fake.mw_site.upload.assert_called_once()
    entity = _stored(fake)
    assert str(entity.uuid) == NEW_UUID
    assert entity.name == "new_name"


# -- CLI and MCP give the same answer --------------------------------------------


def _real_controller_factory(fake):
    def factory(**kwargs):
        kwargs.pop("osw", None)
        wf = WikiFileController(**kwargs)
        wf.__dict__["osw"] = fake
        return wf

    return factory


def _cli_fake(monkeypatch, jsondata, page_exists=True):
    fake = _fake_osw_with_stored(jsondata, page_exists=page_exists)
    monkeypatch.setattr("osw.service.context.OswExpress", lambda **kwargs: fake)
    monkeypatch.setattr(
        "osw.cli.ops.WikiFileController", _real_controller_factory(fake)
    )
    monkeypatch.setattr(
        "osw.service.ops.files.WikiFileController", _real_controller_factory(fake)
    )
    return fake


@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    for var in ("OSW_ENV_FILE", "OSW_STATE_DIR"):
        monkeypatch.delenv(var, raising=False)
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("OSW_ENV_FILE", str(empty))
    monkeypatch.setenv("OSW_DOMAIN", "wiki.example.org")
    monkeypatch.setenv("OSW_USERNAME", "u")
    monkeypatch.setenv("OSW_PASSWORD", "p")
    monkeypatch.setenv("OSW_STATE_DIR", str(tmp_path / "state"))
    config.reset()
    yield
    config.reset()


def _mcp_upload(fake, **kwargs):
    ctx = Context(
        Settings(domain="wiki.example.org", username="u", password="p"),
        Policy(errors_as_dicts=True),
        osw=fake,
        ledger=MagicMock(),
    )
    content = base64.b64encode(b"data").decode("ascii")
    return bind(REGISTRY["upload_file_content"], ctx)(
        "File:old_name.txt", content, name="new_name.txt", **kwargs
    )


def test_cli_and_mcp_refuse_a_metadata_conflict_the_same_way(
    monkeypatch, cli_env, tmp_path
):
    src = tmp_path / "src" / "new_name.txt"
    src.parent.mkdir()
    src.write_bytes(b"data")

    fake = _cli_fake(monkeypatch, _stored_jsondata())
    cli = CliRunner(mix_stderr=False).invoke(
        app,
        [
            "file",
            "upload",
            str(src),
            "--target-title",
            "File:old_name.txt",
            "--name",
            "new_name.txt",
            "--no-overwrite-meta",
        ],
    )
    cli_message = " ".join(cli.stderr.split())
    cli_upload_calls = fake.mw_site.upload.call_count
    cli_store_calls = fake.store_entity.call_count

    fake = _cli_fake(monkeypatch, _stored_jsondata())
    mcp = _mcp_upload(fake, overwrite_meta=False)
    mcp_message = " ".join(str(mcp).split())

    assert cli.exit_code == 3, cli.stderr
    assert "ValidationError" in cli.stderr
    assert "ValidationError" in str(mcp)
    start = "'File:old_name.txt' already has different metadata"
    refusal = cli_message[cli_message.index(start) :]
    assert refusal.startswith(start)
    assert "name: stored 'old_name', new 'new_name'" in refusal
    assert "label: stored 'Old label', new 'new_name.txt'" in refusal
    assert "overwrite_meta=true" in refusal
    # the same sentence reaches the MCP client
    assert refusal in mcp_message
    assert (cli_upload_calls, cli_store_calls) == (0, 0)
    assert fake.mw_site.upload.call_count == 0
    assert fake.store_entity.call_count == 0
    assert str(tmp_path) not in str(mcp)


def test_cli_and_mcp_keep_the_uuid_on_a_default_reupload(
    monkeypatch, cli_env, tmp_path
):
    src = tmp_path / "src" / "new_name.txt"
    src.parent.mkdir()
    src.write_bytes(b"data")

    fake = _cli_fake(monkeypatch, _stored_jsondata())
    cli = CliRunner(mix_stderr=False).invoke(
        app, ["file", "upload", str(src), "--target-title", "File:old_name.txt"]
    )
    assert cli.exit_code == 0, cli.stderr
    cli_entity = _stored(fake)

    fake = _cli_fake(monkeypatch, _stored_jsondata())
    mcp = _mcp_upload(fake)
    assert mcp["title"] == "File:old_name.txt"
    assert str(tmp_path) not in str(mcp)
    mcp_entity = _stored(fake)

    for entity in (cli_entity, mcp_entity):
        assert str(entity.uuid) == STORED_UUID
        assert entity.name == "new_name"
        assert not entity.description


def test_upload_from_dir_refusal_names_no_absolute_path(monkeypatch, tmp_path):
    files_path = tmp_path / "files"
    files_path.mkdir()
    (files_path / "new_name.txt").write_bytes(b"data")
    fake = _fake_osw_with_stored(_stored_jsondata())
    monkeypatch.setattr(
        "osw.service.ops.files_dir.WikiFileController", _real_controller_factory(fake)
    )
    ctx = Context(
        Settings(
            domain="wiki.example.org",
            username="u",
            password="p",
            files_dir=str(files_path),
        ),
        Policy(errors_as_dicts=True),
        osw=fake,
        ledger=MagicMock(),
    )

    result = bind(REGISTRY["upload_file_from_dir"], ctx)(
        "new_name.txt", title="File:old_name.txt", overwrite_meta=False
    )

    assert "overwrite_meta=true" in str(result)
    assert str(tmp_path) not in str(result)
    fake.mw_site.upload.assert_not_called()
    fake.store_entity.assert_not_called()


def test_write_file_text_threads_overwrite_meta(monkeypatch):
    fake = _fake_osw_with_stored(_stored_jsondata())
    monkeypatch.setattr(
        "osw.service.ops.files.WikiFileController", _real_controller_factory(fake)
    )
    ctx = Context(
        Settings(domain="wiki.example.org", username="u", password="p"),
        Policy(errors_as_dicts=True),
        osw=fake,
        ledger=MagicMock(),
    )

    result = bind(REGISTRY["write_file_text"], ctx)(
        "File:old_name.txt", "text", name="new_name.txt", overwrite_meta=False
    )

    assert "overwrite_meta=true" in str(result)
    fake.mw_site.upload.assert_not_called()
    fake.store_entity.assert_not_called()


def test_overwrite_meta_is_not_a_path_like_parameter():
    from osw.service.registry import PATH_LIKE_NAMES

    assert "overwrite_meta" not in PATH_LIKE_NAMES


def test_keep_meta_fills_in_values_the_stored_page_lacks():
    fake = _fake_osw_with_stored({"uuid": STORED_UUID, "type": ["Category:X"]})
    wf = _controller(fake, title="old_name.txt")

    wf.put(_stream("new_name.txt"), overwrite_meta=False, **NEW)

    entity = _stored(fake)
    assert str(entity.uuid) == STORED_UUID
    assert entity.name == "new_name"
    assert [label.text for label in entity.label] == ["New label"]
    assert fake.store_entity.call_args[0][0].overwrite == TRUE


def test_keep_meta_without_conflict_still_keeps_stored_values():
    fake = _fake_osw_with_stored(_stored_jsondata())
    wf = _controller(fake, title="old_name.txt")

    wf.put(_stream("new_name.txt"), overwrite_meta=False, **SAME)

    entity = _stored(fake)
    assert entity.name == "old_name"
    assert [label.text for label in entity.label] == ["Old label"]
    assert fake.store_entity.call_args[0][0].overwrite == TRUE
