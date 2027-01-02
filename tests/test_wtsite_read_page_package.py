"""Unit tests for WtSite.read_page_package()'s JSON error handling.

Regression guard for #42: a malformed packages.json or slot file used to raise a
bare json.JSONDecodeError with no indication of which file was broken. Both
json.load() call sites must now name the offending file path.
"""

import json
import re
import threading

import pytest

from osw.wtsite import WtSite


class _FakeSite:
    """Stands in for mwclient.Site, only used if a re-login is attempted."""

    host = "example.org"


def _make_fake_wtsite():
    """A WtSite that performs no network calls."""
    ws = WtSite.__new__(WtSite)
    ws._session_lock = threading.RLock()
    ws._site = _FakeSite()
    return ws


def _valid_packages_json():
    return {
        "packages": {
            "TestPkg": {
                "globalID": "org.test.TestPkg",
                "description": "test package",
                "version": "0.0.1",
                "baseURL": "https://example.org/",
                "pages": [
                    {
                        "name": "OSW123",
                        "namespace": "NS_ITEM",
                        "urlPath": "OSW123.wikitext",
                        "slots": {"jsondata": {"urlPath": "OSW123.slot_jsondata.json"}},
                    }
                ],
            }
        }
    }


def test_read_page_package_names_malformed_packages_json(tmp_path):
    packages_json_path = tmp_path / "packages.json"
    packages_json_path.write_text("{not valid json", encoding="utf-8")

    ws = _make_fake_wtsite()

    with pytest.raises(json.JSONDecodeError) as exc_info:
        ws.read_page_package(WtSite.ReadPagePackageParam(storage_path=tmp_path))

    assert str(packages_json_path) in str(exc_info.value)
    assert exc_info.value.__cause__ is not None


def test_read_page_package_names_malformed_slot_file(tmp_path):
    packages_json_path = tmp_path / "packages.json"
    packages_json_path.write_text(json.dumps(_valid_packages_json()), encoding="utf-8")
    slot_path = tmp_path / "OSW123.slot_jsondata.json"
    slot_path.write_text("{not valid json", encoding="utf-8")
    # The main slot content file also needs to exist for the dump to be read.
    (tmp_path / "OSW123.wikitext").write_text("some wikitext", encoding="utf-8")

    ws = _make_fake_wtsite()

    with pytest.raises(json.JSONDecodeError) as exc_info:
        ws.read_page_package(WtSite.ReadPagePackageParam(storage_path=tmp_path))

    assert str(slot_path) in str(exc_info.value)
    assert exc_info.value.__cause__ is not None


@pytest.mark.parametrize(
    "suffix, content",
    [
        ("wikitext", "== Heading =="),
        ("lua", "return {}"),
        ("css", "body { color: red; }"),
        ("javascript", "var x = 1;"),
        ("text", "plain text"),
    ],
)
def test_read_page_package_reads_text_slot_files_of_any_suffix(
    tmp_path, suffix, content
):
    """#260: slot files other than .json and .wikitext were skipped silently."""
    packages = _valid_packages_json()
    pages = packages["packages"]["TestPkg"]["pages"]
    # One page with content only in main, one with an additional slot.
    pages[0]["urlPath"] = f"OSW1.{suffix}"
    pages[0]["name"] = "OSW1"
    pages[0]["slots"] = {}
    pages.append({
        "name": "OSW2",
        "namespace": "NS_ITEM",
        "slots": {"footer": {"urlPath": f"OSW2.slot_footer.{suffix}"}},
    })
    (tmp_path / "packages.json").write_text(json.dumps(packages), encoding="utf-8")
    (tmp_path / f"OSW1.{suffix}").write_text(content, encoding="utf-8")
    (tmp_path / f"OSW2.slot_footer.{suffix}").write_text(content, encoding="utf-8")

    ws = _make_fake_wtsite()
    result = ws.read_page_package(WtSite.ReadPagePackageParam(storage_path=tmp_path))

    main_page, footer_page = result.pages
    assert main_page.get_slot_content("main") == content
    assert footer_page.get_slot_content("footer") == content


