"""File transfer between the wiki and the operator-configured ``files_dir``.

The two operations here are the only disk access on the mcp surface. They
never accept a path: the caller names a bare file name and the operation
resolves it inside ``Settings.files_dir``, which only the operator sets. They
are registered only when ``files_dir`` is configured (see ``available``).

Results never contain an absolute path or the ``files_dir`` value.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import Optional, Union

from osw.controller.file.wiki import WikiFileController
from osw.service import errors
from osw.service.config import Settings
from osw.service.context import Context
from osw.service.filenames import (
    FilenameMode,
    build_target_fn,
    coerce_filename_mode,
    plan_upload,
)
from osw.service.filetransfer import (
    download_to_file,
    page_exists,
    stored_name,
    upload_from_file,
)
from osw.service.labels import LabelsParam, build_labels
from osw.service.ledger import LedgerRecord
from osw.service.names import resolve_bare_name
from osw.service.ops.files import _file_controller
from osw.service.registry import operation
from osw.utils.wiki import title_from_full_title
from osw.wtsite import WtSite


def _umask() -> int:
    """Return the process umask. os.umask can only be read by setting it."""
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def _files_root(settings: Settings) -> Path:
    """Return the configured files directory, or raise a clear error."""
    if settings.files_dir is None:
        raise errors.NotConfigured(
            "No files directory is configured. The operator must set "
            "OSW_FILES_DIR to enable file transfer by file name."
        )
    root = Path(settings.files_dir)
    try:
        is_dir = root.is_dir()
    except OSError as exc:
        raise _access_error("use", "the files directory", exc) from None
    if not is_dir:
        raise errors.NotConfigured(
            "The configured files directory (OSW_FILES_DIR) is not an existing "
            "directory."
        )
    return root


def _resolve_name(settings: Settings, file_name: str) -> Path:
    """Resolve a bare ``file_name`` to a path inside ``settings.files_dir``.

    Raises :class:`errors.InvalidInput` for a name that is not a plain file
    name, and :class:`errors.NotConfigured` when no usable directory is
    configured. See :func:`osw.service.names.resolve_bare_name`.
    """
    return resolve_bare_name(_files_root(settings), file_name)


def _default_name(
    ctx: Context, title: str, filename_mode: Union[FilenameMode, str]
) -> Path:
    """Resolve the bare file name derived from ``title`` and ``filename_mode``."""
    settings = ctx.settings
    bare = title_from_full_title(title)
    mode = coerce_filename_mode(filename_mode)
    if mode != FilenameMode.osw_id:
        bare = build_target_fn(mode, bare, stored_name(ctx.osw, title))
    try:
        return _resolve_name(settings, bare)
    except errors.InvalidInput as exc:
        raise errors.InvalidInput(
            f"The file name derived from the title is not usable ({exc}). "
            "Pass file_name explicitly."
        ) from exc


def _access_error(action: str, file_name: str, exc: OSError) -> errors.OpError:
    """An error naming only the file name and the error kind, never a path.

    ``str(OSError)`` embeds the absolute path, so it must not reach a result.
    """
    kind = exc.strerror or type(exc).__name__
    return errors.FileAccessError(f"Could not {action} '{file_name}': {kind}.")


@operation(
    group="file",
    surfaces=frozenset({"mcp"}),
    available=lambda s: s.files_dir is not None,
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
)
def download_file_to_dir(
    ctx: Context,
    title: str,
    file_name: Optional[str] = None,
    overwrite: bool = False,
    filename_mode: str = FilenameMode.name_and_osw_id.value,
) -> dict:
    """Download a wiki file into the operator-configured files directory.

    ``title`` is a full ``File:`` page title. The file is written as
    ``file_name`` (a bare name, no path). When ``file_name`` is omitted,
    ``filename_mode`` decides the name: ``name_and_osw_id`` (the default,
    e.g. ``My_textfile_OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt``), ``name``
    (``My_textfile.txt``) or ``osw_id``
    (``OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt``). The name is the one
    stored on the file page; without one the OSW-ID form is used. An existing file is only replaced when
    ``overwrite`` is true. Streams the file in chunks. Returns the title, the
    file name and the size in bytes, never a path. Writes nothing to the wiki,
    so it stays available in read-only mode.
    """
    coerce_filename_mode(filename_mode)
    page = ctx.osw.site.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
    if not page.exists:
        raise errors.NotFound(f"File '{title}' does not exist.")
    if file_name is not None:
        dest = _resolve_name(ctx.settings, file_name)
    else:
        dest = _default_name(ctx, title, filename_mode)
    try:
        dest_is_dir = dest.is_dir()
        dest_exists = dest.exists()
    except OSError as exc:
        raise _access_error("check", dest.name, exc) from None
    if dest_is_dir:
        raise errors.InvalidInput(f"'{dest.name}' is a directory, not a file.")
    if dest_exists and not overwrite:
        raise errors.InvalidInput(
            f"'{dest.name}' already exists in the files directory. Pass "
            "overwrite=true to replace it."
        )
    # Built from the page jsondata, as the other download and read paths do.
    wf = _file_controller(ctx, title, page)
    # Written to a temporary file first, so a failed transfer never truncates
    # an existing file that overwrite=true was meant to replace.
    # mkstemp gives every call its own file, so concurrent downloads of the
    # same name in one process cannot share a temporary file.
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=dest.parent, prefix=f".{dest.name}.", suffix=".part"
        )
        os.close(fd)
        temp = Path(temp_name)
        try:
            download_to_file(wf, temp)
            # mkstemp creates the file with mode 0600. Give it the mode a
            # plain open() would give, so a host user can read a file that
            # a server in a container downloaded.
            os.chmod(temp, 0o666 & ~_umask())
            os.replace(temp, dest)
        finally:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)
        size = dest.stat().st_size
    except OSError as exc:
        raise _access_error("write", dest.name, exc) from None
    return {"title": title, "file_name": dest.name, "size": size}


@operation(
    group="file",
    surfaces=frozenset({"mcp"}),
    available=lambda s: s.files_dir is not None,
    writes=True,
    destructive_hint=False,
    idempotent_hint=True,
    records=lambda r: [LedgerRecord(title=r["title"], op="create", slots=["jsondata"])],
)
def upload_file_from_dir(
    ctx: Context,
    file_name: str,
    title: Optional[str] = None,
    name: Optional[str] = None,
    overwrite: bool = False,
    overwrite_meta: Optional[bool] = None,
    labels: LabelsParam = None,
) -> dict:
    """Upload a file from the operator-configured files directory to the wiki.

    ``file_name`` is a bare file name (no path) inside that directory.
    ``title`` is an optional full ``File:`` page title. Without it the file
    name decides the page: ``<name>_<OSW-ID><suffixes>`` goes to the page of
    that OSW-ID and uses ``<name><suffixes>`` for the default name and label;
    ``<OSW-ID><suffixes>`` goes to the page
    of that OSW-ID (created when it does not exist, named after ``file_name``;
    an existing page keeps its stored name);
    any other name creates a page with a new OSW-ID. ``name`` is the
    machine-readable name, stored exactly as given. It never sets the suffix,
    which comes from the file name for a new page and from the page title for
    an existing one. Without it a new page gets the PascalCase file name with
    its suffix, for example ``ReUse Mainpage.png`` is stored as
    ``ReuseMainpagePng``, and an existing page keeps its name, except that ``overwrite_meta`` with a
    real file name (not an OSW-ID alone) and no name replaces it by the
    PascalCase file name. A file with
    another suffix than the page of its OSW-ID is refused. Use this for large files; for small binary content a
    client already holds, upload_file_content is simpler. Records the page in
    the provenance ledger. Returns the title, the file name, the size in
    bytes and the url, never a path. On an existing page the upload
    is refused unless overwrite=true (default false). overwrite_meta is false
    by default: with overwrite=true the stored name and label are kept and the
    upload is refused when the name would change or a given label differs;
    overwrite_meta=true replaces them. labels is a list
    of objects with text and lang (default en); it replaces the default label
    (the file name with its suffix). A label has a suffix only if its last dot segment has 1 to 10 letters or digits and at least one letter; it must then match the suffix of the file.
    """
    label_models = build_labels(labels)
    src = _resolve_name(ctx.settings, file_name)
    try:
        src_is_file = src.is_file()
    except OSError as exc:
        raise _access_error("read", src.name, exc) from None
    if not src_is_file:
        raise errors.NotFound(
            f"File '{file_name}' does not exist in the files directory."
        )
    plan = plan_upload(
        src.name,
        title,
        name,
        lambda full: page_exists(ctx.osw, full),
        lambda full: stored_name(ctx.osw, full),
    )
    wf = WikiFileController(osw=ctx.osw, **plan.controller_kwargs)
    try:
        upload_from_file(
            wf, src, plan.upload_name, overwrite, overwrite_meta, label_models
        )
        size = src.stat().st_size
    except OSError as exc:
        raise _access_error("read", src.name, exc) from None
    return {
        "title": f"{wf.namespace}:{wf.title}",
        "file_name": src.name,
        "size": size,
        "url": wf.url,
    }
