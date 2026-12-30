"""Offline stand-in for ``mwclient.Site`` under real ``WtSite`` / ``WtPage`` objects.

``FakeMwSite`` keeps pages in a dict and answers the API calls that
``WtPage.init``, ``WtPage.edit`` and ``WtPage.dump`` make. Every ``editslots``
call is recorded in ``calls``.
"""

import json
import threading
from types import SimpleNamespace

from osw.wtsite import SLOTS, WtSite


class _FakeMwPage:
    def __init__(self, site, title):
        self._site = site
        self.exists = title in site.store
        self._title = title

    def text(self):
        stored = self._site.store.get(self._title, {})
        value = stored.get("main", ("wikitext", ""))[1]
        return value if isinstance(value, str) else json.dumps(value)


class _Pages:
    def __init__(self, site):
        self._site = site

    def __getitem__(self, title):
        return _FakeMwPage(self._site, title)


class _FakeImage:
    def __init__(self, data):
        self._data = data

    def download(self, fd):
        fd.write(self._data)


class _Images:
    def __init__(self, site):
        self._site = site

    def __getitem__(self, name):
        return _FakeImage(self._site.files[name])


class FakeMwSite:
    def __init__(self, host):
        self.host = host
        self.store = {}  # title -> {slot: (content model, content)}
        self.files = {}  # file name -> bytes
        self.calls = []  # (action, kwargs) of every editslots call
        self.pages = _Pages(self)
        self.images = _Images(self)
        self.connection = SimpleNamespace(cookies=[])

    def add(self, title, revid=1, models=None, **slots):
        """Add a page. A dict or list is a json slot unless ``models`` says otherwise."""
        models = models or {}
        stored = {}
        for key, content in slots.items():
            model = models.get(key, SLOTS[key]["content_model"])
            stored[key] = (model, content)
        stored.setdefault("main", ("wikitext", ""))
        self.store[title] = stored
        self.revids = getattr(self, "revids", {})
        self.revids[title] = revid
        return self

    def get_token(self, kind, force=False):
        return "token"

    def api(self, action, **kwargs):
        if action == "query":
            title = kwargs["titles"]
            slots = {}
            for key, (model, content) in self.store[title].items():
                text = content if isinstance(content, str) else json.dumps(content)
                slots[key] = {"*": text, "contentmodel": model}
            revid = getattr(self, "revids", {}).get(title, 1)
            return {
                "query": {
                    "pages": {
                        "1": {
                            "title": title,
                            "revisions": [{"revid": revid, "slots": slots}],
                        }
                    }
                }
            }
        if action == "editslots":
            self.calls.append((action, kwargs))
            return {}
        raise AssertionError(f"unexpected API call {action}")


def make_wtsite(mw_site):
    """A real ``WtSite`` over ``mw_site`` that makes no network call."""
    ws = WtSite.__new__(WtSite)
    ws._session_lock = threading.RLock()
    ws._site = mw_site
    ws._cache_enabled = False
    ws._page_cache = {}
    return ws
