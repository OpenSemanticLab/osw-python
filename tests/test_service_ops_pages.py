"""Unit tests for osw.service.ops.pages (export_page, import_page and their core).

Fully offline. ``FakeSite`` stands in for a ``WtSite`` and keeps pages in a dict,
so a real ``export_page`` output can be fed into a real ``import_page`` on a
second fake site. Every write (upload, edit, ledger record) goes into one shared
``log`` so the tests can check what was written and in which order.
"""

import base64
import hashlib
import json
import re
import sys

import pytest

from osw.model.page_package import PagePackagePage, PagePackagePageSlot
from osw.service import errors
from osw.service.context import Policy
from osw.service.ops import pages
from osw.service.registry import REGISTRY
from tests.page_fakes import (
    CAT1,
    CAT2,
    CAT3,
    DST,
    FILE,
    ITEM,
    PNG,
    SRC,
    FakeSite,
    fake_read_file_bytes,
)
from tests.page_fakes import (
    make_ctx as _ctx,
)
from tests.page_fakes import (
    make_source as _source,
)


@pytest.fixture(autouse=True)
def fake_files(monkeypatch):
    """Serve file bytes from ``site.files``, honoring the size limit."""
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)


def _decode(result):
    return json.loads(base64.b64decode(result["package"]))


def _package(envelope: dict):
    raw = json.dumps(envelope).encode()
    return base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest()


def _export(site=None, titles=None, **kwargs):
    site = site or _source()
    return pages.export_page(_ctx(site), titles or [ITEM], **kwargs)


def _import(target, result, **kwargs):
    kwargs.setdefault("overwrite", False)
    kwargs.setdefault("dry_run", False)
    return pages.import_page(
        _ctx(target), result["package"], result["sha256"], **kwargs
    )


def _writes(site):
    return [e for e in site.log if e[0] in ("upload", "edit", "ledger")]


def _chain():
    """ITEM is of CAT1, a subclass of CAT2, a subclass of CAT3."""
    site = FakeSite(SRC)
    site.add(ITEM, revid=10, jsondata={"type": [CAT1]})
    site.add(CAT1, revid=11, jsondata={"subclass_of": [CAT2]})
    site.add(CAT2, revid=12, jsondata={"subclass_of": [CAT3]})
    site.add(CAT3, revid=13, jsondata={"label": "end"})
    return site


# -- registration -----------------------------------------------------------
def test_registration_and_descriptions():
    export_op, import_op = REGISTRY["export_page"], REGISTRY["import_page"]
    assert export_op.writes is False and export_op.read_only_hint is True
    assert export_op.surfaces == frozenset({"mcp"})
    assert import_op.writes is True and import_op.read_only_hint is None
    assert import_op.surfaces == frozenset({"mcp"})
    assert import_op.records is None
    assert "osw page copy" in export_op.fn.__doc__
    assert "OSW_MAX_FILE_BYTES" in export_op.fn.__doc__
    assert "7.5 MB" in export_op.fn.__doc__
    assert "dry_run" in import_op.fn.__doc__
    assert pages.PAGE_PACKAGE_GUIDANCE in import_op.fn.__doc__
    assert export_op.fn.__doc__.isascii() and import_op.fn.__doc__.isascii()
    assert pages.PAGE_PACKAGE_GUIDANCE.isascii()


def test_existing_package_models_still_validate():
    page = PagePackagePage.parse_obj({
        "name": "x",
        "namespace": "NS_ITEM",
        "slots": {"main": {"urlPath": "x.slot_main.wikitext"}},
    })
    slot = page.slots["main"]
    assert slot.urlPath == "x.slot_main.wikitext"
    assert slot.content is None and slot.content_model is None
    assert page.file_content_base64 is None and page.file_sha256 is None
    assert page.file_mime is None


def test_slot_content_list_stays_list():
    assert PagePackagePageSlot(content=[]).content == []
    assert PagePackagePageSlot(content=[["a", 1]]).content == [["a", 1]]


# -- O1 ---------------------------------------------------------------------
def test_export_file_page_with_three_slots():
    result = _export(include_files=True)

    assert set(result) == {
        "titles",
        "package",
        "sha256",
        "size",
        "pages",
        "files",
        "dependencies",
        "dependencies_complete",
        "hint",
    }
    raw = base64.b64decode(result["package"], validate=True)
    assert hashlib.sha256(raw).hexdigest() == result["sha256"]
    assert result["size"] == len(raw)
    envelope = json.loads(raw)
    assert envelope["format"] == "osw-page-package" and envelope["version"] == 1
    assert envelope["titles"] == [ITEM] and result["titles"] == [ITEM]
    assert envelope["source"]["domain"] == SRC
    assert envelope["source"]["url"] == f"https://{SRC}/wiki/{ITEM}"
    assert envelope["source"]["revision_ids"] == {FILE: 5, ITEM: 77}
    assert len(envelope["pages"]) == 2
    file_page, item_page = envelope["pages"]
    assert (file_page["namespace"], file_page["name"]) == ("NS_FILE", FILE[5:])
    assert base64.b64decode(file_page["file_content_base64"]) == PNG
    assert file_page["file_sha256"] == hashlib.sha256(PNG).hexdigest()
    assert file_page["file_mime"] == "image/png"
    assert (item_page["namespace"], item_page["name"]) == ("NS_ITEM", ITEM[5:])
    assert set(item_page["slots"]) == {"main", "jsondata", "jsonschema"}
    assert item_page["slots"]["main"] == {
        "content": "== Item ==",
        "content_model": "wikitext",
    }
    assert item_page["slots"]["jsondata"]["content_model"] == "json"
    assert item_page["slots"]["jsondata"]["content"]["n"] is None
    assert "file_content_base64" not in item_page
    assert result["pages"] == [FILE, ITEM]
    assert result["files"] == [
        {"title": FILE, "size": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest()}
    ]
    assert result["dependencies"] == []
    assert result["dependencies_complete"] is True
    assert result["hint"] is None


