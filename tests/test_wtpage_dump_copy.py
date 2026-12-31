"""Characterization tests of WtPage.dump and WtPage.copy.

They pin the observable behaviour (files written, the returned package page, the
API calls of the edit) on real ``WtPage`` objects over a fake ``mw_site``, so the
shared code behind both methods can move without a change of behaviour.
"""

import json
import os
import urllib.parse

import mwclient.errors
import pytest

from osw.model.page_package import PagePackagePage
from osw.wtsite import SLOTS, WtPage, WtSite
from tests.wtpage_fakes import FakeMwSite, make_wtsite

HOST = "dst.example.invalid"
SRC_HOST = "src.example.invalid"


def _page(mw, title):
    return WtPage(make_wtsite(mw), title)


def _tree(root):
    """Relative posix path -> bytes of every file below ``root``.

    Slot files are text written in text mode, so the line ends are normalised
    (Windows writes CRLF).
    """
    found = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                data = f.read()
            if ".slot_" in name:
                data = data.replace(b"\r\n", b"\n")
            found[os.path.relpath(path, root).replace(os.sep, "/")] = data
    return found


def _dump(mw, title, tmp_path, **config):
    page = _page(mw, title)
    cfg = WtPage.PageDumpConfig(target_dir=tmp_path, **config)
    return page.dump(cfg), _tree(tmp_path)


# -- dump -------------------------------------------------------------------
def test_dump_default_layout_and_return_value(tmp_path):
    mw = FakeMwSite(HOST).add(
        "Item:OSW1",
        main="== h ==",
        jsondata={"name": "Label ä", "uuid": "u"},
        jsonschema={"title": "t"},
    )

    result, files = _dump(mw, "Item:OSW1", tmp_path)

    assert files == {
        "Item/OSW1.slot_main.wikitext": b"== h ==",
        "Item/OSW1.slot_jsondata.json": (
            '{\n    "name": "Label ä",\n    "uuid": "u"\n}'.encode()
        ),
        "Item/OSW1.slot_jsonschema.json": b'{\n    "title": "t"\n}',
    }
    assert result.dict(exclude_none=True) == {
        "name": "OSW1",
        "label": "Label ä",
        "namespace": "NS_ITEM",
        "urlPath": "Item/OSW1.slot_main.wikitext",
        "slots": {
            "jsondata": {"urlPath": "Item/OSW1.slot_jsondata.json"},
            "jsonschema": {"urlPath": "Item/OSW1.slot_jsonschema.json"},
        },
    }


def test_dump_without_jsondata_name_has_no_label(tmp_path):
    mw = FakeMwSite(HOST).add("Category:Foo", main="text", jsondata={"uuid": "u"})

    result, _ = _dump(mw, "Category:Foo", tmp_path)

    assert result.label is None
    assert result.namespace == "NS_CATEGORY"


