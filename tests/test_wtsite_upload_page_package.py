"""Unit tests for WtSite.upload_page_package() without a wiki.

#258: a storage_path without pages raised ValueError.
"""

import json
import threading

import pytest

from osw.wtsite import WtPage, WtSite


class _FakeMwSite:
    """Stands in for mwclient.Site."""

    host = "example.org"


def _make_fake_wtsite():
    """A WtSite that performs no network calls."""
    ws = WtSite.__new__(WtSite)
    ws._session_lock = threading.RLock()
    ws._site = _FakeMwSite()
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
    monkeypatch.setattr(WtPage, "edit", lambda self, *a, **k: calls.append(self.title))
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

    assert edited == ["Item:OSW1"]


def test_upload_page_package_requires_storage_path_or_pages():
    ws = _make_fake_wtsite()
    with pytest.raises(ValueError):
        ws.upload_page_package(WtSite.UploadPagePackageParam())