def test_export_file_page_carries_its_own_binary():
    result = _export(titles=[FILE])

    (page,) = _decode(result)["pages"]
    assert base64.b64decode(page["file_content_base64"]) == PNG
    assert result["pages"] == [FILE]


def test_export_without_include_files_has_no_binary():
    result = _export()

    assert [p["name"] for p in _decode(result)["pages"]] == [ITEM[5:]]
    assert result["files"] == []
    assert result["dependencies"] == []


def test_export_missing_page_is_an_error():
    with pytest.raises(errors.NotFound):
        _export(titles=["Item:OSWmissing"])


# -- O2 / O15 ---------------------------------------------------------------
@pytest.mark.parametrize("big", ["slot", "file"])
def test_export_over_cap_raises_too_large_with_cli_hint(big):
    site = _source()
    if big == "slot":
        site.store[ITEM]["main"] = "x" * 3000
    else:
        site.files[FILE] = b"x" * 3000
    ctx = _ctx(site, max_file_bytes=2000)

    with pytest.raises(errors.TooLarge) as excinfo:
        pages.export_page(
            ctx, [ITEM], include_files=True, include_categories=True, category_depth=2
        )

    message = str(excinfo.value)
    assert f'osw page copy "{ITEM}"' in message
    assert f"--source {SRC}" in message
    assert "--target <TARGET_DOMAIN>" in message
    assert "--include-files" in message
    assert "--include-categories" in message
    assert "--category-depth 2" in message


def test_export_over_cap_hint_omits_flags_not_given():
    site = _source(with_file=False)
    site.store[ITEM]["main"] = "x" * 3000

    with pytest.raises(errors.TooLarge) as excinfo:
        pages.export_page(_ctx(site, max_file_bytes=2000), [ITEM])

    for flag in (
        "--include-files",
        "--include-categories",
        "--category-depth",
        "--include-properties",
        "--include-templates",
    ):
        assert flag not in str(excinfo.value)


def test_export_over_cap_returns_no_package_through_bound_op():
    from osw.service.registry import bind

    site = _source(with_file=False)
    site.store[ITEM]["main"] = "x" * 3000
    ctx = _ctx(site, max_file_bytes=2000)
    ctx.policy = Policy(errors_as_dicts=True)

    result = bind(REGISTRY["export_page"], ctx)([ITEM])

    assert "package" not in result
    assert "osw page copy" in json.dumps(result)


def test_build_envelope_without_cap_has_no_limit():
    site = _source()
    site.files[FILE] = b"x" * 3000
    ctx = _ctx(site, max_file_bytes=1000)

    envelope, info = pages.build_envelope(ctx, [ITEM], include_files=True, cap=None)

    assert info["files"][0]["size"] == 3000
    assert len(envelope.pages) == 2


# -- O3 ---------------------------------------------------------------------
def _bad_digest(result):
    return result["package"], "0" * 64


def _bad_base64(result):
    return result["package"] + "!", result["sha256"]


def _unknown_version(result):
    envelope = _decode(result)
    envelope["version"] = 2
    return _package(envelope)


def _unknown_format(result):
    envelope = _decode(result)
    envelope["format"] = "other"
    return _package(envelope)


def _not_json(result):
    return (
        base64.b64encode(b"not json").decode(),
        hashlib.sha256(b"not json").hexdigest(),
    )


def _bad_file_digest(result):
    envelope = _decode(result)
    envelope["pages"][0]["file_sha256"] = "0" * 64
    return _package(envelope)


def _unknown_namespace(result):
    envelope = _decode(result)
    envelope["pages"][0]["namespace"] = "NS_NOPE"
    return _package(envelope)


def _unknown_slot(result):
    envelope = _decode(result)
    envelope["pages"][-1]["slots"]["nope"] = {
        "content": "x",
        "content_model": "wikitext",
    }
    return _package(envelope)


@pytest.mark.parametrize(
    "corrupt",
    [
        _bad_digest,
        _bad_base64,
        _unknown_version,
        _unknown_format,
        _not_json,
        _bad_file_digest,
        _unknown_namespace,
        _unknown_slot,
    ],
)
def test_import_refuses_bad_package_before_any_write(corrupt):
    result = _export(include_files=True)
    package, digest = corrupt(result)
    target = FakeSite(DST)
    ctx = _ctx(target)

    with pytest.raises(errors.OpError):
        pages.import_page(ctx, package, digest, overwrite=True, dry_run=False)

    assert _writes(target) == []
    ctx.ledger.record.assert_not_called()
    assert target.store == {}


def test_import_refuses_package_over_cap_before_any_write():
    result = _export(include_files=True)
    target = FakeSite(DST)
    ctx = _ctx(target, max_file_bytes=500)

    with pytest.raises(errors.TooLarge):
        pages.import_page(
            ctx, result["package"], result["sha256"], overwrite=True, dry_run=False
        )

    assert _writes(target) == []


