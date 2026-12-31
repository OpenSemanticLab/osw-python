"""Snapshot of the page transfer outputs, taken before the move to shared WtPage code.

A File page, a subpage title with a space and a non-ASCII character and an empty
main slot go through ``export_page``, ``write_package_dir`` and ``import_page``.
The decoded package JSON, the export and import results and the writes to the
target must stay byte-identical to ``fixtures/page_transfer_snapshot.json``.
Set ``OSW_UPDATE_SNAPSHOT=1`` to write the file again.
"""

import base64
import hashlib
import json
import os
from pathlib import Path

import pytest

from osw.service.ops import pages
from tests.page_fakes import (
    DST,
    FILE,
    PNG,
    SRC,
    FakeSite,
    fake_read_file_bytes,
)
from tests.page_fakes import make_ctx as _ctx

SNAPSHOT = Path(__file__).parent / "fixtures" / "page_transfer_snapshot.json"
SUBPAGE = "Item:OSW" + "c" * 32 + "/Süb päge"
EXPORTED_AT = "2026-01-02T03:04:05Z"


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(pages, "read_file_bytes", fake_read_file_bytes)
    monkeypatch.setattr(pages, "_now", lambda: EXPORTED_AT)


def _jsonable(log):
    out = []
    for entry in log:
        out.append([
            hashlib.sha256(x).hexdigest() if isinstance(x, bytes) else x for x in entry
        ])
    return out


def _snapshot(tmp_path):
    source = FakeSite(SRC)
    source.add(
        SUBPAGE,
        revid=9,
        main="",
        jsondata={"uuid": "c" * 32, "name": "Süb ä", "image": FILE, "n": None},
        footer="foot ä",
    )
    source.add(FILE, revid=4, main="file text", jsondata={"name": "b.png"})
    source.files[FILE] = PNG

    exported = pages.export_page(_ctx(source), [SUBPAGE], include_files=True)
    package = json.loads(base64.b64decode(exported["package"]))
    envelope, _ = pages.build_envelope(
        _ctx(source), [SUBPAGE], include_files=True, cap=None
    )
    written = pages.write_package_dir(envelope, tmp_path)
    target = FakeSite(DST)
    imported = pages.import_page(
        _ctx(target),
        exported["package"],
        exported["sha256"],
        overwrite=False,
        dry_run=False,
    )
    return {
        "package": package,
        "export": {k: v for k, v in exported.items() if k != "package"},
        "save_package": {
            "files": written["files"],
            "packages_json": (tmp_path / "packages.json").read_text(encoding="utf-8"),
        },
        "import": imported,
        "target_writes": _jsonable(target.log),
        "target_store": target.store,
    }


def test_page_transfer_output_is_unchanged(tmp_path):
    actual = json.loads(json.dumps(_snapshot(tmp_path), ensure_ascii=False))

    if os.environ.get("OSW_UPDATE_SNAPSHOT"):
        SNAPSHOT.write_text(
            json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    assert actual == expected
