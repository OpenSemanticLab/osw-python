"""Tests for the page package directory writer and save_page_package.

Offline: fake sites from ``tests.page_fakes``, files in ``tmp_path``.
"""

import json
import re
import urllib.parse

import pytest

from osw.model.page_package import PagePackageBundle, PagePackagePageSlot
from osw.service import errors
from osw.service.context import Policy
from osw.service.ops import pages
from osw.service.registry import REGISTRY, iter_operations
from osw.wtsite import slot_file_name, slot_file_text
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


@pytest.fixture(autouse=True)
def fake_files(monkeypatch):
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)


def _envelope(**kwargs):
    envelope, _ = pages.build_envelope(
        make_ctx(make_source()), [ITEM], cap=None, **kwargs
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
        "transfer.json",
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
        pages.save_page_package(_dir_ctx(tmp_path), [ITEM], name)
    assert list(tmp_path.iterdir()) == []


def test_save_page_package_writes_under_the_dir_and_returns_no_path(tmp_path):
    ctx = _dir_ctx(tmp_path)
    ctx.policy = Policy(allow_writes=False)  # nothing is written to the wiki

    result = pages.save_page_package(ctx, [ITEM], "pkg", include_files=True)

    assert (tmp_path / "pkg" / "packages.json").is_file()
    assert "packages.json" in result["files"]
    assert result["dir_name"] == "pkg" and result["titles"] == [ITEM]
    assert str(tmp_path) not in json.dumps(result)
    # a second call needs overwrite
    with pytest.raises(errors.InvalidInput):
        pages.save_page_package(ctx, [ITEM], "pkg", include_files=True)
    pages.save_page_package(ctx, [ITEM], "pkg", include_files=True, overwrite=True)


def test_save_page_package_uses_the_size_limit(tmp_path):
    ctx = _dir_ctx(tmp_path, max_file_bytes=300)
    ctx.osw.site.store[ITEM]["main"] = "x" * 3000
    with pytest.raises(errors.TooLarge):
        pages.save_page_package(ctx, [ITEM], "pkg")
    assert not (tmp_path / "pkg").exists() or not any((tmp_path / "pkg").iterdir())


def test_save_page_package_file_name_collision_with_a_file(tmp_path):
    (tmp_path / "pkg").write_text("x", encoding="utf-8")
    with pytest.raises(errors.InvalidInput):
        pages.save_page_package(_dir_ctx(tmp_path), [ITEM], "pkg")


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


# -- transfer.json, read_package_dir and load_page_package -------------------
def _typed_source():
    """ITEM (of CAT1, with FILE in its jsondata) and the category CAT1."""
    site = make_source()
    site.add(CAT1, revid=3, jsondata={"label": "c"}, jsonschema={"x": []})
    site.store[ITEM]["jsondata"]["type"] = [CAT1]
    return site


def _save(tmp_path, site=None, titles=None, **kwargs):
    ctx = make_ctx(site or _typed_source(), files_dir=str(tmp_path))
    return pages.save_page_package(ctx, titles or [ITEM], "pkg", **kwargs)


def _load(tmp_path, target, **kwargs):
    ctx = make_ctx(target, files_dir=str(tmp_path))
    return pages.load_page_package(ctx, "pkg", **kwargs)


def _edit_comments(site):
    return {e[1]: e[2] for e in site.log if e[0] == "edit"}


def test_write_package_dir_adds_transfer_json_with_titles_and_dependencies(tmp_path):
    site = _typed_source()
    envelope, _ = pages.build_envelope(
        make_ctx(site), [ITEM], include_categories=True, cap=None
    )

    result = pages.write_package_dir(envelope, tmp_path)

    assert "transfer.json" in result["files"]
    transfer = json.loads((tmp_path / "transfer.json").read_text(encoding="utf-8"))
    assert transfer["format"] == "osw-page-transfer" and transfer["version"] == 1
    assert transfer["titles"] == [ITEM]
    assert transfer["dependencies"] == [
        {"title": CAT1, "depth": 1, "included": True, "kind": "category"}
    ]
    assert transfer["dependencies_complete"] is True
    assert transfer["source"]["domain"] == SRC
    assert transfer["source"]["revision_ids"] == {CAT1: 3, ITEM: 77}


def test_read_package_dir_is_the_inverse_of_write_package_dir(tmp_path):
    envelope, _ = pages.build_envelope(
        make_ctx(_typed_source()),
        [ITEM],
        include_files=True,
        include_categories=True,
        cap=None,
    )
    pages.write_package_dir(envelope, tmp_path)

    read = pages.read_package_dir(FakeSite(DST), tmp_path)

    assert read.titles == [ITEM]
    assert read.dependencies == envelope.dependencies
    assert read.source == envelope.source
    assert [(p.name, p.namespace) for p in read.pages] == [
        (p.name, p.namespace) for p in envelope.pages
    ]
    for got, expected in zip(read.pages, envelope.pages):
        assert got.slots == expected.slots
        assert got.file_content_base64 == expected.file_content_base64
        assert got.file_sha256 == expected.file_sha256


def test_load_page_package_registration(tmp_path):
    op = REGISTRY["load_page_package"]
    assert op.surfaces == frozenset({"mcp"}) and op.writes is True
    with_dir = make_ctx(make_source(), files_dir=str(tmp_path)).settings
    without = make_ctx(make_source()).settings
    assert op in list(iter_operations(surface="mcp", settings=with_dir))
    assert op not in list(iter_operations(surface="mcp", settings=without))
    assert op not in list(iter_operations(surface="mcp", include_writes=False))
    assert op not in list(iter_operations(surface="cli"))


@pytest.mark.parametrize("name", ["../x", "a/b", "a\\b", "C:x", "..", ""])
def test_load_page_package_refuses_non_bare_name(tmp_path, name):
    target = FakeSite(DST)

    with pytest.raises(errors.InvalidInput):
        pages.load_page_package(make_ctx(target, files_dir=str(tmp_path)), name)

    assert target.log == []


def test_load_page_package_needs_an_existing_directory(tmp_path):
    with pytest.raises(errors.NotFound):
        _load(tmp_path, FakeSite(DST))


def test_save_then_load_creates_everything_and_a_second_run_skips(tmp_path):
    _save(tmp_path, include_files=True, include_categories=True)
    target = FakeSite(DST)

    dry = _load(tmp_path, target)

    assert dry["dry_run"] is True
    assert [(p["title"], p["role"], p["action"]) for p in dry["pages"]] == [
        (CAT1, "dependency", "create"),
        (FILE, "file", "create"),
        (ITEM, "page", "create"),
    ]
    assert [e for e in target.log if e[0] in ("upload", "edit", "ledger")] == []

    written = _load(tmp_path, target, dry_run=False)

    assert [p["action"] for p in written["pages"]] == ["create"] * 3
    assert written["dependencies"] == [{"title": CAT1, "status": "created"}]
    kinds = [(e[0], e[1]) for e in target.log]
    assert kinds.index(("upload", FILE[5:])) < kinds.index(("edit", FILE))
    assert [e[1] for e in target.log if e[0] == "ledger"] == [CAT1, FILE, ITEM]
    assert target.files == {FILE: PNG}
    assert target.store[ITEM]["jsondata"]["type"] == [CAT1]

    again = _load(tmp_path, target, dry_run=False)

    assert [(p["title"], p["action"]) for p in again["pages"]] == [
        (CAT1, "unchanged"),
        (FILE, "skip"),
        (ITEM, "skip"),
    ]
    identical = _load(tmp_path, target, overwrite=True, dry_run=False)
    assert [p["action"] for p in identical["pages"]] == ["unchanged"] * 3


def test_load_with_overwrite_updates_the_page_and_never_a_differing_category(tmp_path):
    _save(tmp_path, include_categories=True)
    target = FakeSite(DST)
    _load(tmp_path, target, dry_run=False)
    target.store[CAT1]["jsondata"] = {"label": "target"}
    target.store[ITEM]["main"] = "changed"

    out = _load(tmp_path, target, overwrite=True, dry_run=False)

    assert [(p["title"], p["role"], p["action"]) for p in out["pages"]] == [
        (CAT1, "dependency", "skip"),
        (ITEM, "page", "update"),
    ]
    assert out["dependencies"] == [{"title": CAT1, "status": "exists_differs"}]
    assert target.store[CAT1]["jsondata"] == {"label": "target"}
    assert target.store[ITEM]["main"] == "== Item =="


def test_load_equals_copy_for_two_titles(tmp_path):
    source = _typed_source()
    ctx = make_ctx(source, files_dir=str(tmp_path))
    titles = [ITEM, CAT1]
    envelope, _ = pages.build_envelope(ctx, titles, include_files=True, cap=None)
    copy_target = FakeSite(DST)
    copied = pages.apply_envelope(
        make_ctx(copy_target),
        envelope,
        overwrite=False,
        dry_run=False,
        tool="copy_page",
    )
    pages.save_page_package(ctx, titles, "pkg", include_files=True)
    load_target = FakeSite(DST)

    loaded = _load(tmp_path, load_target, dry_run=False)

    assert loaded == copied
    assert [p["role"] for p in loaded["pages"]] == ["file", "page", "page"]
    assert load_target.store == copy_target.store
    assert load_target.files == copy_target.files
    assert _edit_comments(load_target) == _edit_comments(copy_target)


def test_read_package_dir_missing_slot_file_names_the_relative_path(tmp_path):
    _save(tmp_path)
    item_name = ITEM.split(":")[1]
    missing = f"Item/{item_name}.slot_jsondata.json"
    (tmp_path / "pkg" / "Item" / f"{item_name}.slot_jsondata.json").unlink()

    with pytest.raises(errors.InvalidInput, match=re.escape(missing)):
        _load(tmp_path, FakeSite(DST), dry_run=False)


def test_read_package_dir_missing_binary_names_the_relative_path(tmp_path):
    _save(tmp_path, titles=[FILE])
    (tmp_path / "pkg" / "File" / FILE.split(":")[1]).unlink()

    with pytest.raises(errors.InvalidInput, match=re.escape(f"File/{FILE[5:]}")):
        _load(tmp_path, FakeSite(DST), dry_run=False)


def test_read_package_dir_refuses_a_path_outside_the_directory(tmp_path):
    _save(tmp_path)
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    packages = tmp_path / "pkg" / "packages.json"
    data = json.loads(packages.read_text(encoding="utf-8"))
    (package,) = data["packages"].values()
    package["pages"][0]["urlPath"] = "../secret.txt"
    packages.write_text(json.dumps(data), encoding="utf-8")
    target = FakeSite(DST)

    with pytest.raises(errors.InvalidInput, match="outside"):
        _load(tmp_path, target, dry_run=False)

    assert target.log == []


def _edit_packages(tmp_path, change):
    packages = tmp_path / "pkg" / "packages.json"
    data = json.loads(packages.read_text(encoding="utf-8"))
    (package,) = data["packages"].values()
    change(package["pages"][0])
    packages.write_text(json.dumps(data), encoding="utf-8")


def test_read_package_dir_malformed_slot_json_names_the_relative_path(tmp_path):
    _save(tmp_path)
    item_name = ITEM.split(":")[1]
    rel = f"Item/{item_name}.slot_jsondata.json"
    (tmp_path / "pkg" / rel).write_text("{not valid json", encoding="utf-8")

    with pytest.raises(errors.InvalidInput) as exc_info:
        pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")

    message = str(exc_info.value)
    assert rel in message
    assert str(tmp_path) not in message


def test_load_page_package_malformed_slot_json_names_the_relative_path(tmp_path):
    _save(tmp_path)
    item_name = ITEM.split(":")[1]
    rel = f"Item/{item_name}.slot_jsondata.json"
    (tmp_path / "pkg" / rel).write_text("{not valid json", encoding="utf-8")
    target = FakeSite(DST)

    with pytest.raises(errors.InvalidInput) as exc_info:
        _load(tmp_path, target, dry_run=False)

    assert rel in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)
    assert target.log == []