# -- O4 ---------------------------------------------------------------------
def test_import_dry_run_writes_nothing():
    result = _export(include_files=True)
    target = FakeSite(DST).add(ITEM, jsondata={"old": 1})
    ctx = _ctx(target)

    out = pages.import_page(
        ctx, result["package"], result["sha256"], overwrite=True, dry_run=True
    )

    assert out["dry_run"] is True
    assert [(p["title"], p["action"]) for p in out["pages"]] == [
        (FILE, "create"),
        (ITEM, "update"),
    ]
    assert _writes(target) == []
    ctx.ledger.record.assert_not_called()
    assert target.store == {ITEM: {"main": "", "jsondata": {"old": 1}}}


def test_import_defaults_to_dry_run():
    result = _export()
    target = FakeSite(DST)
    ctx = _ctx(target)

    out = pages.import_page(ctx, result["package"], result["sha256"])

    assert out["dry_run"] is True
    assert out["pages"][0]["action"] == "create"
    assert _writes(target) == []


# -- O5 ---------------------------------------------------------------------
def test_import_no_overwrite_skips_existing():
    result = _export()
    target = FakeSite(DST).add(ITEM, main="other", jsondata={"x": 1})

    out = _import(target, result, overwrite=False)

    (entry,) = out["pages"]
    assert entry["action"] == "skip"
    assert entry["differs"] == ["main", "jsondata", "jsonschema"]
    assert _writes(target) == []
    assert target.store[ITEM]["main"] == "other"


def test_import_overwrite_writes_existing():
    result = _export()
    target = FakeSite(DST).add(ITEM, main="other")

    out = _import(target, result, overwrite=True)

    assert out["pages"][0]["action"] == "update"
    assert target.store[ITEM]["main"] == "== Item =="


def test_import_identical_page_is_unchanged():
    result = _export()
    target = FakeSite(DST)
    _import(target, result)
    target.log.clear()

    out = _import(target, result, overwrite=True)

    assert out["pages"][0]["action"] == "unchanged"
    assert out["pages"][0]["differs"] == []
    assert _writes(target) == []


# -- O6 ---------------------------------------------------------------------
def test_import_uploads_before_single_edit():
    result = _export(include_files=True)
    target = FakeSite(DST)

    out = _import(target, result)

    kinds = [(e[0], e[1]) for e in _writes(target)]
    assert kinds == [
        ("upload", FILE[5:]),
        ("edit", FILE),
        ("ledger", FILE),
        ("edit", ITEM),
        ("ledger", ITEM),
    ]
    edits = [e for e in target.log if e[0] == "edit"]
    assert len(edits) == 2  # one edit per page
    assert edits[1][3] == ["jsondata", "jsonschema", "main"]  # all slots in one call
    assert target.files[FILE] == PNG
    assert [p["action"] for p in out["pages"]] == ["create", "create"]


def test_import_matching_file_is_not_uploaded_again_but_slots_are_edited():
    result = _export(include_files=True)
    target = FakeSite(DST).add(FILE, main="old text")
    target.files[FILE] = PNG

    out = _import(target, result, overwrite=True)

    assert not [e for e in target.log if e[0] == "upload"]
    assert out["pages"][0]["action"] == "update"
    assert out["pages"][0]["differs"] == ["main", "jsondata"]
    assert target.store[FILE]["main"] == "file text"


def test_import_differing_file_is_uploaded():
    result = _export(include_files=True)
    target = FakeSite(DST).add(FILE, main="file text", jsondata={"name": "b.png"})
    target.files[FILE] = b"other"

    out = _import(target, result, overwrite=True)

    assert out["pages"][0]["differs"] == ["file"]
    assert target.files[FILE] == PNG


# -- O7 ---------------------------------------------------------------------
def test_import_result_has_no_content():
    site = _source()
    site.store[ITEM]["main"] = "SECRET-WIKITEXT-MARKER"
    site.store[ITEM]["jsondata"]["marker"] = "SECRET-JSON-MARKER"
    result = pages.export_page(_ctx(site), [ITEM], include_files=True)
    target = FakeSite(DST).add(ITEM, main="different")
    file_b64 = base64.b64encode(PNG).decode()

    for dry_run in (True, False):
        out = pages.import_page(
            _ctx(target),
            result["package"],
            result["sha256"],
            overwrite=True,
            dry_run=dry_run,
        )
        text = json.dumps(out)
        assert "SECRET-WIKITEXT-MARKER" not in text
        assert "SECRET-JSON-MARKER" not in text
        assert file_b64[:40] not in text
        assert result["package"][:40] not in text
        assert set(out) == {
            "dry_run",
            "pages",
            "dependencies",
            "dependencies_complete",
            "warnings",
            "guidance",
        }
        assert set(out["pages"][0]) == {
            "title",
            "role",
            "action",
            "differs",
            "file_sha256",
            "error",
        }


# -- O9 ---------------------------------------------------------------------
def test_import_partial_failure():
    site = _chain()
    result = pages.export_page(
        _ctx(site), [ITEM], include_categories=True, category_depth=2
    )
    target = FakeSite(DST)
    target.fail_edit.add(CAT1)
    # package order: CAT2, CAT1, ITEM. CAT1 (second) fails; ITEM is not processed.

    out = _import(target, result)

    assert [(p["title"], p["action"]) for p in out["pages"]] == [
        (CAT2, "create"),
        (CAT1, "failed"),
    ]
    assert out["pages"][1]["error"] == f"edit of {CAT1} failed"
    ledger_titles = [e[1] for e in target.log if e[0] == "ledger"]
    assert ledger_titles == [CAT2]  # written page recorded, failed one not
    assert ITEM not in target.store


