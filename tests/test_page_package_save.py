"""Tests for the page package directory writer and save_page_package.

Offline: fake sites from ``tests.page_fakes``, files in ``tmp_path``.
"""

import json
import urllib.parse

import pytest

from osw.model.page_package import PagePackageBundle
from osw.service import errors
from osw.service.context import Policy
from osw.service.ops import pages
from osw.service.registry import REGISTRY, iter_operations
from osw.wtsite import slot_file_name, slot_file_text
from tests.page_fakes import (
    FILE,
    ITEM,
    PNG,
    SRC,
    fake_read_file_bytes,
    make_ctx,
    make_source,
)


@pytest.fixture(autouse=True)
def fake_files(monkeypatch):
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)


def _envelope(**kwargs):
    envelope, _ = pages.build_envelope(
        make_ctx(make_source()), ITEM, cap=None, **kwargs
    )
    return envelope


def test_slot_file_name_follows_dump_naming():
    assert slot_file_name("X", "jsondata", "json") == "X.slot_jsondata.json"
    assert slot_file_name("X", "main", "wikitext") == "X.slot_main.wikitext"
    assert slot_file_name("X", "main", "Scribunto") == "X.slot_main.lua"
    assert slot_file_name("X", "main", "wikitext", True) == "X.wikitext"
    assert slot_file_name("X", "jsondata", "json", True) == "X.slot_jsondata.json"
    assert slot_file_name("A/b", "main", "wikitext") == "A/b.slot_main.wikitext"
    assert slot_file_text({"a": "ä"}) == '{\n    "a": "ä"\n}'
    assert slot_file_text("text") == "text"


def test_save_package_layout(tmp_path):
    envelope = _envelope(include_files=True)
    result = pages.write_package_dir(envelope, tmp_path)

    item_name = ITEM.split(":")[1]
    file_name = FILE.split(":")[1]
    expected = {
        "packages.json",
        f"Item/{item_name}.slot_main.wikitext",
        f"Item/{item_name}.slot_jsondata.json",
        f"Item/{item_name}.slot_jsonschema.json",
        f"File/{file_name}.slot_main.wikitext",
        f"File/{file_name}.slot_jsondata.json",
        f"File/{file_name}",
    }
    assert set(result["files"]) == expected
    on_disk = {
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()
    }
    assert on_disk == expected

    # content: wikitext as is, JSON as WtPage.dump writes it, binary byte for byte
    assert (tmp_path / "Item" / f"{item_name}.slot_main.wikitext").read_text(
        encoding="utf-8"
    ) == "== Item =="
    jsondata = {"uuid": "a" * 32, "image": FILE, "n": None, "empty": []}
    assert (tmp_path / "Item" / f"{item_name}.slot_jsondata.json").read_text(
        encoding="utf-8"
    ) == json.dumps(jsondata, indent=4, ensure_ascii=False)
    assert (tmp_path / "File" / file_name).read_bytes() == PNG

    # packages.json: parses, lists the files by path, holds no content
    text = (tmp_path / "packages.json").read_text(encoding="utf-8")
    bundle = PagePackageBundle.parse_raw(text)
    (package,) = bundle.packages.values()
    assert package.version == "0.0.0" and package.baseURL == ""
    assert package.globalID == f"page-copy.{ITEM.replace(':', '_')}"
    assert SRC in package.description
    assert [p.name for p in package.pages] == [file_name, item_name]
    file_page, item_page = package.pages
    assert (
        file_page.namespace == "NS_FILE"
        and file_page.fileURLPath == f"File/{file_name}"
    )
    assert item_page.urlPath == urllib.parse.quote(
        f"Item/{item_name}.slot_main.wikitext"
    )
    assert set(item_page.slots) == {"jsondata", "jsonschema"}
    assert item_page.slots["jsondata"].urlPath == f"Item/{item_name}.slot_jsondata.json"
    assert item_page.fileURLPath is None
    raw = json.loads(text)
    assert "base64" not in text and "sha256" not in text
    for page in raw["packages"][package.globalID]["pages"]:
        assert "content" not in page and "file_content_base64" not in page
        for slot in page["slots"].values():
            assert "content" not in slot


