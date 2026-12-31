"""read_page_package reads the main slot next to other slots, see #263."""

import json
import threading

from osw.wtsite import WtSite


class _FakeSite:
    host = "example.org"


def _read(tmp_path, selected_slots=None):
    pages = [
        {
            "name": "OSW1",
            "namespace": "NS_ITEM",
            "urlPath": "OSW1.slot_main.wikitext",
            "slots": {"jsondata": {"urlPath": "OSW1.slot_jsondata.json"}},
        }
    ]
    bundle = {
        "packages": {
            "P": {
                "globalID": "P",
                "description": "",
                "version": "0",
                "baseURL": "",
                "pages": pages,
            }
        }
    }
    (tmp_path / "packages.json").write_text(json.dumps(bundle), encoding="utf-8")
    (tmp_path / "OSW1.slot_main.wikitext").write_text("main text", encoding="utf-8")
    (tmp_path / "OSW1.slot_jsondata.json").write_text('{"name": "x"}', encoding="utf-8")
    site = WtSite.__new__(WtSite)
    site._session_lock = threading.RLock()
    site._site = _FakeSite()
    param = WtSite.ReadPagePackageParam(
        storage_path=tmp_path, selected_slots=selected_slots
    )
    (page,) = site.read_page_package(param).pages
    return page


def test_main_is_read_when_the_page_has_other_slots(tmp_path):
    page = _read(tmp_path)

    assert page.get_slot_content("main") == "main text"
    assert page.get_slot_content("jsondata") == {"name": "x"}


def test_main_is_read_when_selected(tmp_path):
    page = _read(tmp_path, selected_slots=["main"])

    assert page.get_slot_content("main") == "main text"
    assert page.get_slot_content("jsondata") is None


def test_main_is_not_read_when_not_selected(tmp_path):
    page = _read(tmp_path, selected_slots=["jsondata"])

    assert page.get_slot_content("main") != "main text"
    assert page.get_slot_content("jsondata") == {"name": "x"}
