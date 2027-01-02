"""Local JSON pointers at the root of a fetched schema are resolved, fully offline."""

import json
from copy import deepcopy

import osw.core as osw_core
from osw.core import OSW, _resolve_local_root_pointers
from osw.wtsite import WtPage

OTHER = {"other": {"type": "object", "properties": {"o": {"type": "string"}}}}


def ref(title):
    return f"/wiki/Category:{title}?action=raw&slot=jsonschema"


TEST_PAGE = {
    "type": "object",
    "title": "Test",
    "properties": {
        "files": {
            "type": "array",
            "items": {"title*": {"en": "x"}, "$ref": ref("Item")},
        }
    },
}


class OfflineSite:
    def get_cache_enabled(self):
        return False

    def enable_cache(self):
        pass

    def disable_cache(self):
        pass

    def get_page(self, *args, **kwargs):
        raise AssertionError("online fetch attempted")


def fetch_offline(schemas, monkeypatch, tmp_path):
    pages = {}
    for name, schema in schemas.items():
        page = WtPage(title=f"Category:{name}", do_init=False)
        page.exists = True
        page.set_slot_content("jsonschema", schema)
        pages[f"Category:{name}"] = page
    monkeypatch.setattr(osw_core, "get_model_dir_path", lambda: str(tmp_path))
    return OSW.construct(site=OfflineSite()).fetch_schema(
        OSW.FetchSchemaParam(
            schema_title="Category:Test", mode="replace", offline_pages=pages
        )
    )


def fetch_item(item, monkeypatch, tmp_path, **extra):
    fetch_offline({"Test": TEST_PAGE, "Item": item, **extra}, monkeypatch, tmp_path)
    code = (tmp_path / "entity.py").read_text(encoding="utf-8")
    written = json.loads((tmp_path / "Item.json").read_text(encoding="utf-8"))
    return code, written


def test_all_of_local_pointer(monkeypatch, tmp_path):
    code, _ = fetch_item(
        {"allOf": [{"$ref": "#/$defs/other"}], "$defs": OTHER}, monkeypatch, tmp_path
    )
    assert "o: " in code


def test_chain_via_generated(monkeypatch, tmp_path):
    item = {
        "allOf": [{"$ref": "#/$defs/generated"}],
        "title": "Item",
        "$defs": {"generated": {"allOf": [{"$ref": "#/$defs/other"}]}, **OTHER},
    }
    code, _ = fetch_item(item, monkeypatch, tmp_path)
    assert "o: " in code


def test_root_ref_chain_via_generated(monkeypatch, tmp_path):
    item = {
        "$ref": "#/$defs/generated",
        "title": "Item",
        "$defs": {"generated": {"$ref": "#/$defs/other"}, **OTHER},
    }
    code, written = fetch_item(item, monkeypatch, tmp_path)
    files_line = next(
        line.strip() for line in code.splitlines() if line.strip().startswith("files:")
    )
    assert "Any" not in files_line
    assert written["title"] == "Item"
    assert "o" in written["properties"]


def test_root_ref_local_pointer(monkeypatch, tmp_path):
    item = {"$ref": "#/$defs/other", "title": "Item", "$defs": OTHER}
    code, _ = fetch_item(item, monkeypatch, tmp_path)
    files_line = next(
        line.strip() for line in code.splitlines() if line.strip().startswith("files:")
    )
    assert "Any" not in files_line
    class_name = files_line.split("list[")[1].split("]")[0]
    assert f"class {class_name}(" in code
    assert "o: " in code


def test_convention_shape(monkeypatch, tmp_path):
    item = {
        "allOf": [{"$ref": "#/$defs/generated"}],
        "type": "object",
        "title": "Item",
        "properties": {"hand": {"type": "string"}},
        "$defs": {
            "generated": {
                "type": "object",
                "title": "GenItem",
                "properties": {"gen": {"type": "string"}},
            }
        },
    }
    code, _ = fetch_item(item, monkeypatch, tmp_path)
    assert "hand: " in code
    assert "gen: " in code


