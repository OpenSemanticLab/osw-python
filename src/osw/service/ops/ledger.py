"""Ledger read operation: list the pages written from this server."""

from __future__ import annotations

from typing import Optional

from osw.service import errors
from osw.service.context import Context
from osw.service.registry import operation


@operation(
    group="ledger",
    surfaces=frozenset({"mcp"}),
    read_only_hint=True,
    idempotent_hint=True,
)
def get_ledger(ctx: Context, limit: Optional[int] = None) -> dict:
    """List the provenance ledger of the active instance, newest first.

    The ledger records every page this server created or changed, with the
    tools that wrote it and the slots written. Entries are sorted by
    last_modified_at, newest first. ``limit`` caps the number of entries
    (default: all). ``truncated`` is true when more entries exist than were
    returned. Never returns a file path.
    """
    if limit is not None and limit < 0:
        raise errors.InvalidInput("limit must not be negative.")
    data = ctx.ledger.entries()
    entries = sorted(
        data["entries"].values(),
        key=lambda e: e.get("last_modified_at") or "",
        reverse=True,
    )
    total = len(entries)
    if limit is not None:
        entries = entries[:limit]
    return {
        "domain": data["domain"],
        "entries": entries,
        "count": len(entries),
        "truncated": len(entries) < total,
    }