def test_import_failure_keeps_ledger_record_of_written_pages_in_order():
    site = _chain()
    result = pages.export_page(
        _ctx(site), [ITEM], include_categories=True, category_depth=2
    )
    target = FakeSite(DST)
    target.fail_edit.add(CAT1)

    _import(target, result)

    order = [(e[0], e[1]) for e in target.log]
    assert order.index(("ledger", CAT2)) < order.index(("edit", CAT1))


def test_import_upload_then_edit_fails_records_page_with_no_slots():
    result = _export(include_files=True)
    target = FakeSite(DST)
    target.fail_edit.add(FILE)
    ctx = _ctx(target)

    out = pages.import_page(
        ctx, result["package"], result["sha256"], overwrite=False, dry_run=False
    )

    assert [(p["title"], p["action"]) for p in out["pages"]] == [(FILE, "failed")]
    (call,) = ctx.ledger.record.call_args_list
    assert call.args == (FILE,)
    assert call.kwargs["slots"] == []
    assert call.kwargs["op"] == "create"
    assert call.kwargs["tool"] == "import_page"
    assert target.files[FILE] == PNG  # the upload stands


def test_import_upload_failure_is_a_failed_page_without_ledger_record():
    result = _export(include_files=True)
    target = FakeSite(DST)
    target.mw_site.upload.side_effect = lambda **kw: {"result": "Warning"}
    ctx = _ctx(target)

    out = pages.import_page(
        ctx, result["package"], result["sha256"], overwrite=False, dry_run=False
    )

    assert out["pages"][0]["action"] == "failed"
    assert "did not succeed" in out["pages"][0]["error"]
    ctx.ledger.record.assert_not_called()


# -- ledger -----------------------------------------------------------------
def test_import_records_each_written_page():
    result = _export(include_files=True)
    target = FakeSite(DST)
    ctx = _ctx(target)

    pages.import_page(
        ctx, result["package"], result["sha256"], overwrite=False, dry_run=False
    )

    calls = {c.args[0]: c.kwargs for c in ctx.ledger.record.call_args_list}
    assert set(calls) == {FILE, ITEM}
    assert calls[ITEM] == {
        "op": "create",
        "tool": "import_page",
        "slots": ["main", "jsondata", "jsonschema"],
        "namespace": "Item",
        "uuid": "a" * 32,
    }
    assert calls[FILE]["namespace"] == "File"
    assert calls[FILE]["uuid"] is None


def test_import_records_update_for_existing_page():
    result = _export()
    target = FakeSite(DST).add(ITEM, main="old")
    ctx = _ctx(target)

    pages.import_page(
        ctx, result["package"], result["sha256"], overwrite=True, dry_run=False
    )

    assert ctx.ledger.record.call_args.kwargs["op"] == "update"


# -- O10 --------------------------------------------------------------------
def test_round_trip_export_into_import():
    source = _source()
    source.add(CAT1, revid=3, jsondata={"label": "c"}, jsonschema={"x": []})
    source.store[ITEM]["jsondata"]["type"] = [CAT1]
    result = pages.export_page(
        _ctx(source), [ITEM], include_files=True, include_categories=True
    )
    target = FakeSite(DST)

    out = pages.import_page(
        _ctx(target),
        result["package"],
        result["sha256"],
        overwrite=False,
        dry_run=False,
    )

    assert [(p["title"], p["role"], p["action"]) for p in out["pages"]] == [
        (CAT1, "dependency", "create"),
        (FILE, "file", "create"),
        (ITEM, "page", "create"),
    ]
    assert out["dependencies"] == [{"title": CAT1, "status": "created"}]
    for title in (ITEM, FILE, CAT1):
        assert target.store[title] == source.store[title], title
    assert target.files == {FILE: PNG}
    assert target.store[ITEM]["jsondata"]["n"] is None
    assert target.store[ITEM]["jsondata"]["empty"] == []
    assert target.store[CAT1]["jsonschema"] == {"x": []}


# -- O12 / O13 --------------------------------------------------------------
def test_export_category_depth_one():
    result = pages.export_page(
        _ctx(_chain()),
        [ITEM],
        include_categories=True,
        category_depth=1,
        max_dependencies=50,
    )

    assert result["dependencies"] == [
        {"title": CAT1, "depth": 1, "included": True, "kind": "category"},
        {"title": CAT2, "depth": 2, "included": False, "kind": "category"},
    ]
    assert result["dependencies_complete"] is True
    assert result["hint"] is None
    assert result["pages"] == [CAT1, ITEM]


def test_export_categories_off_lists_the_direct_category_only():
    result = pages.export_page(_ctx(_chain()), [ITEM])

    assert result["pages"] == [ITEM]
    assert result["dependencies"] == [
        {"title": CAT1, "depth": 1, "included": False, "kind": "category"}
    ]


def test_export_category_and_its_parent_parent_first_absent_at_depth_one():
    site = FakeSite(SRC)
    site.add(ITEM, revid=1, jsondata={"type": [CAT1]})
    site.add(CAT1, revid=2, jsondata={"subclass_of": [CAT2]})
    site.add(CAT2, revid=3, jsondata={"label": "parent"})

    both = pages.export_page(_ctx(site), [ITEM], include_categories=True)
    one = pages.export_page(
        _ctx(site), [ITEM], include_categories=True, category_depth=1
    )

    assert both["pages"] == [CAT2, CAT1, ITEM]
    assert one["pages"] == [CAT1, ITEM]


