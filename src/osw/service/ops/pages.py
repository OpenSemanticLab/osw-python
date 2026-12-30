"""Page transfer between wikis: export a page as a package, import it elsewhere.

``export_page`` reads a page (all slots, its file binary, optionally the files it
refers to and the pages it depends on) and returns one base64 package.
``import_page`` writes such a package to the connected wiki. Both are MCP-only:
the package is a base64 string, which an agent moves between two MCP servers
without reading it.

The core is in two plain functions, :func:`build_envelope` and
:func:`apply_envelope`, which the CLI copy command calls directly with a size
limit of ``None`` and without the base64 transport.

Everything is held in memory; no path is accepted or returned.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import urllib.parse
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

import mwclient.errors
from pydantic.v1 import ValidationError as PydanticValidationError

from osw.controller.file.wiki import assert_upload_success, reraise_upload_error
from osw.controller.page_package import get_required_pages_from_content
from osw.model.page_package import (
    NAMESPACE_CONST_TO_NAMESPACE_MAPPING,
    NAMESPACE_TO_NAMESPACE_CONST_MAPPING,
    PagePackage,
    PagePackageBundle,
    PagePackagePage,
    PagePackagePageSlot,
    PageTransferDependency,
    PageTransferEnvelope,
    PageTransferSource,
)
from osw.service import errors
from osw.service.context import Context
from osw.service.names import resolve_bare_name
from osw.service.ops.files import decode_base64_strict, read_file_bytes
from osw.service.ops.files_dir import _access_error, _files_root
from osw.service.registry import operation
from osw.wtsite import SLOTS, WtSite, slot_file_name, slot_file_text

# Prefix of every edit and upload summary written by an import.
SUMMARY_PREFIX = "[osw import_page]"

# Page on the target whose schema declares the optional copy-origin property.
ENTITY_CATEGORY_TITLE = "Category:Entity"
COPIED_FROM_KEY = "copied_from"

# Used for the tool description of import_page and the ``guidance`` result field.
PAGE_PACKAGE_GUIDANCE = (
    "Dependency pages (categories, properties, templates and the like) are usually "
    "part of a page package. Copying them between instances makes them diverge from "
    "the package version. An update of the page package on the target can later "
    "change them and break the copied page. Recommended ways: a change in a dev "
    "branch of the page package, a new version of the page package, or a page patch."
)

_DEPENDENCY_ATTENTION = frozenset({"exists_differs", "missing", "exists_unchecked"})


def _append_doc(text: str):
    """Append ``text`` to the docstring of the decorated function."""

    def deco(fn):
        fn.__doc__ = fn.__doc__.rstrip() + "\n\n" + text
        return fn

    return deco


# -- helpers ----------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _get_page(site: WtSite, title: str):
    return site.get_page(WtSite.GetPageParam(titles=[title])).pages[0]


def _source_domain(ctx: Context) -> str:
    """The host of the connected wiki, else the configured domain."""
    host = getattr(getattr(ctx.osw.site, "mw_site", None), "host", None)
    if isinstance(host, str) and host:
        return host
    return ctx.settings.domain or "<SOURCE_DOMAIN>"


def _split_title(title: str) -> tuple[str, str]:
    """Return ``(name, namespace constant)`` of a full page title.

    A prefix that is not a known namespace stays part of the name in NS_MAIN, so
    every title survives the round trip unchanged.
    """
    if ":" in title:
        prefix, name = title.split(":", 1)
        const = NAMESPACE_TO_NAMESPACE_CONST_MAPPING.get(prefix)
        if const is not None:
            return name, const
    return title, "NS_MAIN"


def _title_of(page: PagePackagePage) -> str:
    """The full title of a package page. Raises ``InvalidInput`` for an unknown namespace."""
    namespace = NAMESPACE_CONST_TO_NAMESPACE_MAPPING.get(page.namespace)
    if namespace is None:
        raise errors.InvalidInput(
            f"Package page '{page.name}' has an unknown namespace {page.namespace!r}."
        )
    return page.name if namespace == "Main" else f"{namespace}:{page.name}"


def _namespace_name(title: str) -> Optional[str]:
    _name, const = _split_title(title)
    namespace = NAMESPACE_CONST_TO_NAMESPACE_MAPPING[const]
    return None if namespace == "Main" else namespace


def _is_file_title(title: str) -> bool:
    return _split_title(title)[1] == "NS_FILE"


def _envelope_bytes(envelope: PageTransferEnvelope) -> bytes:
    return json.dumps(
        envelope.dict(exclude_none=True), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def _cli_command(
    title: str, domain: str, include_files: bool, dependency_depth: int
) -> str:
    command = f'osw page copy "{title}" --source {domain} --target <TARGET_DOMAIN>'
    if include_files:
        command += " --include-files"
    if dependency_depth:
        command += f" --dependency-depth {dependency_depth}"
    return command


def _page_refs(page) -> list[str]:
    """Titles of the pages that the slots of ``page`` refer to, sorted."""
    refs: set[str] = set()
    for slot in page._slots:
        content = page.get_slot_content(slot)
        if content is None:
            continue
        refs.update(get_required_pages_from_content(slot, content))
    return sorted(refs)


# -- export -----------------------------------------------------------------
def build_envelope(
    ctx: Context,
    title: str,
    *,
    include_files: bool = False,
    dependency_depth: int = 0,
    max_dependencies: int = 200,
    cap: Optional[int],
) -> tuple[PageTransferEnvelope, dict]:
    """Read ``title`` from the connected wiki into a transfer envelope.

    ``cap`` is the largest allowed size in bytes of the JSON envelope; ``None``
    means no limit. Exceeding it raises ``TooLarge`` with the ``osw page copy``
    command line for this title.

    Returns ``(envelope, info)``. ``info`` holds ``files`` (title, size and
    sha256 of each binary), ``hint`` (text or ``None``) and ``title``. Turn both
    into the export result with :func:`export_result`.
    """
    _check_title(title)
    if dependency_depth < 0:
        raise errors.InvalidInput("dependency_depth must not be negative.")
    if max_dependencies < 1:
        raise errors.InvalidInput("max_dependencies must be at least 1.")
    site = ctx.osw.site
    domain = _source_domain(ctx)

    def too_large(detail: str) -> errors.TooLarge:
        return errors.TooLarge(
            f"{detail} The limit is {cap} bytes (OSW_MAX_FILE_BYTES; file bytes "
            "are base64 inside the package, so a file may be at most about 3/4 "
            "of the limit). Copy the page with the CLI instead, which has no "
            f"limit: {_cli_command(title, domain, include_files, dependency_depth)}"
        )

    fetched: dict[str, Any] = {}

    def get(page_title: str):
        if page_title not in fetched:
            fetched[page_title] = _get_page(site, page_title)
        return fetched[page_title]

    root = get(title)
    if not root.exists:
        raise errors.NotFound(f"Page '{title}' does not exist.")

    hints: list[str] = []

    # files referenced by the requested page
    file_titles: list[str] = []
    if include_files:
        for ref in sorted(root.find_file_page_refs_in_slots()):
            if ref == title:
                continue
            if get(ref).exists:
                file_titles.append(ref)
            else:
                hints.append(f"File page '{ref}' does not exist on the source.")

    # dependency walk, breadth first
    excluded = {title, *file_titles}
    found: dict[str, int] = {}
    complete = True
    queue: list[tuple[str, int]] = [(title, 0)]
    while queue and complete:
        current, depth = queue.pop(0)
        page = get(current)
        if not page.exists:
            continue
        for dep in _page_refs(page):
            if dep in excluded or dep in found:
                continue
            if len(found) >= max_dependencies:
                complete = False
                break
            found[dep] = depth + 1
            queue.append((dep, depth + 1))
    if not complete:
        hints.append(
            f"The dependency walk stopped at max_dependencies={max_dependencies}; "
            "deeper dependencies were not checked."
        )

    dependencies = [
        PageTransferDependency(
            title=dep,
            depth=depth,
            included=depth <= dependency_depth and bool(get(dep).exists),
        )
        for dep, depth in found.items()
    ]
    included = [d for d in dependencies if d.included]
    included.sort(key=lambda d: -d.depth)  # stable: deepest first

    order = [d.title for d in included] + file_titles + [title]
    estimate = 0
    files: list[dict] = []
    pages: list[PagePackagePage] = []
    revision_ids: dict[str, int] = {}
    for page_title in order:
        page = get(page_title)
        name, namespace = _split_title(page_title)
        slots = {}
        for slot in page._slots:
            content = page.get_slot_content(slot)
            if content is None:
                continue
            slots[slot] = PagePackagePageSlot(
                content=content, content_model=page.get_slot_content_model(slot)
            )
        package_page = PagePackagePage(name=name, namespace=namespace, slots=slots)
        if _is_file_title(page_title):
            try:
                raw, mime = (
                    read_file_bytes(ctx, page_title, unlimited=True)
                    if cap is None
                    else read_file_bytes(ctx, page_title, max_bytes=cap * 3 // 4)
                )
            except errors.TooLarge as exc:
                raise too_large(f"File '{page_title}' is too large to export.") from exc
            if cap is not None and estimate + (len(raw) * 4 + 2) // 3 > cap:
                raise too_large("The package would be larger than the limit.")
            digest = _sha256(raw)
            package_page.file_content_base64 = base64.b64encode(raw).decode("ascii")
            package_page.file_sha256 = digest
            package_page.file_mime = mime
            files.append({"title": page_title, "size": len(raw), "sha256": digest})
        estimate += len(
            json.dumps(package_page.dict(exclude_none=True), ensure_ascii=False).encode(
                "utf-8"
            )
        )
        if cap is not None and estimate > cap:
            raise too_large("The package would be larger than the limit.")
        pages.append(package_page)
        revision_ids[page_title] = int(page._current_revision["revid"])

    envelope = PageTransferEnvelope(
        source=PageTransferSource(
            domain=domain,
            url=_page_url(domain, title),
            revision_ids=revision_ids,
            exported_at=_now(),
        ),
        pages=pages,
        dependencies=dependencies,
        dependencies_complete=complete,
    )
    if cap is not None and len(_envelope_bytes(envelope)) > cap:
        raise too_large("The package is larger than the limit.")
    info = {"title": title, "files": files, "hint": " ".join(hints) or None}
    return envelope, info


def export_result(envelope: PageTransferEnvelope, info: dict) -> dict:
    """The ``export_page`` result for an envelope and the ``info`` of ``build_envelope``."""
    data = _envelope_bytes(envelope)
    return {
        "title": info["title"],
        "package": base64.b64encode(data).decode("ascii"),
        "sha256": _sha256(data),
        "size": len(data),
        "pages": [_title_of(p) for p in envelope.pages],
        "files": info["files"],
        "dependencies": [d.dict() for d in envelope.dependencies],
        "dependencies_complete": envelope.dependencies_complete,
        "hint": info["hint"],
    }


@operation(
    group="page",
    surfaces=frozenset({"mcp"}),
    read_only_hint=True,
    idempotent_hint=True,
)
def export_page(
    ctx: Context,
    title: str,
    include_files: bool = False,
    dependency_depth: int = 0,
    max_dependencies: int = 200,
) -> dict:
    """Export a page with all its slots as one base64 package for import_page.

    Pass the returned ``package`` and ``sha256`` to import_page on another
    instance. A File page carries its binary. With include_files, the files
    the page refers to are added with their binaries. Dependencies (pages the
    slots refer to) are always listed with their depth; those with
    depth <= dependency_depth are also included with their content. The walk
    stops after max_dependencies titles and says so in dependencies_complete
    and hint. The package is limited to OSW_MAX_FILE_BYTES decoded bytes
    (default 10000000); file bytes are base64 inside the package, so a file is
    limited to about 7.5 MB at the default. Over the limit the call fails and
    names the CLI fallback, `osw page copy "<title>" --source <source domain>
    --target <target domain>`, which has no limit. A missing page is an error.
    """
    envelope, info = build_envelope(
        ctx,
        title,
        include_files=include_files,
        dependency_depth=dependency_depth,
        max_dependencies=max_dependencies,
        cap=ctx.settings.max_file_bytes,
    )
    return export_result(envelope, info)


# -- save as page package directory ----------------------------------------
PACKAGES_FILE = "packages.json"


def _package_layout(envelope: PageTransferEnvelope) -> list[tuple[Path, str, bytes]]:
    """``(relative path, kind, bytes)`` of every file of the package directory."""
    files: list[tuple[Path, str, bytes]] = []
    for page in envelope.pages:
        folder = NAMESPACE_CONST_TO_NAMESPACE_MAPPING.get(page.namespace)
        if folder is None:
            raise errors.InvalidInput(
                f"Package page '{page.name}' has an unknown namespace "
                f"{page.namespace!r}."
            )
        for slot, value in page.slots.items():
            model = value.content_model or SLOTS[slot]["content_model"]
            name = slot_file_name(page.name, slot, model)
            text = slot_file_text(value.content)
            files.append((Path(folder, *name.split("/")), "slot", text.encode("utf-8")))
        if page.file_content_base64 is not None:
            raw = decode_base64_strict(
                page.file_content_base64, f"file_content_base64 of '{page.name}'"
            )
            files.append((Path(folder, *page.name.split("/")), "file", raw))
    return files


def write_package_dir(
    envelope: PageTransferEnvelope, target: Path, *, overwrite: bool = False
) -> dict:
    """Write an envelope as a page package directory (``packages.json`` + files).

    The layout is the one ``WtPage.dump`` writes: slot files
    ``<Namespace>/<name>.slot_<slot>.<content model>``, the binary of a File page
    at ``<Namespace>/<name>``, and one ``packages.json`` (a ``PagePackageBundle``)
    that lists them by URL path, without inline content. Refuses to replace an
    existing file unless ``overwrite`` is true, and checks that before writing
    anything. Returns the relative paths written; never an absolute path.
    """
    layout = _package_layout(envelope)
    target.mkdir(parents=True, exist_ok=True)
    package_pages: list[PagePackagePage] = []
    for page in envelope.pages:
        folder = NAMESPACE_CONST_TO_NAMESPACE_MAPPING[page.namespace]
        entry = PagePackagePage(name=page.name, namespace=page.namespace, slots={})
        jsondata = page.slots.get("jsondata")
        if jsondata is not None and isinstance(jsondata.content, dict):
            label = jsondata.content.get("name")
            if isinstance(label, str):
                entry.label = label
        for slot, value in page.slots.items():
            model = value.content_model or SLOTS[slot]["content_model"]
            url_path = urllib.parse.quote(
                f"{folder}/{slot_file_name(page.name, slot, model)}"
            )
            if slot == "main":
                entry.urlPath = url_path
            else:
                entry.slots[slot] = PagePackagePageSlot(urlPath=url_path)
        if page.file_content_base64 is not None:
            entry.fileURLPath = f"{folder}/{page.name}"
        package_pages.append(entry)

    requested = _title_of(envelope.pages[-1])
    global_id = "page-copy." + re.sub(r"[^A-Za-z0-9._-]", "_", requested)
    bundle = PagePackageBundle(
        packages={
            global_id: PagePackage(
                globalID=global_id,
                description=(
                    f"Pages copied from {envelope.source.url} "
                    f"on {envelope.source.exported_at}."
                ),
                version="0.0.0",
                baseURL="",
                pages=package_pages,
            )
        }
    )
    written = [(Path(PACKAGES_FILE), "packages", b""), *layout]
    if not overwrite:
        existing = [
            str(rel.as_posix()) for rel, _, _ in written if (target / rel).exists()
        ]
        if existing:
            raise errors.InvalidInput(
                f"Already exists in the directory: {', '.join(existing)}. Pass "
                "overwrite to replace."
            )
    text = bundle.json(exclude_none=True, indent=4, ensure_ascii=False)
    for rel, kind, data in written:
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if kind == "packages":
            path.write_text(text, encoding="utf-8")
        else:
            path.write_bytes(data)
    return {"files": [rel.as_posix() for rel, _, _ in written]}


@operation(
    group="page",
    surfaces=frozenset({"mcp"}),
    available=lambda s: s.files_dir is not None,
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
)
def save_page_package(
    ctx: Context,
    title: str,
    dir_name: str,
    include_files: bool = False,
    dependency_depth: int = 0,
    max_dependencies: int = 200,
    overwrite: bool = False,
) -> dict:
    """Save a page and its files as a page package in the files directory.

    ``dir_name`` is a bare directory name (no path) inside the
    operator-configured files directory; it is created when missing. It gets a
    ``packages.json`` and one file per slot, in the layout of a page package
    that the osw page package tools read: dependencies listed by
    dependency_depth are included as pages, include_files adds the files the page
    refers to. Existing files are only replaced when ``overwrite`` is true.
    The size limit OSW_MAX_FILE_BYTES applies; over it use `osw page save-package`
    on the command line. Writes nothing to the wiki. Returns the title, the
    directory name and the relative file names, never a path.
    """
    root = _files_root(ctx.settings)
    target = resolve_bare_name(root, dir_name)
    try:
        if target.exists() and not target.is_dir():
            raise errors.InvalidInput(f"'{dir_name}' is not a directory.")
    except OSError as exc:
        raise _access_error("check", dir_name, exc) from None
    envelope, info = build_envelope(
        ctx,
        title,
        include_files=include_files,
        dependency_depth=dependency_depth,
        max_dependencies=max_dependencies,
        cap=ctx.settings.max_file_bytes,
    )
    try:
        result = write_package_dir(envelope, target, overwrite=overwrite)
    except OSError as exc:
        raise _access_error("write", dir_name, exc) from None
    return {
        "title": title,
        "dir_name": dir_name,
        "files": result["files"],
        "pages": [_title_of(p) for p in envelope.pages],
        "dependencies": [d.dict() for d in envelope.dependencies],
        "dependencies_complete": envelope.dependencies_complete,
        "hint": info["hint"],
    }


# -- import -----------------------------------------------------------------
def parse_package(ctx: Context, package: str, sha256: str) -> PageTransferEnvelope:
    """Decode and check a base64 package. Raises before anything is written."""
    cap = ctx.settings.max_file_bytes
    if len(package) * 3 // 4 > cap + 3:
        raise errors.TooLarge(
            f"package is {len(package)} characters, which decodes to more than the "
            f"limit of {cap} bytes (OSW_MAX_FILE_BYTES). Raise the limit, or copy "
            "the page with the `osw page copy` CLI command."
        )
    raw = decode_base64_strict(package, "package")
    if len(raw) > cap:
        raise errors.TooLarge(
            f"The decoded package is {len(raw)} bytes, larger than the limit of "
            f"{cap} bytes (OSW_MAX_FILE_BYTES). Raise the limit, or copy the page "
            "with the `osw page copy` CLI command."
        )
    if _sha256(raw) != str(sha256).strip().lower():
        raise errors.InvalidInput("The sha256 does not match the package.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise errors.InvalidInput(f"The package is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise errors.InvalidInput("The package is not a JSON object.")
    if data.get("format") != "osw-page-package" or data.get("version") != 1:
        raise errors.InvalidInput(
            f"Unknown package format {data.get('format')!r} version "
            f"{data.get('version')!r}; expected 'osw-page-package' version 1."
        )
    try:
        return PageTransferEnvelope.parse_obj(data)
    except PydanticValidationError as exc:
        raise errors.InvalidInput(f"The package does not validate: {exc}") from exc


def _check_title(title: str) -> None:
    """Refuse a title with ``#``: MediaWiki titles cannot contain it.

    In OSL, ``Item:OSW...#OSW...`` names a subobject inside the page before
    the ``#``; the subobject is copied with that page.
    """
    if "#" in title:
        page = title.split("#", 1)[0]
        raise errors.InvalidInput(
            f"'{title}' is not a page title: a title cannot contain '#'. "
            f"The part after '#' is a subobject or section of '{page}'. "
            f"Copy '{page}' instead."
        )


def _check_envelope(envelope: PageTransferEnvelope) -> dict[str, bytes]:
    """Validate pages, slots and file digests; return the decoded binaries by title."""
    if not envelope.pages:
        raise errors.InvalidInput("The package contains no pages.")
    binaries: dict[str, bytes] = {}
    for page in envelope.pages:
        title = _title_of(page)
        _check_title(title)
        for slot, value in page.slots.items():
            if slot not in SLOTS:
                raise errors.InvalidSlot(
                    f"Unknown slot '{slot}' on '{title}'. Valid slots: {list(SLOTS)}"
                )
            if value.content is None:
                raise errors.InvalidInput(f"Slot '{slot}' of '{title}' has no content.")
            model = value.content_model or SLOTS[slot]["content_model"]
            if model == "json" and not isinstance(value.content, (dict, list)):
                raise errors.InvalidContent(
                    f"Slot '{slot}' of '{title}' is JSON; content must be an "
                    "object or array."
                )
            if model == "wikitext" and not isinstance(value.content, str):
                raise errors.InvalidContent(
                    f"Slot '{slot}' of '{title}' is wikitext; content must be a string."
                )
        if page.file_content_base64 is not None:
            if page.namespace != "NS_FILE":
                raise errors.InvalidInput(
                    f"'{title}' carries a file but is not a File page."
                )
            raw = decode_base64_strict(
                page.file_content_base64, f"file_content_base64 of '{title}'"
            )
            if page.file_sha256 and page.file_sha256.lower() != _sha256(raw):
                raise errors.InvalidInput(
                    f"The file_sha256 of '{title}' does not match its file content."
                )
            binaries[title] = raw
    return binaries


def _page_url(domain: str, title: str) -> str:
    """URL of ``title`` on ``domain``, with spaces as ``_`` and the title encoded."""
    path = urllib.parse.quote(title.replace(" ", "_"), safe=":/")
    return f"https://{domain}/wiki/{path}"


def _strip_copied_from(content: Any) -> Any:
    if isinstance(content, dict) and COPIED_FROM_KEY in content:
        return {k: v for k, v in content.items() if k != COPIED_FROM_KEY}
    return content


def _differing_slots(target, page: PagePackagePage, exists: bool) -> list[str]:
    """Names of the package slots whose content is not on ``target``."""
    if not exists:
        return list(page.slots)
    differs = []
    for name, slot in page.slots.items():
        if name not in target._slots:
            differs.append(name)
            continue
        current = target.get_slot_content(name)
        new = slot.content
        if name == "jsondata":
            current, new = _strip_copied_from(current), _strip_copied_from(new)
        if current != new:
            differs.append(name)
    return differs


def _file_differs(ctx: Context, title: str, digest: str) -> bool:
    """True when the target has no file or another file than ``digest``."""
    try:
        current, _ = read_file_bytes(ctx, title)
    except (errors.NotFound, errors.TooLarge):
        return True
    return _sha256(current) != digest


def _copied_from_declared(site: WtSite, warnings: list[str]) -> bool:
    """True when the Entity schema of the target declares ``copied_from``."""
    try:
        page = _get_page(site, ENTITY_CATEGORY_TITLE)
        if not page.exists:
            return False
        schema = page.get_slot_content("jsonschema")
        properties = schema.get("properties") if isinstance(schema, dict) else None
        return isinstance(properties, dict) and COPIED_FROM_KEY in properties
    except Exception as exc:
        warnings.append(
            f"Could not read {ENTITY_CATEGORY_TITLE} on the target ({exc}); "
            f"{COPIED_FROM_KEY} is not written."
        )
        return False


def apply_envelope(
    ctx: Context,
    envelope: PageTransferEnvelope,
    *,
    overwrite: bool,
    dry_run: bool,
    tool: str,
) -> dict:
    """Write an envelope to the connected wiki and return the import result.

    Writes through ``ctx.osw.site`` and records each written page on
    ``ctx.ledger`` as ``tool``, right after the write. Nothing is written or
    recorded when ``dry_run`` is true. Raises before any write when the
    envelope does not validate.
    """
    binaries = _check_envelope(envelope)
    site = ctx.osw.site
    included = {d.title for d in envelope.dependencies if d.included}
    last = len(envelope.pages) - 1

    results: list[dict] = []
    status: dict[str, str] = {}
    warnings: list[str] = []
    declared: Optional[bool] = None
    copied_at = _now()

    for index, package_page in enumerate(envelope.pages):
        title = _title_of(package_page)
        role = (
            "page" if index == last else "dependency" if title in included else "file"
        )
        entry: dict = {
            "title": title,
            "role": role,
            "action": None,
            "differs": [],
            "file_sha256": (_sha256(binaries[title]) if title in binaries else None),
            "error": None,
        }
        results.append(entry)
        uploaded = False
        existed = False
        try:
            target = _get_page(site, title)
            existed = bool(target.exists)
            differs = _differing_slots(target, package_page, existed)
            file_differs = title in binaries and (
                not existed or _file_differs(ctx, title, entry["file_sha256"])
            )
            if file_differs:
                differs.append("file")
            entry["differs"] = differs

            if role == "dependency":
                action = "create" if not existed else "skip" if differs else "unchanged"
            elif existed and not overwrite:
                action = "skip"
            elif existed and not differs:
                action = "unchanged"
            else:
                action = "update" if existed else "create"
            entry["action"] = action

            if action in ("create", "update") and not dry_run:
                url = _page_url(envelope.source.domain, title)
                revision = envelope.source.revision_ids.get(title)
                summary = f"{SUMMARY_PREFIX} copied from {url} revision {revision}"
                if file_differs:
                    _upload(site, title, binaries[title], summary)
                    uploaded = True
                if declared is None:
                    declared = _copied_from_declared(site, warnings)
                for name, slot in package_page.slots.items():
                    content = slot.content
                    if name == "jsondata" and declared and isinstance(content, dict):
                        content = copy.deepcopy(content)
                        content[COPIED_FROM_KEY] = {
                            "url": url,
                            "revision_id": revision,
                            "copied_at": copied_at,
                        }
                    if name not in target._slots:
                        target.create_slot(
                            name, slot.content_model or SLOTS[name]["content_model"]
                        )
                    target.set_slot_content(name, content)
                target.edit(comment=summary)
                _record(ctx, tool, title, existed, package_page)
                if role == "dependency":
                    status[title] = "created"
                continue
        except Exception as exc:
            entry["action"] = "failed"
            entry["error"] = str(exc)
            if uploaded:
                # the file changed even though the edit did not
                _record(ctx, tool, title, existed, package_page, slots=[])
            break
        if role == "dependency":
            status[title] = {
                "create": "missing",
                "skip": "exists_differs",
                "unchanged": "exists_identical",
            }[entry["action"]]

    dependencies = []
    for dep in envelope.dependencies:
        if dep.included:
            if dep.title in status:
                dependencies.append({"title": dep.title, "status": status[dep.title]})
            continue
        try:
            exists = bool(_get_page(site, dep.title).exists)
        except Exception as exc:
            warnings.append(f"Could not check dependency '{dep.title}' ({exc}).")
            continue
        dependencies.append({
            "title": dep.title,
            "status": "exists_unchecked" if exists else "missing",
        })
    needs_guidance = (
        any(d["status"] in _DEPENDENCY_ATTENTION for d in dependencies)
        or not envelope.dependencies_complete
    )
    return {
        "dry_run": dry_run,
        "pages": results,
        "dependencies": dependencies,
        "dependencies_complete": envelope.dependencies_complete,
        "warnings": warnings,
        "guidance": PAGE_PACKAGE_GUIDANCE if needs_guidance else None,
    }


def _upload(site: WtSite, title: str, data: bytes, summary: str) -> None:
    """Upload ``data`` as the file of ``title`` with the raw upload API.

    Not ``WikiFileController.put``, which rewrites the jsondata of the page.
    """
    name = title.split(":", 1)[1]
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    try:
        result = site.mw_site.upload(
            file=BytesIO(data), filename=name, comment=summary, ignore=True
        )
    except mwclient.errors.APIError as exc:
        reraise_upload_error(exc, site, name, suffix)
    assert_upload_success(result, name, site.mw_site.host)


def _record(
    ctx: Context,
    tool: str,
    title: str,
    existed: bool,
    page: PagePackagePage,
    slots: Optional[list[str]] = None,
) -> None:
    jsondata = page.slots["jsondata"].content if "jsondata" in page.slots else None
    uuid = jsondata.get("uuid") if isinstance(jsondata, dict) else None
    ctx.ledger.record(
        title,
        op="update" if existed else "create",
        tool=tool,
        slots=list(page.slots) if slots is None else slots,
        namespace=_namespace_name(title),
        uuid=uuid if isinstance(uuid, str) else None,
    )


@operation(
    group="page",
    surfaces=frozenset({"mcp"}),
    writes=True,
    destructive_hint=False,
    idempotent_hint=True,
)
@_append_doc(PAGE_PACKAGE_GUIDANCE)
def import_page(
    ctx: Context,
    package: str,
    sha256: str,
    overwrite: bool = False,
    dry_run: bool = True,
) -> dict:
    """Write a package made by export_page to this instance.

    ``dry_run`` defaults to true: nothing is written, the result tells what
    would happen. Run it first, then repeat with dry_run=false. The package is
    refused before any write when it is not valid base64 or JSON, its sha256
    differs, its format is unknown or it exceeds OSW_MAX_FILE_BYTES. The
    requested page and its files are skipped when they exist and overwrite is
    false; dependency pages are never overwritten and are reported as created,
    missing, exists_identical, exists_differs or exists_unchecked. A file is
    uploaded before the slots of its page, and all slots of a page are written
    in one edit. There is no rollback: on the first failure the page is
    reported as failed, the remaining pages are not processed, and pages
    written before it stay. The result lists titles, actions, slot names and
    digests, never content. Every written page is recorded in the ledger.
    """
    envelope = parse_package(ctx, package, sha256)
    return apply_envelope(
        ctx, envelope, overwrite=overwrite, dry_run=dry_run, tool="import_page"
    )