def test_read_package_dir_slot_without_urlpath_names_slot_and_page(tmp_path):
    _save(tmp_path)
    _edit_packages(tmp_path, lambda page: page["slots"].update({"footer": {}}))

    with pytest.raises(errors.InvalidInput) as exc_info:
        pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")

    assert f"Slot 'footer' of '{ITEM}' has no urlPath" in str(exc_info.value)


def test_read_package_dir_unknown_namespace_names_the_page(tmp_path):
    _save(tmp_path)
    _edit_packages(tmp_path, lambda page: page.update({"namespace": "NS_NOPE"}))

    with pytest.raises(errors.InvalidInput) as exc_info:
        pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")

    message = str(exc_info.value)
    assert ITEM.split(":")[1] in message and "NS_NOPE" in message


@pytest.mark.parametrize("url_path", [None, ""])
def test_read_package_dir_page_without_main_file_or_slots_has_no_slots(
    tmp_path, url_path
):
    _save(tmp_path)

    def empty(page):
        page["slots"] = {}
        page.pop("urlPath", None)
        if url_path is not None:
            page["urlPath"] = url_path

    _edit_packages(tmp_path, empty)

    envelope = pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")

    assert envelope.pages[-1].slots == {}


def test_read_package_dir_packages_json_without_packages_entry(tmp_path):
    _save(tmp_path)
    (tmp_path / "pkg" / "packages.json").write_text("{}", encoding="utf-8")

    with pytest.raises(errors.InvalidInput, match="has no 'packages' entry"):
        pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")


