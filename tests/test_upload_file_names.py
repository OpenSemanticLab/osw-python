"""Parsing of a local file name for an upload (osw.service.filenames)."""

import pytest

from osw.service.filenames import (
    ParsedFileName,
    parse_upload_file_name,
    plan_upload,
)
from osw.service.filetransfer import upload_from_file
from tests.test_wiki_file_put_meta import (
    _controller,
    _fake_osw,
    _fake_osw_with_stored,
    _stored,
    _stored_jsondata,
)

OSW_ID = "OSW02a0e8a917594129b3b8f2f48e2c3f7f"


@pytest.mark.parametrize(
    "file_name, expected",
    [
        (
            f"My_textfile_{OSW_ID}.txt",
            ParsedFileName(f"{OSW_ID}.txt", "My_textfile"),
        ),
        (
            f"drawing_{OSW_ID}.drawio.png",
            ParsedFileName(f"{OSW_ID}.drawio.png", "drawing"),
        ),
        (f"{OSW_ID}.txt", ParsedFileName(f"{OSW_ID}.txt", None)),
        (f"{OSW_ID}", ParsedFileName(OSW_ID, None)),
        ("photo.png", None),
        ("My_textfile.txt", None),
        # a bare uuid has no prefix, so it is not an OSW-ID
        ("02a0e8a917594129b3b8f2f48e2c3f7f.txt", None),
        # too short
        ("name_OSW02a0e8a9.txt", None),
    ],
)
def test_parse_upload_file_name(file_name, expected):
    assert parse_upload_file_name(file_name) == expected


def test_plan_does_not_ask_for_the_page_unless_the_name_is_an_osw_id():
    def boom(_):
        raise AssertionError("page_exists must not be called")

    plan_upload("photo.png", None, None, boom)
    plan_upload(f"n_{OSW_ID}.txt", None, None, boom)
    plan_upload(f"{OSW_ID}.txt", "File:OSWx.txt", None, boom)


def _no_call(what):
    def boom(_):
        raise AssertionError(f"{what} must not be called")

    return boom


# -- the upload name decides the default label ---------------------------------


@pytest.mark.parametrize(
    "file_name, upload_name",
    [
        (f"My_textfile_{OSW_ID}.txt", "My_textfile.txt"),
        (f"drawing_{OSW_ID}.drawio.png", "drawing.drawio.png"),
    ],
)
def test_plan_uploads_name_and_osw_id_under_the_local_file_name(file_name, upload_name):
    plan = plan_upload(file_name, None, None, _no_call("page_exists"))

    # no explicit name: the controller derives the default name and label
    assert plan.upload_name is None
    assert "name" not in plan.controller_kwargs


def test_plan_with_title_uploads_name_and_osw_id_under_the_local_file_name():
    plan = plan_upload(
        f"My_textfile_{OSW_ID}.txt", "File:OSWx.txt", None, _no_call("page_exists")
    )

    assert plan.upload_name is None
    assert plan.controller_kwargs == {"title": "OSWx.txt", "namespace": "File"}


def test_plan_explicit_name_wins_over_the_name_part():
    plan = plan_upload(f"My_textfile_{OSW_ID}.txt", None, "mine.txt", _no_call("x"))

    assert plan.upload_name == "mine.txt"
    assert "name" not in plan.controller_kwargs


# -- an OSW-ID alone keeps the stored name of its existing page -----------------


@pytest.mark.parametrize("title", [None, f"File:{OSW_ID}.txt"])
def test_plan_osw_id_alone_keeps_the_stored_name(title):
    asked = []
    plan = plan_upload(
        f"{OSW_ID}.txt",
        title,
        None,
        lambda full: True,
        lambda full: asked.append(full) or "My_textfile",
    )

    assert asked == [f"File:{OSW_ID}.txt"]
    assert plan.controller_kwargs["name"] == "My_textfile"
    assert plan.upload_name is None
    assert "uuid" not in plan.controller_kwargs


def test_plan_osw_id_alone_without_stored_name_uses_the_file_name():
    plan = plan_upload(f"{OSW_ID}.txt", None, None, lambda full: True, lambda f: None)

    assert "name" not in plan.controller_kwargs
    assert plan.upload_name is None


def test_plan_osw_id_alone_with_explicit_name_does_not_read_the_stored_name():
    plan = plan_upload(
        f"{OSW_ID}.txt", None, "mine", lambda full: True, _no_call("stored_name")
    )

    assert plan.upload_name == "mine"
    assert "name" not in plan.controller_kwargs


def test_plan_osw_id_alone_for_missing_page_does_not_read_the_stored_name():
    plan = plan_upload(
        f"{OSW_ID}.txt", None, None, lambda full: False, _no_call("stored_name")
    )

    assert str(plan.controller_kwargs["uuid"]) == (
        "02a0e8a9-1759-4129-b3b8-f2f48e2c3f7f"
    )
    assert plan.upload_name is None


# -- end to end through WikiFileController.put() ------------------------------


def _upload(tmp_path, fake, file_name, exists, stored=None, **kwargs):
    src = tmp_path / file_name
    src.write_bytes(b"data")
    plan = plan_upload(file_name, None, None, lambda full: exists, lambda f: stored)
    wf = _controller(fake, **plan.controller_kwargs)
    upload_from_file(wf, src, plan.upload_name, **kwargs)
    return _stored(fake)


def test_new_page_from_name_and_osw_id_gets_a_label_without_the_osw_id(tmp_path):
    entity = _upload(tmp_path, _fake_osw(), f"My_textfile_{OSW_ID}.txt", False)

    assert entity.name == "MyTextfileTxt"
    assert [label.text for label in entity.label] == ["My_textfile.txt"]


