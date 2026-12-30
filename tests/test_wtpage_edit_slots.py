"""Unit tests for WtPage.edit() and the editslots response, without a wiki."""

import threading

import mwclient.errors

import osw.wtsite as wtsite_module
from osw.wtsite import WtPage, WtSite


class _FakeMwSite:
    """Stands in for mwclient.Site and answers editslots from a list."""

    host = "example.org"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get_token(self, *args, **kwargs):
        return "token"

    def api(self, action, **params):
        self.calls.append((action, sorted(k for k in params if k.startswith("slot_"))))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _make_page(responses, monkeypatch):
    monkeypatch.setattr(wtsite_module, "sleep", lambda seconds: None)
    site = WtSite.__new__(WtSite)
    site._session_lock = threading.RLock()
    site._site = _FakeMwSite(responses)
    site._clear_cookies = lambda: None
    site._relogin = lambda: None
    page = WtPage(wtSite=site, title="Item:OSW1", do_init=False)
    page.set_slot_content("main", "text")
    page.set_slot_content("footer", "footer text")
    return site._site, page


SUCCESS = {"editslots": {"result": "success"}}


def test_edit_retry_sends_the_slots_again_after_a_failed_call(monkeypatch):
    error = mwclient.errors.APIError("internal_api_error", "failed", "")
    mw, page = _make_page([error, SUCCESS], monkeypatch)

    page.edit()

    assert mw.calls == [
        ("editslots", ["slot_footer", "slot_main"]),
        ("editslots", ["slot_footer", "slot_main"]),
    ]


def test_edit_marks_slots_unchanged_after_success(monkeypatch):
    mw, page = _make_page([SUCCESS], monkeypatch)

    page.edit()
    page.edit()  # nothing changed since: no second call

    assert mw.calls == [("editslots", ["slot_footer", "slot_main"])]

