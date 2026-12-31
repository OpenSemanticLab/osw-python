"""Unit tests for the metadata a WikiFileController.put() writes.

Offline: the wiki is a MagicMock that records the upload and the stored entity.
"""

import base64
import re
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
    page = MagicMock()
    page.exists = page_exists
    page.get_slot_content.return_value = None
    fake.site.get_page.return_value.pages = [page]
    fake.mw_site.upload.return_value = {"result": "Success"}
    # no other page holds the uuid, unless a test says so
    fake.site.semantic_search.return_value = []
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


@pytest.mark.parametrize("overwrite", [FALSE, None])
def test_unset_or_false_overwrite_with_overwrite_meta_true_is_a_contradiction(
    overwrite,
):
    fake = _fake_osw_with_stored(_stored_jsondata())

    message = _refused(fake, overwrite=overwrite, overwrite_meta=True)

    assert "overwrite=false" in message
    assert "overwrite_meta=true" in message


def test_overwrite_true_with_overwrite_meta_true_replaces_metadata_keeps_uuid():
    fake = _fake_osw_with_stored(_stored_jsondata(description=[{"text": "Kept"}]))

    _put(fake, overwrite=TRUE, overwrite_meta=True)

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
    [
        (TRUE, None),
        (TRUE, True),
        (TRUE, False),
        (FALSE, None),
        (FALSE, True),
        (FALSE, False),
    ],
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
        "File:old_name.txt", content, name="new_name", overwrite=True, **kwargs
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
            "--overwrite",
            "--name",
            "new_name",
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
    assert "label:" not in refusal  # no label given, so none can conflict
    assert "overwrite_meta=true" in refusal
    # the same sentence reaches the MCP client
    assert refusal in mcp_message
    assert (cli_upload_calls, cli_store_calls) == (0, 0)
    assert fake.mw_site.upload.call_count == 0
    assert fake.store_entity.call_count == 0
    assert str(tmp_path) not in str(mcp)


def test_cli_and_mcp_keep_the_uuid_when_replacing_metadata(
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
            "--overwrite",
            "--overwrite-meta",
            "--name",
            "new_name",
        ],
    )
    assert cli.exit_code == 0, cli.stderr
    cli_entity = _stored(fake)

    fake = _cli_fake(monkeypatch, _stored_jsondata())
    mcp = _mcp_upload(fake, overwrite_meta=True)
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
        "new_name.txt",
        title="File:old_name.txt",
        name="new_name",
        overwrite=True,
        overwrite_meta=False,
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
        "File:old_name.txt",
        "text",
        name="new_name.txt",
        overwrite=True,
        overwrite_meta=False,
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

    wf.put(_stream("new_name.txt"), overwrite=TRUE, overwrite_meta=False, **NEW)

    entity = _stored(fake)
    assert str(entity.uuid) == STORED_UUID
    assert entity.name == "new_name"
    assert [label.text for label in entity.label] == ["New label"]
    assert fake.store_entity.call_args[0][0].overwrite == TRUE


def test_keep_meta_without_conflict_still_keeps_stored_values():
    fake = _fake_osw_with_stored(_stored_jsondata())
    wf = _controller(fake, title="old_name.txt")

    wf.put(_stream("new_name.txt"), overwrite=TRUE, overwrite_meta=False, **SAME)

    entity = _stored(fake)
    assert entity.name == "old_name"
    assert [label.text for label in entity.label] == ["Old label"]
    assert fake.store_entity.call_args[0][0].overwrite == TRUE


# -- the label option ----------------------------------------------------------


def _label_texts(entity):
    return sorted((label.lang, label.text) for label in entity.label)