def test_export_requested_category_takes_its_parents_as_direct_references():
    site = FakeSite(SRC)
    site.add(CAT1, revid=2, jsondata={"subclass_of": [CAT2], "type": [CAT3]})
    site.add(CAT2, revid=3, jsondata={"label": "parent"})
    site.add(CAT3, revid=4, jsondata={"label": "meta"})

    on = pages.export_page(
        _ctx(site), [CAT1], include_categories=True, category_depth=1
    )
    off = pages.export_page(_ctx(site), [CAT1])

    assert on["pages"] == [CAT2, CAT1]
    assert off["pages"] == [CAT1]
    assert off["dependencies"] == [
        {"title": CAT2, "depth": 1, "included": False, "kind": "category"}
    ]


def test_export_category_parents_from_allof_and_context_urls():
    site = FakeSite(SRC)
    site.add(ITEM, revid=1, jsondata={"type": [CAT1]})
    site.add(
        CAT1,
        revid=2,
        jsonschema={
            "allOf": [{"$ref": f"/wiki/{CAT2}?action=raw"}],
            "@context": [f"/wiki/{CAT3}?action=raw", {"x": "y"}],
        },
    )
    site.add(CAT2, revid=3, jsondata={"label": "two"})
    site.add(CAT3, revid=4, jsondata={"label": "three"})

    result = pages.export_page(_ctx(site), [ITEM], include_categories=True)

    assert sorted(result["pages"][:2]) == sorted([CAT2, CAT3])
    assert result["pages"][2:] == [CAT1, ITEM]


def test_export_category_walk_never_follows_the_type_of_a_category():
    site = FakeSite(SRC)
    site.add(ITEM, revid=1, jsondata={"type": [CAT1]})
    site.add(CAT1, revid=2, jsondata={"type": [CAT2]})
    site.add(CAT2, revid=3, jsondata={"label": "meta"})

    result = pages.export_page(_ctx(site), [ITEM], include_categories=True)

    assert result["pages"] == [CAT1, ITEM]


def test_export_never_collects_items_with_all_flags_on():
    other = "Item:OSW" + "e" * 32
    site = _chain()
    site.store[ITEM]["jsondata"]["related"] = other
    site.add(other, revid=3, jsondata={"label": "other"})

    result = pages.export_page(
        _ctx(site),
        [ITEM],
        include_files=True,
        include_categories=True,
        include_properties=True,
        include_templates=True,
    )

    assert other not in result["pages"]
    assert all(d["title"] != other for d in result["dependencies"])
    assert result["pages"] == [CAT3, CAT2, CAT1, ITEM]


def test_export_category_depth_must_be_positive():
    with pytest.raises(errors.InvalidInput, match="category_depth"):
        _export(include_categories=True, category_depth=0)


def test_export_dependency_pages_deepest_first():
    result = pages.export_page(
        _ctx(_chain()), [ITEM], include_categories=True, category_depth=3
    )

    assert result["pages"] == [CAT3, CAT2, CAT1, ITEM]


def test_export_dependency_missing_on_source_is_not_included():
    site = _chain()
    del site.store[CAT1]

    result = pages.export_page(_ctx(site), [ITEM], include_categories=True)

    assert result["dependencies"] == [
        {"title": CAT1, "depth": 1, "included": False, "kind": "category"}
    ]
    assert result["pages"] == [ITEM]


def test_export_max_dependencies_incomplete():
    result = pages.export_page(
        _ctx(_chain()), [ITEM], include_categories=True, max_dependencies=2
    )

    assert [d["title"] for d in result["dependencies"]] == [CAT1, CAT2]
    assert result["dependencies_complete"] is False
    assert result["hint"]
    assert "not checked" in result["hint"]


def test_export_max_dependencies_exactly_chain_length_is_complete():
    result = pages.export_page(
        _ctx(_chain()), [ITEM], include_categories=True, max_dependencies=3
    )

    assert len(result["dependencies"]) == 3
    assert result["dependencies_complete"] is True
    assert result["hint"] is None


def test_export_max_dependencies_counts_listed_dependencies_of_every_type():
    site = FakeSite(SRC)
    site.add(
        ITEM,
        revid=1,
        jsondata={"type": [CAT1]},
        jsonschema={"@context": [{"a": {"@id": "Property:A"}, "b": "Property:B"}]},
    )
    site.add(CAT1, revid=2)

    result = pages.export_page(_ctx(site), [ITEM], max_dependencies=2)

    assert len(result["dependencies"]) == 2
    assert result["dependencies_complete"] is False


def _typed_source():
    """ITEM of CAT1; CAT1 has a property, a template, and a file in its jsondata."""
    site = FakeSite(SRC)
    site.add(ITEM, revid=10, jsondata={"type": [CAT1]})
    site.add(
        CAT1,
        revid=11,
        jsondata={"label": "c", "icon": FILE},
        jsonschema={
            "@context": [{"name": {"@id": "Property:HasName"}}],
            "allOf": [{"$ref": "/wiki/JsonSchema:Base?action=raw"}],
        },
    )
    site.add("Property:HasName", revid=12, main="prop")
    site.add("JsonSchema:Base", revid=13, jsonschema={"title": "base"})
    site.add(FILE, revid=14, main="file text", jsondata={"name": "b.png"})
    site.files[FILE] = PNG
    return site