@pytest.mark.parametrize(
    "file_name, slot, model",
    [
        ("OSW1.slot_main.javascript", "main", "javascript"),
        ("OSW1.slot_header.css", "header", "css"),
        ("OSW1.slot_footer.lua", "footer", "Scribunto"),
        ("OSW1.slot_footer.wikitext", "footer", "wikitext"),
        ("OSW1.slot_jsondata.json", "jsondata", "json"),
        ("OSW1footer", "footer", "wikitext"),
    ],
)
def test_read_page_package_sets_the_content_model_from_the_file_suffix(
    tmp_path, file_name, slot, model
):
    packages = _valid_packages_json()
    page = packages["packages"]["TestPkg"]["pages"][0]
    page.pop("urlPath")
    page["slots"] = {slot: {"urlPath": file_name}}
    if slot == "main":
        page["urlPath"] = file_name
        page["slots"] = {}
    (tmp_path / "packages.json").write_text(json.dumps(packages), encoding="utf-8")
    (tmp_path / file_name).write_text('{"a": 1}', encoding="utf-8")

    ws = _make_fake_wtsite()
    (result_page,) = ws.read_page_package(
        WtSite.ReadPagePackageParam(storage_path=tmp_path)
    ).pages

    assert result_page.get_slot_content_model(slot) == model
    expected = {"a": 1} if model == "json" else '{"a": 1}'
    assert result_page.get_slot_content(slot) == expected


def _strict_package(tmp_path, **page_changes):
    packages = _valid_packages_json()
    packages["packages"]["TestPkg"]["pages"][0].update(page_changes)
    (tmp_path / "packages.json").write_text(json.dumps(packages), encoding="utf-8")
    (tmp_path / "OSW123.wikitext").write_text("text", encoding="utf-8")
    (tmp_path / "OSW123.slot_jsondata.json").write_text('{"a": 1}', encoding="utf-8")


def _read_strict(tmp_path, strict=True):
    return _make_fake_wtsite().read_page_package(
        WtSite.ReadPagePackageParam(storage_path=tmp_path, strict=strict)
    )


def test_read_page_package_strict_reads_a_complete_package(tmp_path):
    _strict_package(tmp_path)

    (page,) = _read_strict(tmp_path).pages

    assert page.get_slot_content("jsondata") == {"a": 1}


def test_read_page_package_strict_raises_for_a_missing_slot_file(tmp_path):
    _strict_package(tmp_path)
    (tmp_path / "OSW123.slot_jsondata.json").unlink()

    with pytest.raises(FileNotFoundError, match=re.escape("OSW123.slot_jsondata.json")):
        _read_strict(tmp_path)

    (page,) = _read_strict(tmp_path, strict=False).pages
    assert page.get_slot_content("jsondata") is None


def test_read_page_package_strict_raises_for_a_missing_main_file(tmp_path):
    _strict_package(tmp_path)
    (tmp_path / "OSW123.wikitext").unlink()

    with pytest.raises(FileNotFoundError, match=re.escape("OSW123.wikitext")):
        _read_strict(tmp_path)


def test_read_page_package_strict_raises_for_a_missing_binary(tmp_path):
    _strict_package(tmp_path, fileURLPath="File/a.png")

    with pytest.raises(FileNotFoundError, match=re.escape("File/a.png")):
        _read_strict(tmp_path)

    assert _read_strict(tmp_path, strict=False).file_paths == {}


def test_read_page_package_strict_decodes_url_encoded_slot_paths(tmp_path):
    _strict_package(tmp_path, urlPath="OSW%20123.wikitext")
    (tmp_path / "OSW 123.wikitext").write_text("spaced", encoding="utf-8")

    (page,) = _read_strict(tmp_path).pages

    assert page.get_slot_content("main") == "spaced"


def test_read_page_package_strict_refuses_a_slot_path_outside(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    _strict_package(root, urlPath="../secret.txt")

    with pytest.raises(ValueError, match=r"\.\./secret\.txt"):
        _read_strict(root)

    (page,) = _read_strict(root, strict=False).pages
    assert page.get_slot_content("main") != "secret"


def test_read_page_package_strict_refuses_a_binary_path_outside(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    (tmp_path / "secret.bin").write_text("secret", encoding="utf-8")
    _strict_package(root, fileURLPath="../secret.bin")

    with pytest.raises(ValueError, match=r"\.\./secret\.bin"):
        _read_strict(root)


def test_read_page_package_strict_does_not_fall_back_to_another_json_file(tmp_path):
    packages = _valid_packages_json()
    (tmp_path / "other.json").write_text(json.dumps(packages), encoding="utf-8")

    with pytest.raises(FileNotFoundError, match=re.escape("packages.json")):
        _read_strict(tmp_path)

    assert len(_read_strict(tmp_path, strict=False).pages) == 1