def _cli_upload(tmp_path, *args):
    src = tmp_path / "src" / "new_name.txt"
    src.parent.mkdir(exist_ok=True)
    src.write_bytes(b"data")
    return CliRunner(mix_stderr=False).invoke(
        app,
        [
            "file",
            "upload",
            str(src),
            "--target-title",
            "File:old_name.txt",
            "--overwrite",
            *args,
        ],
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--label", "Foto"], [("en", "Foto")]),
        (["--label", "de=Foto"], [("de", "Foto")]),
        (
            ["--label", "de=Foto", "--label", "en=Photo"],
            [("de", "Foto"), ("en", "Photo")],
        ),
        (["--label", "DE=Foto"], [("en", "DE=Foto")]),
        (["--label", "a=b=c"], [("en", "a=b=c")]),
    ],
)
def test_cli_label_option_parsing(monkeypatch, cli_env, tmp_path, args, expected):
    fake = _cli_fake(monkeypatch, None, page_exists=False)

    result = _cli_upload(tmp_path, *args)

    assert result.exit_code == 0, result.stderr
    assert _label_texts(_stored(fake)) == expected


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        (["--label", "de="], "empty"),
        (["--label", "fr=Photo"], "not supported"),
        (["--label", ""], "empty"),
        (["--label", "de=Foto", "--label", "de=Bild"], "more than once"),
        (["--label", "Foto", "--label", "en=Photo"], "more than once"),
    ],
)
def test_cli_label_option_refuses_bad_input(
    monkeypatch, cli_env, tmp_path, args, fragment
):
    fake = _cli_fake(monkeypatch, None, page_exists=False)

    result = _cli_upload(tmp_path, *args)

    assert result.exit_code == 3, result.stderr
    assert "ValidationError" in result.stderr
    assert fragment in " ".join(result.stderr.split())
    fake.mw_site.upload.assert_not_called()


def _mcp_ctx(fake, **settings):
    return Context(
        Settings(domain="wiki.example.org", username="u", password="p", **settings),
        Policy(errors_as_dicts=True),
        osw=fake,
        ledger=MagicMock(),
    )


@pytest.mark.parametrize(
    ("labels", "fragment"),
    [
        ([{"text": "Foto", "lang": "DE"}], "not a valid label language"),
        ([{"text": "Foto", "lang": "d"}], "not a valid label language"),
        ([{"text": "Foto", "lang": "deutsch"}], "not a valid label language"),
        ([{"text": " ", "lang": "de"}], "empty"),
        ([{"text": "a", "lang": "de"}, {"text": "b", "lang": "de"}], "more than once"),
        ([{"text": "a"}, {"text": "b", "lang": "en"}], "more than once"),
    ],
)
def test_mcp_labels_are_validated(monkeypatch, labels, fragment):
    fake = _fake_osw_with_stored(None, page_exists=False)
    monkeypatch.setattr(
        "osw.service.ops.files.WikiFileController", _real_controller_factory(fake)
    )
    content = base64.b64encode(b"data").decode("ascii")

    result = bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        "File:new.txt", content, labels=labels
    )

    assert result["type"] == "ValidationError"
    assert fragment in result["error"]
    fake.mw_site.upload.assert_not_called()


def test_mcp_labels_set_the_label(monkeypatch):
    fake = _fake_osw_with_stored(None, page_exists=False)
    monkeypatch.setattr(
        "osw.service.ops.files.WikiFileController", _real_controller_factory(fake)
    )
    content = base64.b64encode(b"data").decode("ascii")

    bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        "File:new.txt",
        content,
        labels=[{"text": "Foto", "lang": "de"}, {"text": "Photo"}],
    )

    assert _label_texts(_stored(fake)) == [("de", "Foto"), ("en", "Photo")]


def test_write_file_text_accepts_labels(monkeypatch):
    fake = _fake_osw_with_stored(None, page_exists=False)
    monkeypatch.setattr(
        "osw.service.ops.files.WikiFileController", _real_controller_factory(fake)
    )

    bind(REGISTRY["write_file_text"], _mcp_ctx(fake))(
        "File:new.txt", "text", labels=[{"text": "Foto", "lang": "de"}]
    )

    assert _label_texts(_stored(fake)) == [("de", "Foto")]


def test_upload_from_dir_accepts_labels(monkeypatch, tmp_path):
    files_path = tmp_path / "files"
    files_path.mkdir()
    (files_path / "new.txt").write_bytes(b"data")
    fake = _fake_osw_with_stored(None, page_exists=False)
    monkeypatch.setattr(
        "osw.service.ops.files_dir.WikiFileController", _real_controller_factory(fake)
    )

    result = bind(
        REGISTRY["upload_file_from_dir"], _mcp_ctx(fake, files_dir=str(files_path))
    )("new.txt", title="File:new.txt", labels=[{"text": "Foto", "lang": "de"}])

    assert _label_texts(_stored(fake)) == [("de", "Foto")]
    assert str(tmp_path) not in str(result)