def test_export_properties_and_templates_follow_their_own_flags():
    site = _typed_source()
    categories = {"include_categories": True}

    plain = pages.export_page(_ctx(site), [ITEM], **categories)
    props = pages.export_page(_ctx(site), [ITEM], include_properties=True, **categories)
    templates = pages.export_page(
        _ctx(site), [ITEM], include_templates=True, **categories
    )
    both = pages.export_page(
        _ctx(site),
        [ITEM],
        include_properties=True,
        include_templates=True,
        **categories,
    )

    assert plain["pages"] == [CAT1, ITEM]
    assert props["pages"] == ["Property:HasName", CAT1, ITEM]
    assert templates["pages"] == ["JsonSchema:Base", CAT1, ITEM]
    assert both["pages"] == ["Property:HasName", "JsonSchema:Base", CAT1, ITEM]
    assert {(d["title"], d["kind"], d["included"]) for d in both["dependencies"]} == {
        (CAT1, "category", True),
        ("Property:HasName", "property", True),
        ("JsonSchema:Base", "template", True),
    }


def test_export_properties_of_a_category_need_include_categories():
    site = _typed_source()

    result = pages.export_page(
        _ctx(site), [ITEM], include_properties=True, include_templates=True
    )

    # only direct references of the requested page count, and there are none
    assert result["pages"] == [ITEM]
    assert [d["title"] for d in result["dependencies"]] == [CAT1]


def test_export_properties_of_the_requested_page_when_switched_off_are_listed():
    site = FakeSite(SRC)
    site.add(
        ITEM,
        revid=1,
        jsonschema={
            "@context": [{"n": {"@id": "Property:HasName"}}],
            "x": {"$ref": "/wiki/JsonSchema:Base?action=raw"},
        },
    )

    result = pages.export_page(_ctx(site), [ITEM])

    assert result["pages"] == [ITEM]
    assert sorted(
        (d["title"], d["kind"], d["included"]) for d in result["dependencies"]
    ) == [
        ("JsonSchema:Base", "template", False),
        ("Property:HasName", "property", False),
    ]


def test_export_files_of_an_included_category_need_the_flags():
    site = _typed_source()

    with_files = pages.export_page(
        _ctx(site), [ITEM], include_files=True, include_categories=True
    )
    no_categories = pages.export_page(_ctx(site), [ITEM], include_files=True)
    no_files = pages.export_page(_ctx(site), [ITEM], include_categories=True)

    assert with_files["pages"] == [CAT1, FILE, ITEM]
    assert [f["title"] for f in with_files["files"]] == [FILE]
    package = _decode(with_files)
    file_page = next(p for p in package["pages"] if p["name"] == FILE[5:])
    assert base64.b64decode(file_page["file_content_base64"]) == PNG
    assert FILE not in no_categories["pages"] and no_categories["files"] == []
    assert FILE not in no_files["pages"] and no_files["files"] == []


def test_export_file_of_a_missing_file_page_gives_a_hint_once():
    site = FakeSite(SRC)
    gone = "File:OSW" + "d" * 32 + ".png"
    site.add(ITEM, revid=1, jsondata={"type": [CAT1], "a": gone})
    site.add(CAT1, revid=2, jsondata={"icon": gone})

    result = pages.export_page(
        _ctx(site), [ITEM], include_files=True, include_categories=True
    )

    assert result["pages"] == [CAT1, ITEM]
    assert result["hint"] == f"File page '{gone}' does not exist on the source."


def test_export_two_titles_in_the_given_order():
    site = _source()
    site.add(CAT1, revid=3, jsondata={"label": "c"})

    result = pages.export_page(_ctx(site), [ITEM, CAT1], include_files=True)

    assert result["titles"] == [ITEM, CAT1]
    assert result["pages"] == [FILE, ITEM, CAT1]
    assert _decode(result)["titles"] == [ITEM, CAT1]
    out = _import(FakeSite(DST), result, dry_run=True)
    assert [(p["title"], p["role"]) for p in out["pages"]] == [
        (FILE, "file"),
        (ITEM, "page"),
        (CAT1, "page"),
    ]


def test_export_removes_duplicate_titles_and_keeps_the_order():
    site = _source()
    site.add(CAT1, revid=3, jsondata={"label": "c"})

    result = pages.export_page(_ctx(site), [CAT1, ITEM, CAT1])

    assert result["titles"] == [CAT1, ITEM]
    assert result["pages"] == [CAT1, ITEM]


def test_export_missing_titles_are_named():
    site = _source()

    with pytest.raises(errors.NotFound) as excinfo:
        pages.export_page(_ctx(site), [ITEM, "Item:OSWmissing1", "Item:OSWmissing2"])

    assert "Item:OSWmissing1" in str(excinfo.value)
    assert "Item:OSWmissing2" in str(excinfo.value)
    assert ITEM not in str(excinfo.value)


def test_export_needs_at_least_one_title():
    with pytest.raises(errors.InvalidInput, match="titles"):
        pages.export_page(_ctx(_source()), [])


def test_package_without_titles_and_kind_still_imports():
    """A package made before ``titles`` and ``kind`` existed."""
    result = pages.export_page(_ctx(_dep_source()), [ITEM], include_categories=True)
    package = _decode(result)
    del package["titles"]
    for dependency in package["dependencies"]:
        del dependency["kind"]
    package_text, digest = _package(package)
    target = FakeSite(DST)

    out = pages.import_page(
        _ctx(target), package_text, digest, overwrite=False, dry_run=False
    )

    assert [(p["title"], p["role"], p["action"]) for p in out["pages"]] == [
        (CAT1, "dependency", "create"),
        (ITEM, "page", "create"),
    ]
    assert out["dependencies"] == [{"title": CAT1, "status": "created"}]


