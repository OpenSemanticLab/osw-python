"""Path-free wiki file content operations: info, read, write.

``WikiFileController.get()`` returns a live stream and ``.put()`` accepts one
(see ``osw.controller.file.wiki``), so these operations never touch the local
filesystem: content moves between the wiki and the caller entirely in
memory, in bounded chunks. No operation parameter on the mcp surface may name
a path. Disk access on that surface is limited to the operator-configured
``files_dir``, addressed by a bare file name (see ``files_dir.py``); the CLI
commands that take a path live in ``osw.cli.ops``.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import hashlib
from io import BytesIO
from typing import Optional

from osw.controller.file.wiki import WikiFileController
from osw.core import OverwriteOptions
from osw.service import errors
from osw.service.context import Context
from osw.service.labels import LabelsParam, build_labels
from osw.service.ledger import LedgerRecord
from osw.service.registry import operation
from osw.utils.wiki import title_from_full_title
from osw.wtsite import WtSite


def decode_base64_strict(value: str, name: str = "content_base64") -> bytes:
    """Decode base64 strictly (no line breaks or other stray characters).

    Raises ``InvalidInput`` naming ``name`` when ``value`` is not valid base64.
    """
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise errors.InvalidInput(f"{name} is not valid base64: {exc}") from exc


def read_file_bytes(
    ctx: Context,
    title: str,
    max_bytes: Optional[int] = None,
    *,
    unlimited: bool = False,
) -> tuple[bytes, Optional[str]]:
    """Read a wiki file's bytes and Content-Type, capped by ``max_file_bytes``.

    Not an operation: the MCP adapter serves it as the ``osw-file://{title}``
    resource. Reads at most ``max_file_bytes`` plus one, so an oversized file
    is never pulled fully into memory. ``max_bytes`` replaces the setting for
    callers with another limit. ``unlimited=True`` reads the whole file with
    no limit (CLI callers only).
    """
    page = ctx.osw.site.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
    if not page.exists:
        raise errors.NotFound(f"File '{title}' does not exist.")

    cap = ctx.settings.max_file_bytes if max_bytes is None else max_bytes
    wf = _file_controller(ctx, title, page)
    stream = wf.get()
    try:
        raw = stream.read() if unlimited else stream.read(cap + 1)
        content_type = stream.headers.get("Content-Type")
    finally:
        stream.close()
    if not unlimited and len(raw) > cap:
        raise errors.TooLarge(
            f"File '{title}' is larger than the limit of {cap} bytes "
            "(OSW_MAX_FILE_BYTES). Raise the limit, or use the "
            "download_file_to_dir tool (when OSW_FILES_DIR is configured) or "
            "`osw file download` to fetch it to disk."
        )
    return raw, content_type


def _file_controller(ctx: Context, title: str, page=None) -> WikiFileController:
    """Build a ``WikiFileController`` bound to ``title`` (a full ``File:`` title).

    ``page`` is the ``WtPage`` already read for ``title``. Its jsondata gives
    the controller the file's name and meta without another request. A page
    without jsondata, e.g. a file uploaded through MediaWiki itself, gives a
    controller with the title only.
    """
    jsondata = page.get_slot_content("jsondata") if page is not None else None
    if not isinstance(jsondata, dict):
        jsondata = {}
    return WikiFileController(
        osw=ctx.osw,
        **{**jsondata, "title": title_from_full_title(title), "namespace": "File"},
    )


@operation(
    group="file",
    cli_name="info",
    read_only_hint=True,
    idempotent_hint=True,
)
def get_file_info(ctx: Context, title: str) -> dict:
    """Return a wiki file's metadata: url, existence, size and media type.

    ``title`` is a full ``File:`` page title. Reads only the headers of the
    same download stream ``read_file_text`` uses; the file's content is
    never pulled into memory.
    """
    page = ctx.osw.site.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
    if not page.exists:
        return {
            "title": title,
            "exists": False,
            "url": None,
            "size": None,
            "media_type": None,
        }

    wf = _file_controller(ctx, title, page)
    stream = wf.get()
    try:
        size = stream.headers.get("Content-Length")
        media_type = stream.headers.get("Content-Type")
    finally:
        stream.close()
    return {
        "title": title,
        "exists": True,
        "url": wf.url,
        "size": int(size) if size is not None else None,
        "media_type": media_type,
    }


@operation(
    group="file",
    cli_name="cat",
    read_only_hint=True,
    idempotent_hint=True,
)
def read_file_text(
    ctx: Context, title: str, encoding: str = "utf-8", limit: Optional[int] = None
) -> dict:
    """Read a wiki file's content as text, returned inline in the result.

    Reads at most ``limit`` (or the server's configured max_chars) bytes plus
    one, so an oversized file is never pulled fully into memory; truncation
    is reported in the result rather than silently dropping content. If the
    bytes do not decode under ``encoding``, read the file as the binary MCP
    resource ``osw-file://<title>`` (percent-encoded) or fetch it to disk with
    ``osw file download``.
    """
    page = ctx.osw.site.get_page(WtSite.GetPageParam(titles=[title])).pages[0]
    if not page.exists:
        raise errors.NotFound(f"File '{title}' does not exist.")

    cap = limit if limit is not None else ctx.settings.max_chars
    wf = _file_controller(ctx, title, page)
    stream = wf.get()
    try:
        raw = stream.read(cap + 1)
    finally:
        stream.close()
    truncated = len(raw) > cap
    if truncated:
        raw = raw[:cap]
    try:
        # Decoded incrementally, with final=False when the read was capped:
        # `cap` counts bytes, so truncating can split a multi-byte character.
        # A plain bytes.decode() would raise on that trailing fragment and a
        # perfectly valid text file would be reported as binary. final=False
        # buffers the fragment (and so discards it) while still raising on
        # bytes that are genuinely undecodable.
        content = codecs.getincrementaldecoder(encoding)().decode(raw, not truncated)
    except UnicodeDecodeError as exc:
        raise errors.BinaryContent(
            f"File '{title}' is not valid {encoding} text. Read it as the "
            f"binary MCP resource osw-file://<title> (percent-encoded), or "
            "fetch it to disk with `osw file download`."
        ) from exc
    return {
        "title": title,
        "content": content,
        "encoding": encoding,
        "truncated": truncated,
    }


@operation(
    group="file",
    surfaces=frozenset({"mcp"}),
    read_only_hint=True,
    idempotent_hint=True,
)
def download_file_content(ctx: Context, title: str) -> dict:
    """Read a wiki file's binary content, returned as base64 in the result.

    ``title`` is a full ``File:`` page title. Returns the title, the base64
    content (no line breaks), the size in bytes, the sha256 hex digest and the
    media type. The size is limited by OSW_MAX_FILE_BYTES. For a larger file
    use download_file_to_dir (when OSW_FILES_DIR is configured) or
    `osw file download`.
    """
    raw, media_type = read_file_bytes(ctx, title)
    return {
        "title": title,
        "content_base64": base64.b64encode(raw).decode("ascii"),
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "media_type": media_type,
    }


@operation(
    group="file",
    cli_name="write",
    writes=True,
    destructive_hint=False,
    idempotent_hint=True,
    records=lambda r: [LedgerRecord(title=r["title"], op="create", slots=["jsondata"])],
)
def write_file_text(
    ctx: Context,
    title: str,
    content: str,
    name: Optional[str] = None,
    overwrite: bool = False,
    overwrite_meta: Optional[bool] = None,
    labels: LabelsParam = None,
) -> dict:
    """Write text content to a wiki file page, creating or overwriting it.

    ``title`` is a full ``File:`` page title. ``name`` is the
    machine-readable name stored on the page, exactly as given; it never sets
    the suffix, which comes from ``title``. Without it a new page gets the
    PascalCase file name of ``title`` with its suffix, and an existing page
    keeps its name, except that overwrite_meta=true with a file name that is
    not an OSW-ID alone replaces it by the PascalCase file name. A new title is refused while another page holds the same
    uuid.
    On an existing page the write is refused unless overwrite=true (default
    false). overwrite_meta is false by default: with overwrite=true the stored
    name and label are kept and the write is refused when the name would change
    or a given label differs; overwrite_meta=true replaces them. labels is a list of objects with text and lang
    (default en); it replaces the default label (the file name with its suffix; a label has a suffix only if its last dot segment has 1 to 10 letters or digits and a letter, and it must then match the file suffix). Records the
    page in the provenance ledger.
    """
    label_models = build_labels(labels)
    wf = _file_controller(ctx, title)
    stream = BytesIO(content.encode("utf-8"))
    stream.name = title_from_full_title(title)
    if name is not None:
        wf.name = name
    overwrite_opt = OverwriteOptions.true if overwrite else OverwriteOptions.false
    kwargs = {} if overwrite_meta is None else {"overwrite_meta": overwrite_meta}
    if label_models:
        kwargs["label"] = label_models
    wf.put(stream, overwrite=overwrite_opt, **kwargs)
    return {
        "title": f"{wf.namespace}:{wf.title}",
        "url": wf.url,
    }


@operation(
    group="file",
    surfaces=frozenset({"mcp"}),
    writes=True,
    destructive_hint=False,
    idempotent_hint=True,
    records=lambda r: [LedgerRecord(title=r["title"], op="create", slots=["jsondata"])],
)
def upload_file_content(
    ctx: Context,
    title: str,
    content_base64: str,
    name: Optional[str] = None,
    overwrite: bool = False,
    overwrite_meta: Optional[bool] = None,
    labels: LabelsParam = None,
) -> dict:
    """Upload binary content, given as base64, to a wiki file page.

    Use this for binary content an MCP client already holds in memory. For
    text, use write_file_text. For a large local file, use
    upload_file_from_dir (available when the operator configured
    OSW_FILES_DIR). ``title`` is a full ``File:`` page title. ``name`` is
    the machine-readable name stored on the page, exactly as given; it never
    sets the suffix, which comes from ``title``. Without it a new page gets the
    PascalCase file name of ``title`` with its suffix, and an existing page
    keeps its name, except that overwrite_meta=true with a file name that is
    not an OSW-ID alone replaces it by the PascalCase file name. A new title is refused while another page holds the same
    uuid. The base64 text must not contain line breaks. The decoded size is limited by OSW_MAX_FILE_BYTES. On an
    existing page the upload is refused unless overwrite=true (default false).
    overwrite_meta is false by default: with overwrite=true the stored name and
    label are kept and the upload is refused when the name would change or a
    given label differs; overwrite_meta=true replaces them. labels is a list of objects with text and lang (default en); it
    replaces the default label (the file name with its suffix; a label has a suffix only if its last dot segment has 1 to 10 letters or digits and a letter, and it must then match the file suffix). Records the page in the
    provenance ledger.
    """
    label_models = build_labels(labels)
    cap = ctx.settings.max_file_bytes
    if len(content_base64) * 3 // 4 > cap + 3:
        raise errors.TooLarge(
            f"content_base64 is {len(content_base64)} characters, which decodes "
            f"to more than the limit of {cap} bytes (OSW_MAX_FILE_BYTES). Raise "
            "the limit, or use upload_file_from_dir when OSW_FILES_DIR is "
            "configured."
        )
    data = decode_base64_strict(content_base64)
    if len(data) > cap:
        raise errors.TooLarge(
            f"The decoded content is {len(data)} bytes, larger than the limit "
            f"of {cap} bytes (OSW_MAX_FILE_BYTES). Raise the limit, or use "
            "upload_file_from_dir when OSW_FILES_DIR is configured."
        )
    wf = _file_controller(ctx, title)
    stream = BytesIO(data)
    stream.name = title_from_full_title(title)
    if name is not None:
        wf.name = name
    overwrite_opt = OverwriteOptions.true if overwrite else OverwriteOptions.false
    kwargs = {} if overwrite_meta is None else {"overwrite_meta": overwrite_meta}
    if label_models:
        kwargs["label"] = label_models
    wf.put(stream, overwrite=overwrite_opt, **kwargs)
    return {
        "title": f"{wf.namespace}:{wf.title}",
        "url": wf.url,
    }