def test_remote_all_of_kept(monkeypatch, tmp_path):
    parent = {
        "type": "object",
        "title": "Parent",
        "properties": {"p": {"type": "string"}},
    }
    item = {
        "allOf": [{"$ref": ref("Parent")}, {"$ref": "#/$defs/other"}],
        "title": "Item",
        "$defs": OTHER,
    }
    _, written = fetch_item(item, monkeypatch, tmp_path, Parent=parent)
    refs = [e.get("$ref", "") for e in written["allOf"]]
    assert any(r.endswith("Parent.json") for r in refs)
    assert "#/$defs/other" not in refs


def test_merge_order(monkeypatch, tmp_path):
    item = {
        "allOf": [{"$ref": "#/$defs/generated"}],
        "title": "Item",
        "type": "object",
        "@context": [{"r": "ex:r"}],
        "properties": {"p": {"title": "Root title"}},
        "$defs": {
            "generated": {
                "type": "object",
                "@context": ["/wiki/Category:X?action=raw", {"g": "ex:g"}],
                "properties": {
                    "p": {
                        "type": "string",
                        "title": "Gen title",
                        "description": "gen desc",
                    }
                },
            }
        },
    }
    _, written = fetch_item(item, monkeypatch, tmp_path)
    prop = written["properties"]["p"]
    assert prop["title"] == "Root title"
    assert prop["type"] == "string"
    assert prop["description"] == "gen desc"
    context = written["@context"]
    assert context.index({"g": "ex:g"}) < context.index({"r": "ex:r"})


def test_root_keys_win():
    schema = {
        "$ref": "#/$defs/a",
        "title": "Root",
        "$defs": {"a": {"title": "A", "type": "object"}},
    }
    result = _resolve_local_root_pointers(schema)
    assert result["title"] == "Root"
    assert result["type"] == "object"
    assert "$ref" not in result
    assert "$defs" in result


def test_later_all_of_entry_wins():
    schema = {
        "allOf": [{"$ref": "#/$defs/a"}, {"$ref": "#/$defs/b"}],
        "$defs": {"a": {"title": "A", "x": 1}, "b": {"title": "B", "y": 2}},
    }
    result = _resolve_local_root_pointers(schema)
    assert result["title"] == "B"
    assert result["x"] == 1 and result["y"] == 2
    assert "allOf" not in result


def test_cycle_terminates():
    schema = {
        "allOf": [{"$ref": "#/$defs/a"}],
        "$defs": {
            "a": {"allOf": [{"$ref": "#/$defs/b"}]},
            "b": {"allOf": [{"$ref": "#/$defs/a"}]},
        },
    }
    result = _resolve_local_root_pointers(schema)
    assert result["allOf"] == [{"$ref": "#/$defs/a"}]


def test_null_defs_left_unchanged():
    schema = {"allOf": [{"$ref": "#/$defs/x"}], "$defs": None}
    assert _resolve_local_root_pointers(schema) == schema


def test_missing_target_left_unchanged():
    schema = {"$ref": "#/$defs/x", "allOf": [{"$ref": "#/$defs/y"}], "$defs": {}}
    assert _resolve_local_root_pointers(schema) == schema


def test_remote_entries_kept_in_order():
    schema = {
        "allOf": [
            {"$ref": "/wiki/Category:A?action=raw&slot=jsonschema"},
            {"$ref": "#/$defs/a"},
            {"$ref": "/wiki/Category:B?action=raw&slot=jsonschema"},
        ],
        "$defs": {"a": {"type": "object"}},
    }
    result = _resolve_local_root_pointers(schema)
    assert result["allOf"] == [
        {"$ref": "/wiki/Category:A?action=raw&slot=jsonschema"},
        {"$ref": "/wiki/Category:B?action=raw&slot=jsonschema"},
    ]
    assert result["type"] == "object"


def test_bare_hash_untouched():
    schema = {"$ref": "#", "allOf": [{"$ref": "#"}]}
    assert _resolve_local_root_pointers(schema) == schema


def test_pointer_escapes():
    schema = {"$ref": "#/$defs/a~1b~0c", "$defs": {"a/b~c": {"type": "object"}}}
    assert _resolve_local_root_pointers(schema)["type"] == "object"


def test_input_not_mutated():
    schema = {
        "allOf": [{"$ref": "#/$defs/a"}],
        "$ref": "#/$defs/a",
        "$defs": {"a": {"title": "A", "list": [1]}},
    }
    before = deepcopy(schema)
    _resolve_local_root_pointers(schema)
    assert schema == before
