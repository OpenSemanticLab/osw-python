"""Offline fakes shared by the page transfer tests.

``FakeSite`` stands in for a ``WtSite`` and keeps pages in a dict. Every write
(upload, edit, ledger record) goes into its ``log``.
"""

import copy
import re
import threading
from unittest.mock import MagicMock

from osw.service import errors
from osw.service.config import Settings
from osw.service.context import Context, Policy
from osw.wtsite import SLOTS, WtPage, WtSite

SRC = "a.example.invalid"
DST = "b.example.invalid"
ITEM = "Item:OSW" + "a" * 32
FILE = "File:OSW" + "b" * 32 + ".png"
CAT1 = "Category:OSW" + "1" * 32
CAT2 = "Category:OSW" + "2" * 32
CAT3 = "Category:OSW" + "3" * 32
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


class FakePage:
    """The part of ``WtPage`` that the ops use, backed by ``FakeSite.store``."""

    def __init__(self, site, title):
        self.site = site
        self.title = title
        stored = site.store.get(title)
        self.exists = stored is not None
        self._slots = copy.deepcopy(stored) if stored is not None else {"main": ""}
        self._content_model = {k: SLOTS[k]["content_model"] for k in self._slots}
        self._slots_changed = dict.fromkeys(self._slots, False)
        self._current_revision = {"revid": site.revids.get(title, 0)}

    def get_slot_content(self, key, clone=True):
        if key not in self._slots:
            return None
        return copy.deepcopy(self._slots[key]) if clone else self._slots[key]

    def get_slot_content_model(self, key):
        return self._content_model.get(key)

    def create_slot(self, key, content_model):
        self._slots[key] = {}
        self._slots_changed[key] = False
        self._content_model[key] = content_model

    def set_slot_content(self, key, content):
        if key not in self._slots:
            self.create_slot(key, SLOTS[key]["content_model"])
        if content != self._slots[key]:
            self._slots_changed[key] = True
        self._slots[key] = content

    def edit(self, comment=None, mode="action-multislot", bot_edit=True):
        changed = sorted(k for k, v in self._slots_changed.items() if v)
        self.site.log.append(("edit", self.title, comment, changed))
        if self.title in self.site.fail_edit:
            raise RuntimeError(f"edit of {self.title} failed")
        stored = self.site.store.setdefault(self.title, {"main": ""})
        for key in changed:
            stored[key] = copy.deepcopy(self._slots[key])
        self.site.revids.setdefault(self.title, 1)

    # the shared slot code of WtPage, which only needs the members above
    diff_slots = WtPage.diff_slots
    write_slots = WtPage.write_slots
    to_package_page = WtPage.to_package_page

    def find_file_page_refs_in_slots(self, slots=None):
        text = " ".join(str(v) for v in self._slots.values())
        return list(set(re.findall(r"File:OSW[0-9a-f]{32}\.[A-Za-z0-9]+", text)))


class FakeSite:
    def __init__(self, host):
        self.store = {}  # title -> {slot: content}
        self.revids = {}
        self.files = {}  # title -> bytes
        self.log = []
        self.fail_edit = set()
        self.mw_site = MagicMock()
        self.mw_site.host = host
        self.mw_site.upload.side_effect = self._upload

    def _upload(self, file, filename, comment=None, ignore=False):
        data = file.read()
        self.log.append(("upload", filename, comment, data))
        title = "File:" + filename
        self.files[title] = data
        self.store.setdefault(title, {"main": ""})
        return {"result": "Success"}

    def add(self, title, revid=1, **slots):
        self.store[title] = {"main": "", **slots}
        self.revids[title] = revid
        return self

    def get_page(self, param):
        result = MagicMock()
        result.pages = [FakePage(self, t) for t in param.titles]
        return result

    def read_page_package(self, param):
        """The real offline reader, as this fake has no connection to a wiki."""
        reader = WtSite.__new__(WtSite)
        reader._session_lock = threading.RLock()
        reader._site = self.mw_site
        return reader.read_page_package(param)


def make_ctx(site, **settings):
    osw = MagicMock()
    osw.site = site
    ledger = MagicMock()
    ledger.record.side_effect = lambda title, **kw: site.log.append(("ledger", title))
    return Context(
        Settings(domain=site.mw_site.host, username="u", password="p", **settings),
        Policy(),
        osw=osw,
        ledger=ledger,
    )


def fake_read_file_bytes(ctx, title, max_bytes=None, *, unlimited=False):
    """Stands in for ``read_file_bytes``: serves ``site.files``, honoring the limit."""
    limit = ctx.settings.max_file_bytes if max_bytes is None else max_bytes
    if unlimited:
        limit = float("inf")
    data = ctx.osw.site.files.get(title)
    if data is None:
        raise errors.NotFound(f"File '{title}' does not exist.")
    if len(data) > limit:
        raise errors.TooLarge(f"File '{title}' is larger than {limit} bytes.")
    return data, "image/png"


def make_source(with_file=True):
    site = FakeSite(SRC)
    site.add(
        ITEM,
        revid=77,
        main="== Item ==",
        jsondata={"uuid": "a" * 32, "image": FILE, "n": None, "empty": []},
        jsonschema={"title": "t"},
    )
    if with_file:
        site.add(FILE, revid=5, main="file text", jsondata={"name": "b.png"})
        site.files[FILE] = PNG
    return site