def test_read_package_dir_slot_file_not_utf8_names_path_and_slot(tmp_path):
    _save(tmp_path)
    item_name = ITEM.split(":")[1]
    rel = f"Item/{item_name}.slot_jsondata.json"
    (tmp_path / "pkg" / rel).write_bytes(b"\xff\xfe\x00bad")

    with pytest.raises(errors.InvalidInput) as exc_info:
        pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")

    assert f"'{rel}' (slot 'jsondata') is not UTF-8 text." in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)


def _plain_package(root, base_url="https://plain.example.org/"):
    """A page package as WtPage.dump writes it: two package entries, no transfer.json."""
    (root / "Item").mkdir(parents=True)
    for name, text in (("A", "text a"), ("B", "text b")):
        (root / "Item" / f"OSW{name}.slot_main.wikitext").write_text(
            text, encoding="utf-8"
        )
        (root / "Item" / f"OSW{name}.slot_jsondata.json").write_text(
            json.dumps({"name": name}), encoding="utf-8"
        )

    def entry(name):
        return {
            "name": f"OSW{name}",
            "namespace": "NS_ITEM",
            "urlPath": f"Item/OSW{name}.slot_main.wikitext",
            "slots": {"jsondata": {"urlPath": f"Item/OSW{name}.slot_jsondata.json"}},
        }

    bundle = {
        "packages": {
            f"p{name}": {
                "globalID": f"p{name}",
                "description": "plain",
                "version": "1.0.0",
                "baseURL": base_url,
                "pages": [entry(name)],
            }
            for name in ("A", "B")
        }
    }
    (root / "packages.json").write_text(json.dumps(bundle), encoding="utf-8")