def test_label_option_is_a_conflict_under_overwrite_meta_false(
    monkeypatch, cli_env, tmp_path
):
    # stored name matches, so only the label option can conflict
    stored = _stored_jsondata(name="new_name")
    fake = _cli_fake(monkeypatch, stored)

    cli = _cli_upload(tmp_path, "--no-overwrite-meta", "--label", "de=Foto")
    cli_message = " ".join(cli.stderr.split())
    cli_calls = (fake.mw_site.upload.call_count, fake.store_entity.call_count)

    fake = _cli_fake(monkeypatch, stored)
    content = base64.b64encode(b"data").decode("ascii")
    mcp = bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        "File:old_name.txt",
        content,
        name="new_name.txt",
        overwrite=True,
        overwrite_meta=False,
        labels=[{"text": "Foto", "lang": "de"}],
    )

    assert cli.exit_code == 3, cli.stderr
    assert "label: stored 'Old label', new 'Foto'" in cli_message
    assert "label: stored 'Old label', new 'Foto'" in mcp["error"]
    assert "--label" in mcp["error"] and "labels" in mcp["error"]
    assert cli_calls == (0, 0)
    assert fake.mw_site.upload.call_count == 0
    assert fake.store_entity.call_count == 0
    assert str(tmp_path) not in str(mcp)


def test_label_option_equal_to_the_stored_label_is_no_conflict(
    monkeypatch, cli_env, tmp_path
):
    fake = _cli_fake(monkeypatch, _stored_jsondata(name="new_name"))

    result = _cli_upload(tmp_path, "--no-overwrite-meta", "--label", "Old label")

    assert result.exit_code == 0, result.stderr
    assert _label_texts(_stored(fake)) == [("en", "Old label")]


def test_label_option_replaces_the_label_under_overwrite_meta_true(
    monkeypatch, cli_env, tmp_path
):
    fake = _cli_fake(monkeypatch, _stored_jsondata())

    result = _cli_upload(tmp_path, "--overwrite-meta", "--label", "de=Foto")

    assert result.exit_code == 0, result.stderr
    assert _label_texts(_stored(fake)) == [("de", "Foto")]
    assert str(_stored(fake).uuid) == STORED_UUID


def test_labels_is_not_a_path_like_parameter():
    from osw.service.registry import PATH_LIKE_NAMES

    assert "labels" not in PATH_LIKE_NAMES


# -- no label given on an existing page, overwrite_meta=false -----------------


def _put_without_label(jsondata):
    fake = _fake_osw_with_stored(jsondata)
    wf = _controller(fake, title="old_name.txt")
    wf.put(_stream("new.txt"), overwrite=TRUE, name="old_name")
    fake.mw_site.upload.assert_called_once()
    return _stored(fake)


def test_no_label_given_keeps_the_stored_label_without_conflict():
    entity = _put_without_label(_stored_jsondata())

    assert [label.text for label in entity.label] == ["Old label"]


def test_no_label_given_replaces_the_unnamed_file_placeholder():
    entity = _put_without_label(
        _stored_jsondata(label=[{"text": "Unnamed file", "lang": "en"}])
    )

    assert [label.text for label in entity.label] == ["new.txt"]


def test_no_label_given_fills_in_when_the_stored_page_has_no_label():
    stored = _stored_jsondata()
    del stored["label"]

    entity = _put_without_label(stored)

    assert [label.text for label in entity.label] == ["new.txt"]


def test_a_given_label_that_differs_is_still_refused_before_upload():
    message = _refused(
        _fake_osw_with_stored(_stored_jsondata()),
        overwrite=TRUE,
        overwrite_meta=False,
        meta={"name": "old_name", "label": [model.Label(text="new.txt")]},
    )

    assert "label: stored 'Old label', new 'new.txt'" in message


