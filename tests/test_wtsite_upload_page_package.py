"""Unit tests for WtSite.upload_page_package() without a wiki.

#258: a storage_path without pages raised ValueError.
#259: the binaries of File pages were not uploaded.
"""

import json
import threading

import pytest

from osw.wtsite import WtPage, WtSite


class _FakeMwSite:
    """Stands in for mwclient.Site, records uploads."""

    host = "example.org"

    def __init__(self, log, result="Success"):
        self.log = log
        self.result = result

    def upload(self, file, filename, ignore=False, **kwargs):
        self.log.append(("upload", filename, file.read()))
        return {"result": self.result}


def _make_fake_wtsite(log=None, result="Success"):
    """A WtSite that performs no network calls."""
    ws = WtSite.__new__(WtSite)
    ws._session_lock = threading.RLock()
    ws._site = _FakeMwSite([] if log is None else log, result)
    return ws


def _write_package(tmp_path, pages):
    bundle = {
        "packages": {
            "TestPkg": {
                "globalID": "org.test.TestPkg",
                "description": "test package",
                "version": "0.0.1",
                "baseURL": "",
                "pages": pages,
            }
        }
    }
    (tmp_path / "packages.json").write_text(json.dumps(bundle), encoding="utf-8")


@pytest.fixture
def edited(monkeypatch):
    """Records the titles WtPage.edit is called for, in order."""
    calls = []
    monkeypatch.setattr(
        WtPage, "edit", lambda self, *a, **k: calls.append(("edit", self.title))
    )
    return calls


def test_upload_page_package_accepts_storage_path_alone(tmp_path, edited):
    _write_package(
        tmp_path,
        [
            {
                "name": "OSW1",
                "namespace": "NS_ITEM",
                "urlPath": "OSW1.wikitext",
                "slots": {},
            }
        ],
    )
    (tmp_path / "OSW1.wikitext").write_text("text", encoding="utf-8")

    ws = _make_fake_wtsite()
    ws.upload_page_package(WtSite.UploadPagePackageParam(storage_path=tmp_path))

    assert edited == [("edit", "Item:OSW1")]


def test_upload_page_package_requires_storage_path_or_pages():
    ws = _make_fake_wtsite()
    with pytest.raises(ValueError):
        ws.upload_page_package(WtSite.UploadPagePackageParam())


def _write_file_page_package(tmp_path, with_binary=True):
    _write_package(
        tmp_path,
        [
            {
                "name": "OSW2.png",
                "namespace": "NS_FILE",
                "urlPath": "File/OSW2.png.slot_main.wikitext",
                "fileURLPath": "File/OSW2.png",
                "slots": {},
            }
        ],
    )
    (tmp_path / "File").mkdir()
    (tmp_path / "File" / "OSW2.png.slot_main.wikitext").write_text(
        "description", encoding="utf-8"
    )
    if with_binary:
        (tmp_path / "File" / "OSW2.png").write_bytes(b"\x89PNG binary")


def test_read_page_package_returns_file_binary_path(tmp_path):
    _write_file_page_package(tmp_path)

    result = _make_fake_wtsite().read_page_package(
        WtSite.ReadPagePackageParam(storage_path=tmp_path)
    )

    assert result.file_paths == {"File:OSW2.png": tmp_path / "File" / "OSW2.png"}


def test_upload_page_package_uploads_binary_before_slots(tmp_path, edited):
    _write_file_page_package(tmp_path)

    ws = _make_fake_wtsite(log=edited)
    ws.upload_page_package(WtSite.UploadPagePackageParam(storage_path=tmp_path))

    assert edited == [
        ("upload", "OSW2.png", b"\x89PNG binary"),
        ("edit", "File:OSW2.png"),
    ]


def test_upload_page_package_warns_about_missing_binary(tmp_path, edited, caplog):
    _write_file_page_package(tmp_path, with_binary=False)

    ws = _make_fake_wtsite(log=edited)
    ws.upload_page_package(WtSite.UploadPagePackageParam(storage_path=tmp_path))

    assert edited == [("edit", "File:OSW2.png")]
    assert "File/OSW2.png" in caplog.text


def test_upload_page_package_raises_when_upload_is_declined(tmp_path, edited):
    _write_file_page_package(tmp_path)

    ws = _make_fake_wtsite(log=edited, result="Warning")
    with pytest.raises(ValueError, match=r"File:OSW2\.png"):
        ws.upload_page_package(WtSite.UploadPagePackageParam(storage_path=tmp_path))

    assert ("edit", "File:OSW2.png") not in edited
