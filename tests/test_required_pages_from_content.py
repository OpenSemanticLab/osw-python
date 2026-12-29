"""Characterization tests for page package dependency detection."""

import json

from osw.controller.page_package import (
    get_required_pages_from_content,
    get_required_pages_from_file,
)

ITEM = "Item:OSW" + "a" * 32
FILE = "File:OSW" + "b" * 32 + ".png"

JSONDATA = {
    "type": ["Category:OSWc0ffee"],
    "label": [{"text": "x"}],
    "ref": ITEM,
    "image": FILE,
    "prop": "Property:HasName",
}
JSONSCHEMA = {
    "allOf": [{"$ref": "/wiki/Category:OSWc0ffee?action=raw&slot=jsonschema"}],
    "properties": {"x": {"title*": {"key": "Property:HasCost"}}},
    "tpl": {"$ref": "/wiki/JsonSchema:Label?action=raw&slot=main"},
    "query": "[[HasType::Category:OSWc0ffee]]",
    "cols": "|?HasCost=|?HasName=",
    "listed": {"properties": ["HasFoo", "HasBar"]},
    "other": ITEM,
    "img": FILE,
}


def _write(tmp_path, name, content):
    fp = tmp_path / name
    fp.write_text(json.dumps(content, indent=4), encoding="utf-8")
    return fp


EXPECTED_JSONDATA = [
    "Category:OSWc0ffee",
    "File:OSW" + "b" * 32 + ".png",
    "Item:OSW" + "a" * 32,
]
EXPECTED_JSONSCHEMA = [
    "Category:OSWc0ffee",
    "File:OSW" + "b" * 32 + ".png",
    "Item:OSW" + "a" * 32,
    "JsonSchema:Label",
    "Property:HasCost",
    "Property:HasType",
]


def test_characterize_jsondata(tmp_path):
    fp = _write(tmp_path, "X.slot_jsondata.json", JSONDATA)
    assert get_required_pages_from_file(fp) == EXPECTED_JSONDATA


def test_characterize_jsonschema(tmp_path):
    fp = _write(tmp_path, "X.slot_jsonschema.json", JSONSCHEMA)
    assert get_required_pages_from_file(fp) == EXPECTED_JSONSCHEMA


def test_characterize_main_has_no_patterns(tmp_path):
    for name in ("X.slot_main.wikitext", "X.wikitext"):
        fp = tmp_path / name
        fp.write_text("[[Category:OSWc0ffee]] " + ITEM, encoding="utf-8")
        assert get_required_pages_from_file(fp) == []


def test_content_dict_matches_file(tmp_path):
    assert get_required_pages_from_content("jsondata", JSONDATA) == EXPECTED_JSONDATA
    assert (
        get_required_pages_from_content("jsonschema", JSONSCHEMA)
        == EXPECTED_JSONSCHEMA
    )


def test_content_str_matches_file(tmp_path):
    text = json.dumps(JSONSCHEMA, indent=4, ensure_ascii=False)
    assert get_required_pages_from_content("jsonschema", text) == EXPECTED_JSONSCHEMA


def test_content_list_is_serialized():
    assert get_required_pages_from_content("jsondata", [JSONDATA]) == EXPECTED_JSONDATA


def test_content_slot_without_patterns_is_empty():
    assert get_required_pages_from_content("main", "[[Category:OSWc0ffee]]") == []
    assert get_required_pages_from_content("unknown", {"a": ITEM}) == []