# -- O14 / dependency statuses ----------------------------------------------
def _dep_source():
    site = FakeSite(SRC)
    site.add(ITEM, revid=10, jsondata={"type": [CAT1]})
    site.add(CAT1, revid=11, jsondata={"label": "source"}, jsonschema={"s": 1})
    return site


def test_import_existing_dependency_differs_not_written():
    result = pages.export_page(_ctx(_dep_source()), [ITEM], include_categories=True)
    target = FakeSite(DST).add(CAT1, jsondata={"label": "target"}, jsonschema={"s": 1})

    out = _import(target, result, overwrite=True)

    dep_entry = out["pages"][0]
    assert (dep_entry["title"], dep_entry["role"]) == (CAT1, "dependency")
    assert dep_entry["action"] == "skip"
    assert dep_entry["differs"] == ["jsondata"]
    assert out["dependencies"] == [{"title": CAT1, "status": "exists_differs"}]
    assert out["guidance"] == pages.PAGE_PACKAGE_GUIDANCE
    assert target.store[CAT1]["jsondata"] == {"label": "target"}
    assert CAT1 not in [e[1] for e in target.log if e[0] in ("edit", "ledger")]
    assert target.store[ITEM]["jsondata"] == {"type": [CAT1]}  # the page is written


def test_import_identical_dependency_is_exists_identical_without_guidance():
    result = pages.export_page(_ctx(_dep_source()), [ITEM], include_categories=True)
    target = FakeSite(DST).add(CAT1, jsondata={"label": "source"}, jsonschema={"s": 1})

    out = _import(target, result, overwrite=True)

    assert out["pages"][0]["action"] == "unchanged"
    assert out["dependencies"] == [{"title": CAT1, "status": "exists_identical"}]
    assert out["guidance"] is None


def test_import_missing_included_dependency_dry_run_and_write():
    result = pages.export_page(_ctx(_dep_source()), [ITEM], include_categories=True)
    target = FakeSite(DST)

    dry = _import(target, result, dry_run=True)
    assert dry["pages"][0]["action"] == "create"
    assert dry["dependencies"] == [{"title": CAT1, "status": "missing"}]
    assert dry["guidance"] == pages.PAGE_PACKAGE_GUIDANCE
    assert _writes(target) == []

    written = _import(target, result)
    assert written["dependencies"] == [{"title": CAT1, "status": "created"}]
    assert target.store[CAT1]["jsondata"] == {"label": "source"}


def test_import_not_included_dependencies_are_missing_or_unchecked():
    result = pages.export_page(_ctx(_dep_source()), [ITEM])
    missing = FakeSite(DST)
    present = FakeSite(DST).add(CAT1, jsondata={"label": "x"})

    out_missing = _import(missing, result, dry_run=True)
    out_present = _import(present, result, dry_run=True)

    assert out_missing["dependencies"] == [{"title": CAT1, "status": "missing"}]
    assert out_present["dependencies"] == [
        {"title": CAT1, "status": "exists_unchecked"}
    ]
    assert out_present["guidance"] == pages.PAGE_PACKAGE_GUIDANCE


def test_import_incomplete_dependencies_set_guidance():
    result = pages.export_page(
        _ctx(_chain()), [ITEM], include_categories=True, max_dependencies=1
    )
    target = FakeSite(DST).add(CAT1, jsondata={"x": 1})

    out = _import(target, result, dry_run=True)

    assert out["dependencies_complete"] is False
    assert out["guidance"] == pages.PAGE_PACKAGE_GUIDANCE


def test_import_without_dependencies_has_no_guidance():
    result = pages.export_page(_ctx(_chain()), [CAT3])

    out = _import(FakeSite(DST), result, dry_run=True)

    assert out["dependencies"] == []
    assert out["guidance"] is None


# -- O18 --------------------------------------------------------------------
def test_import_edit_summary_has_source_url_and_revision():
    source = _chain()
    result = pages.export_page(_ctx(source), [ITEM], include_categories=True)
    target = FakeSite(DST)

    _import(target, result)

    summaries = {e[1]: e[2] for e in target.log if e[0] == "edit"}
    assert summaries[ITEM] == (
        f"[osw import_page] copied from https://{SRC}/wiki/{ITEM} revision 10"
    )
    assert summaries[CAT1] == (
        f"[osw import_page] copied from https://{SRC}/wiki/{CAT1} revision 11"
    )


def test_import_upload_summary_has_source_url_and_revision():
    result = _export(include_files=True)
    target = FakeSite(DST)

    _import(target, result)

    (upload,) = [e for e in target.log if e[0] == "upload"]
    assert upload[2] == (
        f"[osw import_page] copied from https://{SRC}/wiki/{FILE} revision 5"
    )


# -- D9 ---------------------------------------------------------------------
def _entity_schema(declared):
    properties = {"uuid": {}}
    if declared:
        properties["copied_from"] = {"type": "object"}
    return {"properties": properties}


def test_import_writes_copied_from_when_declared():
    result = _export()
    target = FakeSite(DST).add(
        pages.ENTITY_CATEGORY_TITLE, jsonschema=_entity_schema(True)
    )

    out = _import(target, result)

    written = target.store[ITEM]["jsondata"]["copied_from"]
    assert written["url"] == f"https://{SRC}/wiki/{ITEM}"
    assert written["revision_id"] == 77
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", written["copied_at"])
    assert out["warnings"] == []


