"""Compact tool results for the osw-mcp server.

Every tool result goes into the calling model's context, so the server leaves
out what the model does not need (issue #241):

- indentation: the result is serialized as JSON without whitespace,
- arguments that the result would send back, e.g. ``title`` in ``get_entity``,
- data that repeats other fields, e.g. ``declared_unused`` in
  ``get_field_usage``, which ``fields`` already shows with ``populated: 0``,
- default values: ``truncated`` when false, and ``count`` when it equals the
  number of returned items.

This happens here, at the MCP layer, and not in the op functions. The CLI
renders the same op result dicts, and its output, ``--json`` included, stays
complete, so a person or an agent can still read every field there.

What always stays: ``truncated: true``, ``exists: false``, ``skipped``, error
payloads, and the whole ``status`` result.
"""

from __future__ import annotations

import inspect
from typing import Any, Callable

from mcp.types import TextContent
from pydantic import TypeAdapter

from osw.wtsite import SLOTS

_ANY = TypeAdapter(Any)

#: Top-level keys each op's MCP result leaves out. Each is either an argument
#: of the call, a fixed value, or data that another field already holds.
OMIT: dict[str, tuple[str, ...]] = {
    "get_entity": ("title",),
    "validate_entity": ("category",),
    "get_slot": ("title", "slot"),
    "set_slot": ("title", "slot"),
    "list_page_slots": ("title", "valid_slot_keys"),
    "read_file_text": ("title", "encoding"),
    "get_field_usage": ("category", "declared_unused"),
    "create_or_update_entity": ("titles", "urls"),
}

#: Ops whose result is returned unchanged, apart from the serialization.
UNCHANGED: frozenset[str] = frozenset({"status"})

#: The list a ``count`` is compared with, in order of preference.
_COUNTED_LISTS = ("titles", "bindings", "rows", "files")

#: Starts the note that ``describe`` appends to a tool description.
NOTE_HEADING = "In this MCP tool result:"

#: Per-op notes for the tool description, for what ``OMIT`` and the
#: op-specific rules leave out beyond the general rules in the server
#: instructions.
_NOTES: dict[str, str] = {
    "get_field_usage": (
        "``category`` and ``declared_unused`` are left out. A declared field "
        "that no sampled instance populates is the entry in ``fields`` with "
        "``declared: true`` and ``populated: 0``."
    ),
    "create_or_update_entity": (
        "``titles`` and ``urls`` are left out. The written pages are the "
        "union of ``created``, ``updated`` and ``skipped``; ``get_entity`` "
        "returns the ``url`` of a page."
    ),
    "search_ask": (
        "With ``printouts``, ``titles`` is left out, because every entry of "
        "``rows`` carries its ``title``."
    ),
    "list_page_slots": (
        "``title`` and ``valid_slot_keys`` are left out. The valid slot keys "
        f"are: {', '.join(SLOTS)}."
    ),
    "set_slot": "``title``, ``slot`` and ``changed: true`` are left out.",
}


def compact_result(op_name: str, result: dict) -> dict:
    """Return a copy of ``result`` without the keys the model does not need.

    ``result`` itself is not changed. An error payload (a dict with an
    ``error`` key) and the result of an op in ``UNCHANGED`` are returned as
    they are.
    """
    if not isinstance(result, dict) or "error" in result or op_name in UNCHANGED:
        return result
    omit = set(OMIT.get(op_name, ()))
    if op_name == "set_slot" and result.get("changed") is True:
        omit.add("changed")
    if op_name == "search_ask" and "rows" in result:
        omit.add("titles")
    out = {key: value for key, value in result.items() if key not in omit}
    if out.get("truncated") is False:
        del out["truncated"]
    if "count" in out:
        counted = next(
            (out[key] for key in _COUNTED_LISTS if isinstance(out.get(key), list)),
            None,
        )
        if counted is not None and out["count"] == len(counted):
            del out["count"]
    return out


def to_text(result: Any) -> str:
    """Serialize ``result`` as JSON without indentation or spaces.

    Uses pydantic's JSON serializer, as the MCP SDK does, with the same
    ``fallback=str`` for a value that is not JSON-serializable, and only
    leaves out the indentation.
    """
    return _ANY.dump_json(result, fallback=str).decode()


def describe(op_name: str, description: str | None) -> str | None:
    """Append the op's note on its compact result to ``description``."""
    note = _NOTES.get(op_name)
    if note is None:
        return description
    return f"{description or ''}\n\n{NOTE_HEADING} {note}".lstrip()


def compact_tool(op_name: str, fn: Callable[..., dict]) -> Callable[..., TextContent]:
    """Wrap a bound op so it returns its compact result as one text block.

    The wrapper keeps ``fn``'s parameters, so the tool's input schema does not
    change. Its return annotation is ``TextContent``: the SDK then publishes no
    output schema and sends the text block as the whole result, so the result
    reaches the model once and without indentation.
    """

    def tool(*args: Any, **kwargs: Any) -> TextContent:
        result = compact_result(op_name, fn(*args, **kwargs))
        return TextContent(type="text", text=to_text(result))

    sig = inspect.signature(fn)
    tool.__name__ = fn.__name__
    tool.__qualname__ = fn.__qualname__
    tool.__doc__ = fn.__doc__
    tool.__signature__ = sig.replace(return_annotation=TextContent)
    annotations = dict(getattr(fn, "__annotations__", {}))
    annotations["return"] = TextContent
    tool.__annotations__ = annotations
    return tool
