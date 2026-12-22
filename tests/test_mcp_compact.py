"""Tests for the compact MCP tool results (issue #241).

The MCP server leaves out of each tool result what the calling model does not
need: indentation, arguments sent back, data that repeats other fields, and
default values. The op result dicts themselves stay unchanged, so the CLI
output stays unchanged. These tests are offline.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest

from osw.mcp import compact, server
from osw.service import config
from osw.service.context import Context
from tests.test_mcp_server import _clean_env, _configure  # noqa: F401


# -- input sent back in the result ---------------------------------------------
@pytest.mark.parametrize(
    "op_name, result, omitted",
    [
        (
            "get_entity",
            {"title": "Item:OSW1", "exists": True, "jsondata": {}, "url": "u"},
            ["title"],
        ),
        (
            "validate_entity",
            {"category": "Category:Item", "valid": True, "errors": []},
            ["category"],
        ),
        (
            "get_slot",
            {"title": "T", "slot": "header", "exists": True, "content": "c"},
            ["title", "slot"],
        ),
        (
            "list_page_slots",
            {"title": "T", "exists": True, "slots": [], "valid_slot_keys": ["a"]},
            ["title", "valid_slot_keys"],
        ),
        (
            "read_file_text",
            {"title": "File:a.txt", "content": "x", "encoding": "utf-8"},
            ["title", "encoding"],
        ),
        (
            "set_slot",
            {"title": "T", "slot": "main", "changed": True, "url": "u"},
            ["title", "slot", "changed"],
        ),
    ],
)
def test_arguments_and_fixed_values_are_left_out(op_name, result, omitted):
    out = compact.compact_result(op_name, result)
    for key in omitted:
        assert key not in out
    for key in set(result) - set(omitted):
        assert out[key] == result[key]


def test_get_field_usage_drops_category_and_declared_unused():
    result = {
        "category": "Category:Item",
        "sampled": 2,
        "fields": [
            {"field": "label", "populated": 2, "declared": True},
            {"field": "image", "populated": 0, "declared": True},
        ],
        "declared_unused": ["image"],
        "undeclared_present": [],
        "more_instances_exist": True,
        "unreadable": [],
        "skipped": [],
    }
    out = compact.compact_result("get_field_usage", result)
    assert "category" not in out
    assert "declared_unused" not in out
    # The unused declared field is still visible in `fields`.
    assert {"field": "image", "populated": 0, "declared": True} in out["fields"]
    assert out["skipped"] == []


def test_create_or_update_entity_drops_titles_and_urls():
    result = {
        "titles": ["Item:OSW1"],
        "created": ["Item:OSW1"],
        "updated": [],
        "skipped": [],
        "change_id": "c",
        "urls": ["https://wiki.example.org/wiki/Item:OSW1"],
    }
    out = compact.compact_result("create_or_update_entity", result)
    assert "titles" not in out
    # The osl-tasks skill reads the URL from get_entity instead.
    assert "urls" not in out
    assert out["skipped"] == []
    assert out["created"] == ["Item:OSW1"]


def test_search_ask_with_rows_drops_titles():
    rows = [{"title": "Item:OSW1", "printouts": {"HasName": ["a"]}}]
    result = {"titles": ["Item:OSW1"], "count": 1, "truncated": False, "rows": rows}
    out = compact.compact_result("search_ask", result)
    assert out == {"rows": rows}


def test_search_without_rows_keeps_titles():
    result = {"titles": ["A", "B"], "count": 2, "truncated": False}
    assert compact.compact_result("search_titles", result) == {"titles": ["A", "B"]}


# -- default values --------------------------------------------------------------
def test_count_stays_when_it_differs_from_the_list_length():
    result = {"titles": ["A"], "count": 5, "truncated": True}
    assert compact.compact_result("search_titles", result) == result


def test_model_files_count_compared_with_files():
    files = [{"name": "entity.py", "size": 1, "uri": "osw-model://entity.py"}]
    result = {"files": files, "count": 1}
    assert compact.compact_result("list_model_files", result) == {"files": files}


def test_sparql_count_compared_with_bindings():
    result = {"vars": ["s"], "bindings": [{}], "count": 1, "truncated": False}
    assert compact.compact_result("sparql_query", result) == {
        "vars": ["s"],
        "bindings": [{}],
    }


def test_truncated_true_and_exists_false_stay():
    result = {"title": "T", "exists": False, "jsondata": None, "truncated": True}
    out = compact.compact_result("get_entity", result)
    assert out == {"exists": False, "jsondata": None, "truncated": True}


def test_validate_entity_keeps_the_fields_that_qualify_valid():
    result = {
        "category": "Category:Item",
        "valid": True,
        "errors": [],
        "unknown_fields": [],
        "unchecked_refs": ["$.a"],
        "sources": ["Category:Item"],
        "skipped": [],
        "auto_filled": ["uuid"],
    }
    out = compact.compact_result("validate_entity", result)
    for key in ("unknown_fields", "unchecked_refs", "skipped", "valid", "errors"):
        assert out[key] == result[key]


def test_error_payload_is_unchanged():
    result = {"error": "boom", "type": "NotFound", "title": "T", "truncated": False}
    assert compact.compact_result("get_entity", result) == result


def test_status_is_unchanged():
    result = {"instance": "x", "truncated": False, "count": 0, "titles": []}
    assert compact.compact_result("status", result) == result


def test_compact_does_not_change_the_op_result():
    result = {"title": "T", "exists": True, "slots": [], "valid_slot_keys": ["a"]}
    before = copy.deepcopy(result)
    compact.compact_result("list_page_slots", result)
    assert result == before


# -- serialization ---------------------------------------------------------------
def test_to_text_is_json_without_indentation():
    result = {"a": [1, {"b": "ü"}], "c": None}
    text = compact.to_text(result)
    assert "\n" not in text
    assert ", " not in text and ": " not in text
    assert json.loads(text) == result


def _no_connection(self, iri):
    raise RuntimeError("offline test: no connection is made")


def test_server_returns_compact_text_and_publishes_no_output_schema(
    monkeypatch, tmp_path
):
    from mcp.client import Client

    _configure(monkeypatch)
    monkeypatch.setenv("OSW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(Context, "osw_for", _no_connection)
    config.reset()
    mcp = server.create_server()

    async def run():
        async with Client(mcp) as client:
            tools = (await client.list_tools()).tools
            result = await client.call_tool("status", {})
            return tools, result

    tools, result = asyncio.run(run())
    assert all(tool.output_schema is None for tool in tools)
    assert result.structured_content is None
    text = "".join(block.text for block in result.content)
    assert "\n" not in text
    assert isinstance(json.loads(text), dict)


def test_tool_description_names_what_the_result_leaves_out(monkeypatch):
    _configure(monkeypatch)
    tools = {t.name: t for t in asyncio.run(server.create_server().list_tools())}
    assert (
        "declared_unused"
        in tools["get_field_usage"].description.split(compact.NOTE_HEADING)[1]
    )
    assert compact.NOTE_HEADING not in tools["status"].description


def test_instructions_describe_the_compact_results():
    assert "compact JSON" in server.INSTRUCTIONS


# --- guard: the rules above must name real ops and real result fields -------
#
# ``OMIT``, ``_NOTES`` and the op-specific rules in ``compact_result`` refer to
# ops and result keys by name. If an op or a result key is renamed, the rule
# matches nothing and the result is silently no longer compact. These tests
# read the op functions themselves, so a rename makes them fail.

#: Result keys that ``compact_result`` handles per op beyond ``OMIT``.
_OP_SPECIFIC_KEYS: dict[str, tuple[str, ...]] = {
    "set_slot": ("changed",),
    "search_ask": ("rows", "titles"),
}


def _mcp_ops() -> dict:
    import osw.service.ops  # noqa: F401  (registers the ops)
    from osw.service.registry import iter_operations

    return {op.name: op for op in iter_operations(surface="mcp")}


def _result_keys(fn) -> set[str]:
    """String keys of the dict literals in the source of ``fn``."""
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return {
        key.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def test_rules_name_registered_mcp_ops():
    names = set(_mcp_ops())
    rule_ops = (
        set(compact.OMIT)
        | set(compact._NOTES)
        | set(compact.UNCHANGED)
        | set(_OP_SPECIFIC_KEYS)
    )
    assert rule_ops - names == set()


@pytest.mark.parametrize(
    "op_name, key",
    [(op, key) for op, keys in compact.OMIT.items() for key in keys]
    + [(op, key) for op, keys in _OP_SPECIFIC_KEYS.items() for key in keys],
)
def test_omitted_keys_are_keys_of_the_op_result(op_name, key):
    assert key in _result_keys(_mcp_ops()[op_name].fn)
