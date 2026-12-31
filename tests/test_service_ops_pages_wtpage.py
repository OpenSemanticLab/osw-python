"""apply_envelope on real ``WtPage`` objects over a fake ``mw_site``.

The other page transfer tests use ``FakePage``. Here the write goes through
``WtPage.write_slots`` and ``WtPage.edit`` into the ``editslots`` API call.
"""

import json
from unittest.mock import MagicMock

import pytest

from osw.service.config import Settings
from osw.service.context import Context, Policy
from osw.service.ops import pages
from tests.page_fakes import (
    FILE,
    ITEM,
    SRC,
    fake_read_file_bytes,
    make_ctx,
    make_source,
)
from tests.wtpage_fakes import FakeMwSite, make_wtsite

DST = "dst.example.invalid"
SUMMARY = f"[osw import_page] copied from https://{SRC}/wiki/{ITEM} revision 77"


@pytest.fixture(autouse=True)
def fake_files(monkeypatch):
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)


def _envelope():
    envelope, _ = pages.build_envelope(make_ctx(make_source()), [ITEM], cap=None)
    return envelope


def _target_ctx(mw):
    osw = MagicMock()
    osw.site = make_wtsite(mw)
    return Context(
        Settings(domain=DST, username="u", password="p"),
        Policy(),
        osw=osw,
        ledger=MagicMock(),
    )


def _apply(mw, envelope, **kwargs):
    return pages.apply_envelope(
        _target_ctx(mw),
        envelope,
        overwrite=kwargs.pop("overwrite", False),
        dry_run=False,
        tool="import_page",
    )


def _slot_params(call):
    return {k: v for k, v in call[1].items() if k.startswith("slot_")}


def test_new_page_is_written_with_one_editslots_call():
    envelope = _envelope()
    mw = FakeMwSite(DST)

    result = _apply(mw, envelope)

    assert [(p["title"], p["action"]) for p in result["pages"]] == [(ITEM, "create")]
    assert len(mw.calls) == 1
    action, params = mw.calls[0]
    assert action == "editslots"
    assert params["title"] == ITEM
    assert params["summary"] == SUMMARY
    assert params["bot"] is True
    assert _slot_params(mw.calls[0]) == {
        "slot_main": "== Item ==",
        "slot_jsondata": json.dumps(
            {"uuid": "a" * 32, "image": FILE, "n": None, "empty": []},
            ensure_ascii=False,
        ),
        "slot_jsonschema": json.dumps({"title": "t"}, ensure_ascii=False),
    }


def test_existing_page_writes_only_the_changed_slots():
    envelope = _envelope()
    mw = FakeMwSite(DST).add(
        ITEM, main="== Item ==", jsondata={"uuid": "other"}, footer="keep"
    )

    result = _apply(mw, envelope, overwrite=True)

    assert [(p["title"], p["action"]) for p in result["pages"]] == [(ITEM, "update")]
    assert result["pages"][0]["differs"] == ["jsondata", "jsonschema"]
    assert len(mw.calls) == 1
    assert sorted(_slot_params(mw.calls[0])) == ["slot_jsondata", "slot_jsonschema"]
    assert mw.calls[0][1]["summary"] == SUMMARY


def test_identical_existing_page_makes_no_call():
    source = make_source()
    mw = FakeMwSite(DST).add(ITEM, **source.store[ITEM])

    result = _apply(mw, _envelope(), overwrite=True)

    assert result["pages"][0]["action"] == "unchanged"
    assert mw.calls == []