# -- the approved table, one test per row ---------------------------------------


def _calls(fake):
    return fake.mw_site.upload.call_count, fake.store_entity.call_count


def test_table_row_1_new_page_stores_file_and_entity():
    fake = _fake_osw_with_stored(None, page_exists=False)

    _put(fake, overwrite=None, overwrite_meta=True, title=NEW_UUID_TITLE)

    assert _calls(fake) == (1, 1)
    assert _stored(fake).name == "new_name"


def test_table_row_2_existing_page_with_unset_overwrite_is_refused():
    fake = _fake_osw_with_stored(_stored_jsondata())

    message = _refused(fake, overwrite=None)

    assert _calls(fake) == (0, 0)
    assert "overwrite=true" in message


def test_table_row_3_unset_overwrite_with_overwrite_meta_true_is_refused():
    fake = _fake_osw_with_stored(_stored_jsondata())

    message = _refused(fake, overwrite=None, overwrite_meta=True)

    assert _calls(fake) == (0, 0)
    assert "overwrite=true" in message and "overwrite_meta=true" in message


@pytest.mark.parametrize("overwrite_meta", [None, False])
def test_table_row_4_overwrite_true_without_conflict_keeps_name_and_label(
    overwrite_meta,
):
    fake = _fake_osw_with_stored(_stored_jsondata())

    _put(fake, overwrite=TRUE, overwrite_meta=overwrite_meta, meta=SAME)

    assert _calls(fake) == (1, 1)
    entity = _stored(fake)
    assert entity.name == "old_name"
    assert [label.text for label in entity.label] == ["Old label"]
    assert str(entity.uuid) == STORED_UUID


@pytest.mark.parametrize("overwrite_meta", [None, False])
def test_table_row_5_overwrite_true_with_a_conflict_is_refused(overwrite_meta):
    fake = _fake_osw_with_stored(_stored_jsondata())

    message = _refused(fake, overwrite=TRUE, overwrite_meta=overwrite_meta)

    assert _calls(fake) == (0, 0)
    assert "overwrite_meta=true" in message


def test_table_row_6_overwrite_meta_true_replaces_name_and_label_keeps_uuid():
    fake = _fake_osw_with_stored(_stored_jsondata())

    _put(fake, overwrite=TRUE, overwrite_meta=True)

    assert _calls(fake) == (1, 1)
    entity = _stored(fake)
    assert entity.name == "new_name"
    assert [label.text for label in entity.label] == ["New label"]
    assert str(entity.uuid) == STORED_UUID


# -- the suffix must match the existing page ------------------------------------


def _put_suffix(fake, stream_name, *, overwrite=TRUE, overwrite_meta=None):
    wf = _controller(fake, title="old_name.txt")
    kwargs = {"overwrite": overwrite, **SAME}
    if overwrite_meta is not None:
        kwargs["overwrite_meta"] = overwrite_meta
    wf.put(_stream(stream_name), **kwargs)


def _suffix_refused(fake, overwrite_meta):
    with pytest.raises(errors.ValidationError) as exc_info:
        _put_suffix(fake, "photo.png", overwrite_meta=overwrite_meta)
    assert _calls(fake) == (0, 0)
    message = str(exc_info.value)
    assert "'.png'" in message and "'.txt'" in message
    assert "must match" in message
    return message


def test_suffix_new_page_with_another_suffix_is_stored():
    fake = _fake_osw_with_stored(None, page_exists=False)

    _put_suffix(fake, "photo.png", overwrite=FALSE)

    assert _calls(fake) == (1, 1)


def test_suffix_same_suffix_with_overwrite_meta_true_is_stored():
    fake = _fake_osw_with_stored(_stored_jsondata())

    _put_suffix(fake, "new_name.txt", overwrite_meta=True)

    assert _calls(fake) == (1, 1)


def test_suffix_differs_with_overwrite_meta_true_is_refused():
    _suffix_refused(_fake_osw_with_stored(_stored_jsondata()), True)


def test_suffix_differs_with_overwrite_meta_false_is_refused():
    _suffix_refused(_fake_osw_with_stored(_stored_jsondata()), False)


