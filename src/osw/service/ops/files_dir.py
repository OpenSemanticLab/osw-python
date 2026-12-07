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
from typing import Optional

from osw.controller.file.wiki import WikiFileController
from osw.service import errors
from osw.service.config import Settings
from osw.service.context import Context
from osw.service.filetransfer import download_to_file, upload_from_file
from osw.service.ledger import LedgerRecord
from osw.service.registry import operation
from osw.utils.wiki import title_from_full_title
from osw.wtsite import WtSite


def _umask() -> int:
    """Return the process umask. os.umask can only be read by setting it."""
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


_FORBIDDEN_CHARS = frozenset('/\\:*?"<>|')
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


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

    The same checks run on every platform, so a name that is unsafe on
    Windows is refused on Linux too. Raises :class:`errors.InvalidInput` for a
    name that is not a plain file name, and :class:`errors.NotConfigured`
    when no usable directory is configured.
    """
    root = _files_root(settings)
    shown = repr(file_name)
    if not file_name or file_name in (".", ".."):
        raise errors.InvalidInput(f"{shown} is not a valid file name.")
    bad = sorted({c for c in file_name if c in _FORBIDDEN_CHARS or ord(c) < 32})
    if bad:
        raise errors.InvalidInput(
            f"{shown} is not a bare file name: it must not contain path "
            "separators, ':', '*', '?', quotes, '<', '>', '|' or control "
            "characters."
        )
    if file_name.endswith((".", " ")):
        raise errors.InvalidInput(f"{shown} must not end with a dot or a space.")
    if file_name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED_NAMES:
        raise errors.InvalidInput(f"{shown} is a reserved device name.")
    try:
        root_resolved = root.resolve()
        candidate = root_resolved / file_name
        candidate_parent = candidate.resolve().parent
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, OSError):
            raise _access_error("resolve", file_name, exc) from None
        raise errors.InvalidInput(f"{shown} cannot be resolved.") from None
    if candidate_parent != root_resolved:
        raise errors.InvalidInput(
            f"{shown} does not resolve to a file directly inside the files directory."
        )
    return candidate


def _default_name(settings: Settings, title: str) -> Path:
    """Resolve the bare file name derived from ``title``."""
    bare = title_from_full_title(title)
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
) -> dict:
    """Download a wiki file into the operator-configured files directory.

    ``title`` is a full ``File:`` page title. The file is written as
    ``file_name`` (a bare name, no path), or under the file's own name when
    ``file_name`` is omitted. An existing file is only replaced when
    ``overwrite`` is true. Streams the file in chunks. Returns the title, the
    file name and the size in bytes, never a path. Writes nothing to the wiki,
    so it stays available in read-only mode.
    """
    if file_name is not None:
        dest = _resolve_name(ctx.settings, file_name)
    else:
        dest = _default_name(ctx.settings, title)
    page = ctx.osw.site.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
    if not page.exists:
        raise errors.NotFound(f"File '{title}' does not exist.")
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
    wf = WikiFileController(
        osw=ctx.osw, title=title_from_full_title(title), namespace="File"
    )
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
    overwrite: bool = True,
) -> dict:
    """Upload a file from the operator-configured files directory to the wiki.

    ``file_name`` is a bare file name (no path) inside that directory.
    ``title`` is an optional full ``File:`` page title (otherwise
    auto-generated). ``name`` sets the uploaded file's base name (defaults to
    ``file_name``). Use this for large files; for small binary content a
    client already holds, upload_file_content is simpler. Records the page in
    the provenance ledger. Returns the title, the file name, the size in
    bytes and the url, never a path.
    """
    src = _resolve_name(ctx.settings, file_name)
    try:
        src_is_file = src.is_file()
    except OSError as exc:
        raise _access_error("read", src.name, exc) from None
    if not src_is_file:
        raise errors.NotFound(
            f"File '{file_name}' does not exist in the files directory."
        )
    if title:
        wf = WikiFileController(
            osw=ctx.osw, title=title_from_full_title(title), namespace="File"
        )
    else:
        wf = WikiFileController(osw=ctx.osw)
    try:
        upload_from_file(wf, src, name, overwrite)
        size = src.stat().st_size
    except OSError as exc:
        raise _access_error("read", src.name, exc) from None
    return {
        "title": f"{wf.namespace}:{wf.title}",
        "file_name": src.name,
        "size": size,
        "url": wf.url,
    }
