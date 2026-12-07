"""Disk helpers shared by the CLI file commands and the files_dir tools.

This module registers no operation and exposes no path parameter to any
adapter. Callers decide which path is allowed: the CLI passes a path the user
typed, the MCP ``files_dir`` operations pass a path inside the
operator-configured directory (see :mod:`osw.service.ops.files_dir`).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional

from osw.controller.file.wiki import WikiFileController
from osw.core import OverwriteOptions
from osw.wtsite import WtSite


class _RenamedFile:
    """Proxy over a file object that allows overriding its ``.name``.

    ``WikiFileController.put()`` derives the upload's suffix/label from
    ``file.name``, but a real ``open()``-returned file object's ``.name`` (its
    open-time path) is not a writable attribute. This proxy delegates
    everything else to the wrapped file object.
    """

    def __init__(self, fh, name: str) -> None:
        self._fh = fh
        self.name = name

    def __getattr__(self, item):
        return getattr(self._fh, item)


def page_exists(osw, full_title: str) -> bool:
    """Tell whether the wiki page ``full_title`` exists."""
    return osw.site.get_page(WtSite.GetPageParam(titles=[full_title])).pages[0].exists


def stored_name(osw, full_title: str) -> Optional[str]:
    """The name stored in the JSON data of a file page, None if there is none."""
    name = getattr(osw.load_entity(full_title), "name", None)
    return name if isinstance(name, str) and name else None


def download_to_file(wf: WikiFileController, dest_path: Path) -> None:
    """Stream the wiki file behind ``wf`` into ``dest_path`` in chunks.

    A large file never lands in memory at once. The caller has already
    checked that the page exists and that ``dest_path`` may be written.
    """
    stream = wf.get()
    try:
        with open(dest_path, "wb") as fh:
            shutil.copyfileobj(stream, fh)
    finally:
        stream.close()


def upload_from_file(
    wf: WikiFileController, src: Path, name: Optional[str], overwrite: bool
) -> None:
    """Upload the local file ``src`` through ``wf``.

    ``name`` sets the uploaded file's base name (default: ``src.name``).
    """
    overwrite_opt = OverwriteOptions.true if overwrite else OverwriteOptions.false
    with open(src, "rb") as fh:
        stream = _RenamedFile(fh, name or src.name)
        wf.put(stream, overwrite=overwrite_opt)