def test_import_does_not_write_copied_from_when_not_declared():
    result = _export()
    target = FakeSite(DST).add(
        pages.ENTITY_CATEGORY_TITLE, jsonschema=_entity_schema(False)
    )

    _import(target, result)

    assert "copied_from" not in target.store[ITEM]["jsondata"]
    assert target.store[ITEM]["jsondata"] == _source().store[ITEM]["jsondata"]


def test_import_does_not_write_copied_from_without_entity_category():
    result = _export()
    target = FakeSite(DST)

    out = _import(target, result)

    assert "copied_from" not in target.store[ITEM]["jsondata"]
    assert out["warnings"] == []


def test_import_entity_category_unreadable_warns_and_skips_copied_from():
    result = _export()
    target = FakeSite(DST)
    real_get_page = target.get_page

    def get_page(param):
        if param.titles == [pages.ENTITY_CATEGORY_TITLE]:
            raise RuntimeError("boom")
        return real_get_page(param)

    target.get_page = get_page

    out = _import(target, result)

    assert "copied_from" not in target.store[ITEM]["jsondata"]
    assert len(out["warnings"]) == 1 and "boom" in out["warnings"][0]
    assert out["pages"][0]["action"] == "create"


def test_import_compare_ignores_copied_from():
    result = _export()
    target = FakeSite(DST).add(
        pages.ENTITY_CATEGORY_TITLE, jsonschema=_entity_schema(True)
    )
    _import(target, result)
    assert "copied_from" in target.store[ITEM]["jsondata"]
    target.log.clear()

    out = _import(target, result, overwrite=True)

    assert out["pages"][0]["action"] == "unchanged"
    assert _writes(target) == []


# -- size limit edge cases --------------------------------------------------
def test_export_non_ascii_package_below_cap_is_not_refused():
    site = FakeSite(SRC).add(ITEM, main="\u4e2d" * 600)
    envelope, info = pages.build_envelope(_ctx(site), [ITEM], cap=None)
    size = pages.export_result(envelope, info)["size"]

    envelope, info = pages.build_envelope(_ctx(site), [ITEM], cap=size + 100)

    assert pages.export_result(envelope, info)["size"] == size


def test_export_without_cap_reads_file_without_a_huge_read_size(monkeypatch):
    from unittest.mock import MagicMock

    from osw.service.ops import files

    def read(n=None):
        if n is not None and n > sys.maxsize:
            raise OverflowError("read size too large")
        return PNG

    stream = MagicMock()
    stream.read.side_effect = read
    stream.headers = {"Content-Type": "image/png"}
    wf = MagicMock()
    wf.get.return_value = stream
    monkeypatch.setattr(files, "_file_controller", lambda ctx, title, page=None: wf)
    monkeypatch.setattr(pages, "read_file_bytes", files.read_file_bytes)
    site = _source()

    _envelope, info = pages.build_envelope(
        _ctx(site), [ITEM], include_files=True, cap=None
    )

    assert info["files"][0]["size"] == len(PNG)


def test_source_url_encodes_spaces_and_special_characters():
    title = "Item:My page/sub \u00e4?"
    site = FakeSite(SRC).add(title, revid=3, main="text")
    envelope, _info = pages.build_envelope(_ctx(site), [title], cap=None)
    target = FakeSite(DST)

    pages.apply_envelope(
        _ctx(target), envelope, overwrite=False, dry_run=False, tool="import_page"
    )

    url = f"https://{SRC}/wiki/Item:My_page/sub_%C3%A4%3F"
    assert envelope.source.url == url
    edits = [entry for entry in target.log if entry[0] == "edit"]
    assert edits[0][2] == f"[osw import_page] copied from {url} revision 3"


def test_export_refuses_a_title_with_a_fragment():
    site = _source()

    with pytest.raises(errors.InvalidInput, match=re.escape(f"'{ITEM}'")):
        pages.build_envelope(_ctx(site), [ITEM + "#OSW" + "c" * 32], cap=None)


def test_import_refuses_a_page_title_with_a_fragment():
    site = _source()
    envelope, _info = pages.build_envelope(_ctx(site), [ITEM], cap=None)
    envelope.pages[-1].name += "#OSW" + "c" * 32
    target = FakeSite(DST)

    with pytest.raises(errors.InvalidInput, match="#"):
        pages.apply_envelope(
            _ctx(target), envelope, overwrite=False, dry_run=False, tool="import_page"
        )

    assert target.log == []


def test_export_templates_ignore_items_and_other_namespaces():
    other = "Item:OSW" + "e" * 32
    site = FakeSite(SRC)
    site.add(ITEM, revid=1, jsondata={"type": [CAT1]})
    site.add(
        CAT1,
        revid=2,
        jsonschema={
            "x": f"/wiki/{other}?action=raw",
            "y": "/wiki/JsonSchema:X?action=raw",
        },
    )
    site.add(other, revid=3, jsondata={"label": "other"})
    site.add("JsonSchema:X", revid=4, jsonschema={"title": "x"})

    result = pages.export_page(
        _ctx(site), [ITEM], include_categories=True, include_templates=True
    )

    assert "JsonSchema:X" in result["pages"]
    assert other not in result["pages"]
    assert all(d["title"] != other for d in result["dependencies"])


def test_category_parents_keep_non_ascii_characters_in_allof_and_context():
    class _Page:
        def get_slot_content(self, slot):
            if slot != "jsonschema":
                return None
            return {
                "allOf": [{"$ref": "/wiki/Category:Größe?action=raw"}],
                "@context": ["/wiki/Category:Maß?action=raw"],
            }

    assert pages._category_parents(_Page()) == ["Category:Größe", "Category:Maß"]
