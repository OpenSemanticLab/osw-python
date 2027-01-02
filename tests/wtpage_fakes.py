"""Offline stand-in for ``mwclient.Site`` under real ``WtSite`` / ``WtPage`` objects.

``FakeMwSite`` keeps pages in a dict and answers the API calls that
``WtPage.init``, ``WtPage.edit`` and ``WtPage.dump`` make. Every ``editslots``
call is recorded in ``calls``.
"""

import io
import json
import threading
import urllib.parse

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


LOGIN_PAGE = b"<!DOCTYPE html><html><body>Login required</body></html>"


class _FakeRaw(io.BytesIO):
    """``response.raw``: ``WikiFileController.get`` reads it with ``decode_content``."""

    def read(self, size=-1, decode_content=False):
        return super().read(size)


class _FakeResponse:
    def __init__(self, data, headers=None):
        self.status_code = 200
        self.headers = headers or {}
        self.raw = _FakeRaw(data)
        self.text = data.decode("utf-8", "replace")

    def close(self):
        pass

    def iter_content(self, chunk_size):
        return iter([self.raw.getvalue()])

    @property
    def content(self):
        return self.raw.getvalue()


class _FakeConnection:
    """The session of ``mw_site``.

    ``api.php?action=download`` serves the binary from ``site.files``. The
    direct file URL serves it as well, unless ``site.direct_download_html`` is
    set: then it answers with a login page, as a wiki does for a session that
    is valid for ``api.php`` only. The next ``site.denied_downloads`` calls of
    ``api.php?action=download`` answer ``readapidenied``, as a wiki does for an
    expired token or session.
    """

    def __init__(self, site):
        self._site = site
        self.cookies = []
        self.urls = []

    def get(self, url, stream=False):
        self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("api.php") and query.get("action") == ["download"]:
            if self._site.denied_downloads > 0:
                self._site.denied_downloads -= 1
                return _FakeResponse(b"{}", {"Mediawiki-Api-Error": "readapidenied"})
            name = query["title"][0].split(":", 1)[-1]
            if name not in self._site.files:
                return _FakeResponse(
                    b"{}", {"Mediawiki-Api-Error": "download-notfound"}
                )
            return _FakeResponse(self._site.files[name])
        if self._site.direct_download_html:
            return _FakeResponse(LOGIN_PAGE, {"Content-Type": "text/html"})
        name = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
        return _FakeResponse(self._site.files[name])


class _FakeImage:
    """``mwclient.image.Image``: ``download`` fetches ``imageinfo["url"]``."""

    def __init__(self, site, name):
        self.site = site
        self.imageinfo = {}
        if name in site.files:
            self.imageinfo["url"] = (
                f"{site.scheme}://{site.host}{site.path}images/"
                + urllib.parse.quote(name)
            )

    def download(self, destination):
        res = self.site.connection.get(self.imageinfo["url"], stream=True)
        for chunk in res.iter_content(1024):
            destination.write(chunk)


class _Images:
    def __init__(self, site):
        self._site = site

    def __getitem__(self, name):
        return _FakeImage(self._site, name)


class FakeMwSite:
    def __init__(self, host):
        self.host = host
        self.scheme = "https"
        self.path = "/w/"
        self.direct_download_html = False
        self.denied_downloads = 0  # API download calls that answer readapidenied
        self.store = {}  # title -> {slot: (content model, content)}
        self.files = {}  # file name -> bytes
        self.calls = []  # (action, kwargs) of every editslots call
        self.pages = _Pages(self)
        self.images = _Images(self)
        self.connection = _FakeConnection(self)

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