def test_suffix_differs_with_overwrite_meta_unset_is_refused():
    _suffix_refused(_fake_osw_with_stored(_stored_jsondata()), None)


def test_suffix_comparison_ignores_case():
    fake = _fake_osw_with_stored(_stored_jsondata())

    _put_suffix(fake, "NEW_NAME.TXT", overwrite_meta=True)

    assert _calls(fake) == (1, 1)


def test_cli_refuses_a_suffix_mismatch_and_mcp_takes_the_suffix_from_the_title(
    monkeypatch, cli_env, tmp_path
):
    src = tmp_path / "src" / "photo.png"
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
            "--overwrite",
            "--overwrite-meta",
        ],
    )
    cli_message = " ".join(cli.stderr.split())
    assert _calls(fake) == (0, 0)

    fake = _cli_fake(monkeypatch, _stored_jsondata())
    content = base64.b64encode(b"data").decode("ascii")
    mcp = bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        "File:old_name.txt",
        content,
        name="photo.png",
        overwrite=True,
        overwrite_meta=True,
    )

    assert cli.exit_code == 3, cli.stderr
    assert "ValidationError" in cli.stderr
    assert "must match" in cli_message
    # a name never sets the suffix, so the title's suffix is kept
    assert "error" not in mcp, mcp
    assert fake.mw_site.upload.call_args.kwargs["filename"] == "old_name.txt"
    assert _stored(fake).name == "photo.png"
    assert str(tmp_path) not in str(mcp)


# -- the CLI app builds ---------------------------------------------------------


@pytest.mark.parametrize("command", ["upload", "write"])
def test_cli_file_commands_build_and_show_the_label_option(command):
    """typer raises while building a command whose option type it cannot map."""
    result = CliRunner(mix_stderr=False).invoke(app, ["file", command, "--help"])

    assert result.exit_code == 0, result.stderr
    # CI prints the help with color codes; compare the visible text only.
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "--label" in text
    assert "[LANG=]TEXT" in text


# -- one uuid, one File page ------------------------------------------------------

UUID_OSW_ID = "OSW02a0e8a917594129b3b8f2f48e2c3f7f"
UUID_OF_OSW_ID = "02a0e8a9-1759-4129-b3b8-f2f48e2c3f7f"


def _fake_osw_txt_holds_uuid():
    """No page '<OSW-ID>.csv' yet, but File:<OSW-ID>.txt holds the uuid."""
    fake = _fake_osw_with_stored(None, page_exists=False)
    fake.site.semantic_search.return_value = [f"File:{UUID_OSW_ID}.txt"]
    return fake


@pytest.mark.parametrize("overwrite", [TRUE, FALSE])
def test_a_new_title_is_refused_while_another_page_holds_the_uuid(overwrite):
    fake = _fake_osw_txt_holds_uuid()
    wf = _controller(fake, title=f"{UUID_OSW_ID}.csv")

    with pytest.raises(errors.ValidationError) as exc_info:
        wf.put(_stream("data.csv"), overwrite=overwrite)

    assert f"File:{UUID_OSW_ID}.txt" in str(exc_info.value)
    assert _calls(fake) == (0, 0)


def test_mcp_upload_to_a_new_title_is_refused_while_another_page_holds_the_uuid(
    monkeypatch,
):
    fake = _cli_fake(monkeypatch, None, page_exists=False)
    fake.site.semantic_search.return_value = [f"File:{UUID_OSW_ID}.txt"]
    content = base64.b64encode(b"data").decode("ascii")

    result = bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        f"File:{UUID_OSW_ID}.csv", content, overwrite=True
    )

    assert "error" in result, result
    assert result["type"] == "ValidationError"
    assert f"File:{UUID_OSW_ID}.txt" in result["error"]
    assert _calls(fake) == (0, 0)


# -- name never carries the suffix --------------------------------------------------


def test_mcp_upload_stores_the_given_name_and_keeps_the_page_suffix(monkeypatch):
    fake = _cli_fake(monkeypatch, None, page_exists=False)
    content = base64.b64encode(b"data").decode("ascii")

    result = bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        f"File:{UUID_OSW_ID}.png", content, name="Photo"
    )

    assert "error" not in result, result
    assert _stored(fake).name == "Photo"


