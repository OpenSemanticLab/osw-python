"""Unit tests for osw.service.ops.ledger (get_ledger). Offline, real Ledger in tmp_path."""

import pytest

from osw.service import errors
from osw.service.config import Settings
from osw.service.context import Context, Policy
from osw.service.ledger import Ledger
from osw.service.ops import ledger as ledger_ops
from osw.service.registry import REGISTRY


def _ctx(tmp_path, titles=()):
    ledger = Ledger(domain="wiki.example.org", state_dir=str(tmp_path))
    for title in titles:
        ledger.record(title, op="create", tool="t", slots=["main"])
    settings = Settings(domain="wiki.example.org", username="u", password="p")
    return Context(settings, Policy(), ledger=ledger), ledger


def _stamp(ledger, title, when):
    data = ledger._load()
    data["entries"][title]["last_modified_at"] = when
    ledger._save(data)


def test_get_ledger_newest_first(tmp_path):
    ctx, ledger = _ctx(tmp_path, ["A", "B", "C"])
    _stamp(ledger, "A", "2026-01-02T00:00:00Z")
    _stamp(ledger, "B", "2026-01-03T00:00:00Z")
    _stamp(ledger, "C", "2026-01-01T00:00:00Z")

    result = ledger_ops.get_ledger(ctx)

    assert [e["title"] for e in result["entries"]] == ["B", "A", "C"]
    assert result["count"] == 3 and result["truncated"] is False
    assert result["domain"] == "wiki.example.org"
    assert "path" not in result


def test_get_ledger_limit_and_truncated(tmp_path):
    ctx, ledger = _ctx(tmp_path, ["A", "B", "C"])
    _stamp(ledger, "A", "2026-01-02T00:00:00Z")
    _stamp(ledger, "B", "2026-01-03T00:00:00Z")
    _stamp(ledger, "C", "2026-01-01T00:00:00Z")

    result = ledger_ops.get_ledger(ctx, limit=2)
    assert [e["title"] for e in result["entries"]] == ["B", "A"]
    assert result["count"] == 2 and result["truncated"] is True

    exact = ledger_ops.get_ledger(ctx, limit=3)
    assert exact["count"] == 3 and exact["truncated"] is False


def test_get_ledger_empty(tmp_path):
    ctx, _ = _ctx(tmp_path)
    result = ledger_ops.get_ledger(ctx)
    assert result["entries"] == [] and result["count"] == 0
    assert result["truncated"] is False


def test_get_ledger_negative_limit_is_invalid(tmp_path):
    ctx, _ = _ctx(tmp_path)
    with pytest.raises(errors.InvalidInput):
        ledger_ops.get_ledger(ctx, limit=-1)


def test_get_ledger_registration():
    op = REGISTRY["get_ledger"]
    assert op.surfaces == frozenset({"mcp"})
    assert op.read_only_hint is True and op.writes is False