def test_dump_skip_suffix_and_no_namespace_folder(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m", jsondata={"a": 1})

    result, files = _dump(
        mw,
        "Item:OSW1",
        tmp_path,
        namespace_as_folder=False,
        skip_slot_suffix_for_main=True,
    )

    assert sorted(files) == ["OSW1.slot_jsondata.json", "OSW1.wikitext"]
    assert result.urlPath == "OSW1.wikitext"
    assert result.slots["jsondata"].urlPath == "OSW1.slot_jsondata.json"


def test_dump_page_name_as_filename_uses_the_jsondata_name(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m", jsondata={"name": "My Item"})

    result, files = _dump(mw, "Item:OSW1", tmp_path, page_name_as_filename=True)

    assert sorted(files) == [
        "Item/My Item.slot_jsondata.json",
        "Item/My Item.slot_main.wikitext",
    ]
    assert result.name == "OSW1"
    assert result.urlPath == "Item/My%20Item.slot_main.wikitext"
    assert result.slots["jsondata"].urlPath == "Item/My%20Item.slot_jsondata.json"


def test_dump_page_name_as_filename_without_name_uses_the_page_name(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m")

    result, files = _dump(mw, "Item:OSW1", tmp_path, page_name_as_filename=True)

    assert sorted(files) == ["Item/OSW1.slot_main.wikitext"]
    assert result.urlPath == "Item/OSW1.slot_main.wikitext"


def test_dump_page_name_as_filename_with_a_none_name_uses_none(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m", jsondata={"name": None})

    result, files = _dump(mw, "Item:OSW1", tmp_path, page_name_as_filename=True)

    assert sorted(files) == [
        "Item/None.slot_jsondata.json",
        "Item/None.slot_main.wikitext",
    ]
    assert result.label is None


def test_dump_empty_slots_writes_every_configured_slot(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m")

    result, files = _dump(mw, "Item:OSW1", tmp_path, dump_empty_slots=True)

    assert len(files) == len(SLOTS)
    assert files["Item/OSW1.slot_footer.wikitext"] == b""
    assert files["Item/OSW1.slot_jsondata.json"] == b""
    assert set(result.slots) == set(SLOTS) - {"main"}
    assert result.urlPath == "Item/OSW1.slot_main.wikitext"


def test_dump_without_dump_empty_slots_writes_only_present_slots(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m")

    result, files = _dump(mw, "Item:OSW1", tmp_path)

    assert list(files) == ["Item/OSW1.slot_main.wikitext"]
    assert result.slots == {}


def test_dump_subpage_with_space_and_non_ascii(tmp_path):
    title = "Item:OSW1/Süb page"
    mw = FakeMwSite(HOST).add(title, main="m", jsondata={"name": "n"})

    result, files = _dump(mw, title, tmp_path)

    assert sorted(files) == [
        "Item/OSW1/Süb page.slot_jsondata.json",
        "Item/OSW1/Süb page.slot_main.wikitext",
    ]
    assert result.name == "OSW1/Süb page"
    assert result.urlPath == urllib.parse.quote("Item/OSW1/Süb page.slot_main.wikitext")
    assert result.urlPath == "Item/OSW1/S%C3%BCb%20page.slot_main.wikitext"


def test_dump_namespace_constants(tmp_path):
    cases = {
        "Plain": ("Plain", "NS_MAIN"),
        "Foo:Bar": ("Bar", "NS_FOO"),
        "Template:T": ("T", "NS_TEMPLATE"),
        "Category:A:B": ("B", "NS_CATEGORY"),
    }
    for title, (name, const) in cases.items():
        mw = FakeMwSite(HOST).add(title, main="m")
        result, _ = _dump(mw, title, tmp_path / title.replace(":", "_"))
        assert (result.name, result.namespace) == (name, const), title


def test_dump_scribunto_slot_is_a_lua_file(tmp_path):
    mw = FakeMwSite(HOST).add(
        "Module:M", main="return {}", models={"main": "Scribunto"}
    )

    result, files = _dump(mw, "Module:M", tmp_path)

    assert files == {"Module/M.slot_main.lua": b"return {}"}
    assert result.urlPath == "Module/M.slot_main.lua"


def test_dump_file_page_downloads_the_binary(tmp_path):
    title = "File:OSW1 ä.png"
    mw = FakeMwSite(HOST).add(title, main="desc", jsondata={"name": "pic"})
    mw.files["OSW1 ä.png"] = b"\x89PNG\x00\xff"

    result, files = _dump(mw, title, tmp_path)

    assert files["File/OSW1 ä.png"] == b"\x89PNG\x00\xff"
    assert files["File/OSW1 ä.png.slot_main.wikitext"] == b"desc"
    assert result.fileURLPath == "File/OSW1 ä.png"  # not url encoded
    assert result.urlPath == "File/OSW1%20%C3%A4.png.slot_main.wikitext"
    assert result.namespace == "NS_FILE"
    assert result.label == "pic"


def test_dump_file_page_downloads_through_the_api(tmp_path):
    # A session valid for api.php only gets a login page from the direct
    # file URL, so the binary must come from api.php?action=download.
    title = "File:OSW1 ä.png"
    mw = FakeMwSite(HOST).add(title, main="desc")
    mw.files["OSW1 ä.png"] = b"\x89PNG\x00\xff"
    mw.direct_download_html = True

    _, files = _dump(mw, title, tmp_path)

    assert files["File/OSW1 ä.png"] == b"\x89PNG\x00\xff"
    assert all("api.php?action=download" in url for url in mw.connection.urls)


def test_dump_file_page_title_with_query_characters(tmp_path):
    # The title goes into the api.php query, so "&", "+", "#" and "%" must be
    # encoded or the API reads another title.
    title = "File:a&b+c#d%e.png"
    mw = FakeMwSite(HOST).add(title, main="desc")
    mw.files["a&b+c#d%e.png"] = b"bin"

    _, files = _dump(mw, title, tmp_path, namespace_as_folder=False)

    assert files["a&b+c#d%e.png"] == b"bin"


def test_dump_file_page_without_namespace_folder(tmp_path):
    mw = FakeMwSite(HOST).add("File:a.png", main="d")
    mw.files["a.png"] = b"bin"

    result, files = _dump(mw, "File:a.png", tmp_path, namespace_as_folder=False)

    assert files["a.png"] == b"bin"
    assert result.fileURLPath == "a.png"


def test_dump_file_page_without_binary_raises(tmp_path):
    mw = FakeMwSite(HOST).add("File:a.png", main="d")

    with pytest.raises(Exception, match=r"File does not exist: File:a\.png"):
        _dump(mw, "File:a.png", tmp_path)

    assert not (tmp_path / "File" / "a.png").exists()


def _site_with_file(denied):
    mw = FakeMwSite(HOST)
    mw.files["a.png"] = b"bin"
    mw.denied_downloads = denied
    return mw


def test_download_file_retries_after_a_token_refresh():
    mw = _site_with_file(denied=1)
    ws = make_wtsite(mw)
    relogins = []
    ws._relogin = lambda: relogins.append(True)

    stream = ws.download_file("File:a.png")

    assert stream.read() == b"bin"
    assert relogins == []
    assert len(mw.connection.urls) == 2


def test_download_file_logs_in_again_after_a_second_denial():
    mw = _site_with_file(denied=2)
    ws = make_wtsite(mw)
    relogins = []
    ws._relogin = lambda: relogins.append(True)

    stream = ws.download_file("File:a.png")

    assert stream.read() == b"bin"
    assert relogins == [True]


def test_download_file_raises_when_the_read_stays_denied():
    mw = _site_with_file(denied=100)
    ws = make_wtsite(mw)
    ws._relogin = lambda: None

    with pytest.raises(mwclient.errors.APIError) as excinfo:
        ws.download_file("File:a.png")

    assert excinfo.value.code == "readapidenied"


def test_dump_returns_a_page_package_page(tmp_path):
    mw = FakeMwSite(HOST).add("Item:OSW1", main="m")

    result, _ = _dump(mw, "Item:OSW1", tmp_path)

    assert isinstance(result, PagePackagePage)


# -- copy -------------------------------------------------------------------
TITLE = "Item:OSW1"
SOURCE_SLOTS = {"main": "src main", "jsondata": {"name": "ä", "n": 1}}


def _source(**slots):
    mw = FakeMwSite(SRC_HOST).add(TITLE, **(slots or SOURCE_SLOTS))
    return make_wtsite(mw)


def _config(source, **kwargs):
    return WtPage.CopyPageConfig(source_site=source, existing_page=TITLE, **kwargs)


def _copy(target_mw, source=None, **kwargs):
    page = _page(target_mw, TITLE)
    config = _config(source or _source(), **kwargs)
    return page, config, page.copy(config)


def test_copy_creates_a_missing_page_with_one_edit():
    target = FakeMwSite(HOST)

    page, config, result = _copy(target)

    assert result.target_altered is True
    assert result.page is page
    assert page.title == TITLE
    assert target.calls == [
        (
            "editslots",
            {
                "token": "token",
                "title": TITLE,
                "summary": f"[bot edit] Copied from {SRC_HOST}",
                "bot": True,
                "slot_main": "src main",
                "slot_jsondata": json.dumps(
                    SOURCE_SLOTS["jsondata"], ensure_ascii=False
                ),
            },
        )
    ]
    assert config.comment == f"[bot edit] Copied from {SRC_HOST}"


def test_copy_uses_the_given_comment():
    target = FakeMwSite(HOST)

    _copy(target, comment="my comment")

    assert target.calls[0][1]["summary"] == "my comment"


def test_copy_existing_target_without_overwrite_is_skipped():
    target = FakeMwSite(HOST).add(TITLE, main="other")

    page, _, result = _copy(target, overwrite=False)

    assert result.target_altered is False
    assert result.page is page
    assert target.calls == []


def test_copy_existing_target_with_same_content_is_not_altered():
    target = FakeMwSite(HOST).add(TITLE, **SOURCE_SLOTS)

    _, _, result = _copy(target, overwrite=True)

    assert result.target_altered is False
    assert target.calls == []


def test_copy_overwrite_writes_every_source_slot_in_one_edit():
    """Only jsondata differs, but create_slot resets main too, so both are written."""
    target = FakeMwSite(HOST).add(
        TITLE, main="src main", jsondata={"name": "other", "n": 1}
    )

    _, _, result = _copy(target, overwrite=True)

    assert result.target_altered is True
    assert len(target.calls) == 1
    params = target.calls[0][1]
    assert params["slot_main"] == "src main"
    assert params["slot_jsondata"] == json.dumps(
        SOURCE_SLOTS["jsondata"], ensure_ascii=False
    )
    assert params["summary"] == f"[bot edit] Copied from {SRC_HOST}"


def test_copy_slot_only_on_the_target_counts_as_a_difference():
    target = FakeMwSite(HOST).add(TITLE, footer="only on target", **SOURCE_SLOTS)

    _, _, result = _copy(target, overwrite=True)

    assert result.target_altered is True
    assert len(target.calls) == 1
    # the target-only slot is not part of the source and is not written
    assert "slot_footer" not in target.calls[0][1]


def test_copy_slot_only_on_the_source_counts_as_a_difference():
    target = FakeMwSite(HOST).add(TITLE, main="src main")
    source = _source(main="src main", footer="new footer")

    _, _, result = _copy(target, source=source, overwrite=True)

    assert result.target_altered is True
    assert target.calls[0][1]["slot_footer"] == "new footer"


def test_copy_returns_none_when_the_source_has_no_content():
    class EmptySource(WtSite):
        def get_page_content(self, full_page_titles):
            return WtSite.GetPageContentResult(contents={})

    source = EmptySource.__new__(EmptySource)
    source._site = FakeMwSite(SRC_HOST)
    target = FakeMwSite(HOST)

    page = _page(target, TITLE)
    result = page.copy(_config(source))

    assert result is None
    assert target.calls == []