def test_plain_page_package_directory_loads_every_page_as_requested(tmp_path):
    _plain_package(tmp_path / "pkg")
    target = FakeSite(DST)

    envelope = pages.read_package_dir(FakeSite(DST), tmp_path / "pkg")
    out = _load(tmp_path, target, dry_run=False)

    assert envelope.titles == ["Item:OSWA", "Item:OSWB"]
    assert envelope.source.domain == "plain.example.org"
    assert envelope.source.revision_ids == {}
    assert [(p["title"], p["role"], p["action"]) for p in out["pages"]] == [
        ("Item:OSWA", "page", "create"),
        ("Item:OSWB", "page", "create"),
    ]
    assert target.store["Item:OSWA"] == {"main": "text a", "jsondata": {"name": "A"}}
    # no revision id: the summary names the source page only
    assert _edit_comments(target)["Item:OSWA"] == (
        "[osw import_page] copied from https://plain.example.org/wiki/Item:OSWA"
    )


def test_plain_page_package_without_a_domain_gets_a_neutral_summary(tmp_path):
    _plain_package(tmp_path / "pkg", base_url="")
    target = FakeSite(DST)

    _load(tmp_path, target, dry_run=False)

    assert _edit_comments(target)["Item:OSWA"] == (
        "[osw import_page] loaded from a page package directory"
    )


def test_load_page_package_is_recorded_as_its_own_tool(tmp_path):
    _save(tmp_path)
    target = FakeSite(DST)
    ctx = make_ctx(target, files_dir=str(tmp_path))

    pages.load_page_package(ctx, "pkg", dry_run=False)

    assert ctx.ledger.record.call_args.kwargs["tool"] == "load_page_package"


def _other_models_envelope():
    envelope = _envelope()
    page = envelope.pages[-1]
    page.slots = {
        "main": PagePackagePageSlot(content="alert(1);", content_model="javascript"),
        "header": PagePackagePageSlot(
            content="a { color: red; }", content_model="sanitized-css"
        ),
        "footer": PagePackagePageSlot(content="b {}", content_model="css"),
        "template": PagePackagePageSlot(content="return {}", content_model="Scribunto"),
        "jsondata": PagePackagePageSlot(content={"a": 1}, content_model="json"),
    }
    return envelope


def _created_models(monkeypatch):
    from tests.page_fakes import FakePage

    created = []
    original = FakePage.create_slot

    def spy(self, key, content_model):
        created.append((self.title, key, content_model))
        return original(self, key, content_model)

    monkeypatch.setattr(FakePage, "create_slot", spy)
    return created


def test_read_package_dir_keeps_every_content_model(tmp_path):
    envelope = _other_models_envelope()
    pages.write_package_dir(envelope, tmp_path)

    read = pages.read_package_dir(FakeSite(DST), tmp_path)

    assert read.pages[-1].slots == envelope.pages[-1].slots


def test_load_package_dir_writes_the_same_as_the_direct_copy(monkeypatch, tmp_path):
    envelope = _other_models_envelope()
    created = _created_models(monkeypatch)

    copy_target = FakeSite(DST)
    pages.apply_envelope(
        make_ctx(copy_target), envelope, overwrite=False, dry_run=False, tool="t"
    )
    direct = list(created)
    created.clear()

    pages.write_package_dir(envelope, tmp_path)
    load_target = FakeSite(DST)
    pages.apply_envelope(
        make_ctx(load_target),
        pages.read_package_dir(FakeSite(DST), tmp_path),
        overwrite=False,
        dry_run=False,
        tool="t",
    )

    assert (ITEM, "header", "sanitized-css") in direct
    assert sorted(created) == sorted(direct)
    assert load_target.store == copy_target.store