def test_osw_id_alone_reupload_keeps_name_and_label(tmp_path):
    fake = _fake_osw_with_stored(_stored_jsondata())

    entity = _upload(
        tmp_path, fake, f"{OSW_ID}.txt", True, stored="old_name", overwrite=True
    )

    assert entity.name == "old_name"
    assert [label.text for label in entity.label] == ["Old label"]
    assert fake.mw_site.upload.called


def test_osw_id_alone_reupload_fills_a_placeholder_label_with_the_name(tmp_path):
    fake = _fake_osw_with_stored(
        _stored_jsondata(label=[{"text": "Unnamed file", "lang": "en"}])
    )

    entity = _upload(
        tmp_path, fake, f"{OSW_ID}.txt", True, stored="old_name", overwrite=True
    )

    assert entity.name == "old_name"
    assert [label.text for label in entity.label] == ["old_name.txt"]


def test_osw_id_alone_reupload_still_needs_overwrite(tmp_path):
    from osw.service import errors

    fake = _fake_osw_with_stored(_stored_jsondata())

    with pytest.raises(errors.ValidationError, match="overwrite is false"):
        _upload(tmp_path, fake, f"{OSW_ID}.txt", True, stored="old_name")
    assert not fake.mw_site.upload.called


def test_osw_id_alone_reupload_keeps_a_stored_name_with_a_dot(tmp_path):
    fake = _fake_osw_with_stored(_stored_jsondata(name="report_v1.2"))

    entity = _upload(
        tmp_path, fake, f"{OSW_ID}.txt", True, stored="report_v1.2", overwrite=True
    )

    assert entity.name == "report_v1.2"
    assert [label.text for label in entity.label] == ["Old label"]


# -- one uuid, one File page; the name never carries the suffix -----------------


def _fake_txt_page(name="old_name"):
    """File:<OSW-ID>.txt exists and holds the uuid; no other page exists."""
    from unittest.mock import MagicMock

    txt = f"File:{OSW_ID}.txt"
    page = MagicMock()
    page.exists = True
    page.get_slot_content.return_value = _stored_jsondata(
        uuid="02a0e8a9-1759-4129-b3b8-f2f48e2c3f7f", name=name
    )
    missing = MagicMock()
    missing.exists = False
    missing.get_slot_content.return_value = None
    fake = _fake_osw()

    def get_page(param):
        result = MagicMock()
        result.pages = [page if param.titles == [txt] else missing]
        return result

    fake.site.get_page.side_effect = get_page
    fake.site.semantic_search.return_value = [txt]
    return fake


def _upload_as(tmp_path, fake, file_name, name=None, title=None, **kwargs):
    src = tmp_path / file_name
    src.write_bytes(b"data")
    plan = plan_upload(file_name, title, name, lambda full: True, lambda f: None)
    wf = _controller(fake, **plan.controller_kwargs)
    upload_from_file(wf, src, plan.upload_name, **kwargs)
    return wf


@pytest.mark.parametrize("overwrite", [False, True])
def test_another_suffix_for_an_osw_id_is_refused(tmp_path, overwrite):
    from osw.service import errors

    fake = _fake_txt_page()

    with pytest.raises(errors.ValidationError) as exc_info:
        _upload_as(tmp_path, fake, f"x_{OSW_ID}.csv", overwrite=overwrite)

    assert f"File:{OSW_ID}.txt" in str(exc_info.value)
    assert not fake.mw_site.upload.called
    assert not fake.store_entity.called


def test_the_same_suffix_for_an_osw_id_still_updates_the_page(tmp_path):
    fake = _fake_txt_page(name="XTxt")

    _upload_as(tmp_path, fake, f"x_{OSW_ID}.txt", overwrite=True)

    assert fake.mw_site.upload.call_args.kwargs["filename"] == f"{OSW_ID}.txt"
    assert fake.store_entity.called


def test_a_name_replaces_the_stored_name_and_the_title_keeps_its_suffix(tmp_path):
    fake = _fake_txt_page()

    _upload_as(
        tmp_path,
        fake,
        f"a_{OSW_ID}.txt",
        name="NewName",
        overwrite=True,
        overwrite_meta=True,
    )

    assert fake.mw_site.upload.call_args.kwargs["filename"] == f"{OSW_ID}.txt"
    assert _stored(fake).name == "NewName"


def test_the_stored_name_as_name_without_overwrite_meta_is_not_refused(tmp_path):
    fake = _fake_txt_page(name="Kept")

    _upload_as(tmp_path, fake, f"a_{OSW_ID}.txt", name="Kept", overwrite=True)

    assert fake.mw_site.upload.called
    assert _stored(fake).name == "Kept"


def test_the_default_name_of_a_new_upload_is_the_pascal_case_file_name(tmp_path):
    fake = _fake_osw()

    wf = _upload_as(tmp_path, fake, "ReUse Mainpage.png")

    assert fake.mw_site.upload.call_args.kwargs["filename"].endswith(".png")
    assert wf.title.endswith(".png")
    assert _stored(fake).name == "ReuseMainpagePng"
    assert [label.text for label in _stored(fake).label] == ["ReUse Mainpage.png"]


def test_a_given_name_of_a_new_upload_does_not_change_the_suffix(tmp_path):
    fake = _fake_osw()

    wf = _upload_as(tmp_path, fake, "photo.png", name="Photo")

    assert fake.mw_site.upload.call_args.kwargs["filename"].endswith(".png")
    assert wf.title.endswith(".png")
    assert _stored(fake).name == "Photo"
