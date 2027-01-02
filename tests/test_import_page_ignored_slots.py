"""import_page when the target wiki ignores a slot of the page, see #263."""

import pytest

from osw.service.ops import pages
from osw.wtsite import SlotsIgnoredError
from tests.page_fakes import DST, ITEM, FakePage, FakeSite, fake_read_file_bytes
from tests.page_fakes import make_ctx as _ctx
from tests.page_fakes import make_source as _source


@pytest.fixture(autouse=True)
def fake_files(monkeypatch):
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)


def test_import_reports_failed_and_records_only_written_slots(monkeypatch):
    exported = pages.export_page(_ctx(_source(with_file=False)), [ITEM])
    target = FakeSite(DST)
    original_edit = FakePage.edit

    def edit_without_jsonschema(self, *args, **kwargs):
        # The target has no jsonschema role: it saves the rest and warns.
        changed = sorted(k for k, v in self._slots_changed.items() if v)
        self._slots_changed["jsonschema"] = False
        original_edit(self, *args, **kwargs)
        written = [k for k in changed if k != "jsonschema"]
        raise SlotsIgnoredError(self.title, ["jsonschema"], written)

    monkeypatch.setattr(FakePage, "edit", edit_without_jsonschema)
    ctx = _ctx(target)

    out = pages.import_page(ctx, exported["package"], exported["sha256"], dry_run=False)

    (page,) = out["pages"]
    assert page["action"] == "failed"
    assert "jsonschema" in page["error"]
    (call,) = ctx.ledger.record.call_args_list
    assert call.args == (ITEM,)
    assert call.kwargs["slots"] == ["jsondata", "main"]
    assert "jsonschema" not in target.store[ITEM]


def test_import_writes_no_ledger_entry_when_every_slot_was_ignored(monkeypatch):
    exported = pages.export_page(_ctx(_source(with_file=False)), [ITEM])
    target = FakeSite(DST)

    def edit_ignoring_everything(self, *args, **kwargs):
        changed = sorted(k for k, v in self._slots_changed.items() if v)
        raise SlotsIgnoredError(self.title, changed, [])

    monkeypatch.setattr(FakePage, "edit", edit_ignoring_everything)
    ctx = _ctx(target)

    out = pages.import_page(ctx, exported["package"], exported["sha256"], dry_run=False)

    assert out["pages"][0]["action"] == "failed"
    ctx.ledger.record.assert_not_called()