def _put_label(fake, label, **kwargs):
    wf = _controller(fake, title="plain.png")
    wf.put(
        _stream("photo.png"),
        overwrite=kwargs.pop("overwrite", FALSE),
        label=[model.Label(text=label)],
        **kwargs,
    )


def test_a_new_upload_refuses_a_label_with_another_suffix():
    fake = _fake_osw()

    with pytest.raises(errors.ValidationError) as exc_info:
        _put_label(fake, "Foto.jpg")

    message = str(exc_info.value)
    assert "label" in message and "suffix" in message
    assert _calls(fake) == (0, 0)


@pytest.mark.parametrize(
    "label",
    [
        "Foto",
        "Version 2.1",
        "Foto.png",
        "Dr. Smith",
        "Fig. 3 overview",
        "e.g. sample",
    ],
)
def test_a_new_upload_accepts_a_label_without_the_suffix_or_with_it(label):
    fake = _fake_osw()

    _put_label(fake, label)

    assert _calls(fake) == (1, 1)


def test_an_existing_page_refuses_a_label_with_another_suffix():
    fake = _fake_osw_with_stored(_stored_jsondata())
    wf = _controller(fake, title=f"{UUID_OSW_ID}.png")

    with pytest.raises(errors.ValidationError) as exc_info:
        wf.put(
            _stream("photo.png"),
            overwrite=TRUE,
            overwrite_meta=True,
            label=[model.Label(text="Foto.jpg")],
        )

    assert "label" in str(exc_info.value)
    assert _calls(fake) == (0, 0)


# -- an existing page does not drift its name --------------------------------------


def _mcp_upload_osw_id_only(fake):
    content = base64.b64encode(b"data").decode("ascii")
    return bind(REGISTRY["upload_file_content"], _mcp_ctx(fake))(
        f"File:{UUID_OSW_ID}.txt", content, overwrite=True, overwrite_meta=True
    )


def test_mcp_osw_id_only_title_keeps_the_stored_name_with_overwrite_meta(
    monkeypatch,
):
    stored_name = "report_v1.2"
    fake = _cli_fake(monkeypatch, _stored_jsondata(name=stored_name))

    result = _mcp_upload_osw_id_only(fake)

    assert "error" not in result, result
    assert _stored(fake).name == stored_name
    # a second upload starts from what the first one stored
    again = _cli_fake(monkeypatch, _stored_jsondata(name=_stored(fake).name))

    result = _mcp_upload_osw_id_only(again)

    assert "error" not in result, result
    assert _stored(again).name == stored_name


def test_cli_name_and_osw_id_file_replaces_the_name_with_overwrite_meta(
    monkeypatch, cli_env, tmp_path
):
    src = tmp_path / "src" / f"x_{UUID_OSW_ID}.txt"
    src.parent.mkdir()
    src.write_bytes(b"data")
    fake = _cli_fake(monkeypatch, _stored_jsondata(name="old_name"))

    cli = CliRunner(mix_stderr=False).invoke(
        app,
        ["file", "upload", str(src), "--overwrite", "--overwrite-meta"],
    )

    assert cli.exit_code == 0, cli.stderr
    assert _stored(fake).name == "XTxt"


def test_express_upload_to_a_new_title_is_refused_while_another_page_holds_the_uuid(
    tmp_path,
):
    from osw.express import OswExpress, UploadFileResult

    src = tmp_path / "data.csv"
    src.write_bytes(b"a,b")
    fake = _fake_osw_txt_holds_uuid()
    # a session the model accepts, with the calls going to the recording fake
    express = OswExpress.construct()
    for attr in ("site", "mw_site", "store_entity"):
        express.__dict__[attr] = getattr(fake, attr)

    with pytest.raises(errors.ValidationError) as exc_info:
        UploadFileResult(
            source=src,
            url_or_title=f"File:{UUID_OSW_ID}.csv",
            osw_express=express,
            overwrite=OverwriteOptions.true,
        )

    assert f"File:{UUID_OSW_ID}.txt" in str(exc_info.value)
    assert _calls(fake) == (0, 0)