def test_save_package_refuses_existing_files_without_overwrite(tmp_path):
    envelope = _envelope()
    pages.write_package_dir(envelope, tmp_path)
    before = (tmp_path / "packages.json").read_text(encoding="utf-8")
    (tmp_path / "packages.json").write_text("changed", encoding="utf-8")

    with pytest.raises(errors.InvalidInput):
        pages.write_package_dir(envelope, tmp_path)
    assert (tmp_path / "packages.json").read_text(encoding="utf-8") == "changed"

    pages.write_package_dir(envelope, tmp_path, overwrite=True)
    assert (tmp_path / "packages.json").read_text(encoding="utf-8") == before


# -- MCP form ---------------------------------------------------------------
def _dir_ctx(tmp_path, **settings):
    return make_ctx(make_source(), files_dir=str(tmp_path), **settings)


def test_save_page_package_registered_only_with_files_dir(tmp_path):
    op = REGISTRY["save_page_package"]
    assert op.surfaces == frozenset({"mcp"}) and op.writes is False
    with_dir = _dir_ctx(tmp_path).settings
    without = make_ctx(make_source()).settings
    assert op in list(iter_operations(surface="mcp", settings=with_dir))
    assert op not in list(iter_operations(surface="mcp", settings=without))
    assert op not in list(iter_operations(surface="cli"))


@pytest.mark.parametrize("name", ["../x", "a/b", "a\\b", "C:x", "..", ""])
def test_save_page_package_refuses_non_bare_name(tmp_path, name):
    with pytest.raises(errors.InvalidInput):
        pages.save_page_package(_dir_ctx(tmp_path), ITEM, name)
    assert list(tmp_path.iterdir()) == []


def test_save_page_package_writes_under_the_dir_and_returns_no_path(tmp_path):
    ctx = _dir_ctx(tmp_path)
    ctx.policy = Policy(allow_writes=False)  # nothing is written to the wiki

    result = pages.save_page_package(ctx, ITEM, "pkg", include_files=True)

    assert (tmp_path / "pkg" / "packages.json").is_file()
    assert "packages.json" in result["files"]
    assert result["dir_name"] == "pkg" and result["title"] == ITEM
    assert str(tmp_path) not in json.dumps(result)
    # a second call needs overwrite
    with pytest.raises(errors.InvalidInput):
        pages.save_page_package(ctx, ITEM, "pkg", include_files=True)
    pages.save_page_package(ctx, ITEM, "pkg", include_files=True, overwrite=True)


def test_save_page_package_uses_the_size_limit(tmp_path):
    ctx = _dir_ctx(tmp_path, max_file_bytes=300)
    ctx.osw.site.store[ITEM]["main"] = "x" * 3000
    with pytest.raises(errors.TooLarge):
        pages.save_page_package(ctx, ITEM, "pkg")
    assert not (tmp_path / "pkg").exists() or not any((tmp_path / "pkg").iterdir())


def test_save_page_package_file_name_collision_with_a_file(tmp_path):
    (tmp_path / "pkg").write_text("x", encoding="utf-8")
    with pytest.raises(errors.InvalidInput):
        pages.save_page_package(_dir_ctx(tmp_path), ITEM, "pkg")


def test_writer_files_match_what_wtpage_dump_writes(tmp_path):
    """The directory writer and WtPage.dump name and fill slot files alike."""
    from osw.wtsite import WtPage

    site = make_source()
    page = WtPage(wtSite=site, title=ITEM, do_init=False)
    page.exists = True
    page._slots = {
        "main": "== Item ==",
        "jsondata": {"uuid": "a" * 32, "image": FILE, "n": None, "empty": []},
        "jsonschema": {"title": "t"},
    }
    page._content_model = {
        "main": "wikitext",
        "jsondata": "json",
        "jsonschema": "json",
    }
    dumped = tmp_path / "dump"
    page.dump(WtPage.PageDumpConfig(target_dir=dumped))

    saved = tmp_path / "saved"
    pages.write_package_dir(_envelope(), saved)

    def files(root):
        return {
            p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in (root / "Item").rglob("*")
            if p.is_file()
        }

    assert files(saved) == files(dumped)
    assert len(files(saved)) == 3
