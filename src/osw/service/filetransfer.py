"""Disk helpers shared by the CLI file commands and the files_dir tools.

This module registers no operation and exposes no path parameter to any
adapter. Callers decide which path is allowed: the CLI passes a path the user
typed, the MCP ``files_dir`` operations pass a path inside the
operator-configured directory (see :mod:`osw.service.ops.files_dir`).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import List, Optional

from osw.controller.file.wiki import WikiFileController
from osw.core import OverwriteOptions, model
from osw.wtsite import WtSite


class _RenamedFile:
    """Proxy over a file object that allows overriding its ``.name``.

    ``WikiFileController.put()`` derives the upload's suffix and default label
    from ``file.name``, but a real ``open()``-returned file object's ``.name``
    (its open-time path) is not a writable attribute. This proxy gives it the
    bare local file name and delegates everything else to the wrapped file
    object.
    """

    def __init__(self, fh, name: str) -> None:
        self._fh = fh
        self.name = name

    def read(self, *args):
        # Defined here, not only through __getattr__: requests checks
        #  isinstance(file, SupportsRead), a runtime protocol that ignores
        #  attributes provided by __getattr__.
        return self._fh.read(*args)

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
    wf: WikiFileController,
    src: Path,
    name: Optional[str],
    overwrite: bool = False,
    overwrite_meta: Optional[bool] = None,
    labels: Optional[List[model.Label]] = None,
) -> None:
    """Upload the local file ``src`` through ``wf``.

    ``name`` is the machine-readable name stored on the page, exactly as given.
    It never sets the suffix, which comes from ``src.name`` for a new page and
    from the page title for an existing one. Without it a new page gets the
    PascalCase local file name with its suffix.
    ``overwrite`` and ``overwrite_meta`` default to false. ``overwrite_meta`` is
    passed on to ``WikiFileController.put()`` and left out when unset.
    ``labels`` are validated label models (see :func:`osw.service.labels.build_labels`).
    """
    overwrite_opt = OverwriteOptions.true if overwrite else OverwriteOptions.false
    with open(src, "rb") as fh:
        if name is not None:
            wf.name = name
        stream = _RenamedFile(fh, src.name)
        kwargs = {} if overwrite_meta is None else {"overwrite_meta": overwrite_meta}
        if labels:
            kwargs["label"] = labels
        wf.put(stream, overwrite=overwrite_opt, **kwargs)
