"""Page transfer between wikis: export a page as a package, import it elsewhere.

``export_page`` reads pages (all slots, the file binaries, optionally the files
they refer to and the categories, properties and templates they depend on) and
returns one base64 package. ``import_page`` writes such a package to the
connected wiki. Both are MCP-only: the package is a base64 string, which an
agent moves between two MCP servers without reading it. ``save_page_package``
writes the same content as a page package directory and ``load_page_package``
writes such a directory to the connected wiki.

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
from osw.controller.page_package import PATTERNS
from osw.model.page_package import (
    NAMESPACE_CONST_TO_NAMESPACE_MAPPING,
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
from osw.wtsite import (
    SLOTS,
    SlotsIgnoredError,
    WtSite,
    jsondata_label,
    new_package_page,
    slot_file_text,
    split_page_title,
)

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

# Number of category levels that include_categories follows by default.
DEFAULT_CATEGORY_DEPTH = 10

# A parent category in a jsonschema: ``/wiki/Category:<name>?action=raw``.
_CATEGORY_URL = re.compile(r"/wiki/(Category:[^?#\"]+)\?action")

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


def _title_of(page: PagePackagePage) -> str:
    """The full title of a package page. Raises ``InvalidInput`` for an unknown namespace."""
    namespace = NAMESPACE_CONST_TO_NAMESPACE_MAPPING.get(page.namespace)
    if namespace is None:
        raise errors.InvalidInput(
            f"Package page '{page.name}' has an unknown namespace {page.namespace!r}."
        )
    return page.name if namespace == "Main" else f"{namespace}:{page.name}"


def _namespace_name(title: str) -> Optional[str]:
    _name, _prefix, const = split_page_title(title, unknown_namespace_in_main=True)
    namespace = NAMESPACE_CONST_TO_NAMESPACE_MAPPING[const]
    return None if namespace == "Main" else namespace


def _is_file_title(title: str) -> bool:
    return split_page_title(title, unknown_namespace_in_main=True)[2] == "NS_FILE"


def _envelope_bytes(envelope: PageTransferEnvelope) -> bytes:
    return json.dumps(
        envelope.dict(exclude_none=True), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def _cli_command(
    titles: list[str],
    domain: str,
    *,
    include_categories: bool,
    category_depth: int,
    include_properties: bool,
    include_templates: bool,
    include_files: bool,
) -> str:
    quoted = " ".join(f'"{title}"' for title in titles)
    command = f"osw page copy {quoted} --source {domain} --target <TARGET_DOMAIN>"
    if include_files:
        command += " --include-files"
    if include_categories:
        command += " --include-categories"
        if category_depth != DEFAULT_CATEGORY_DEPTH:
            command += f" --category-depth {category_depth}"
    if include_properties:
        command += " --include-properties"
    if include_templates:
        command += " --include-templates"
    return command


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _category_types(page) -> list[str]:
    """The ``Category:`` titles in ``type`` of the jsondata of ``page``."""
    jsondata = page.get_slot_content("jsondata")
    if not isinstance(jsondata, dict):
        return []
    return [
        v
        for v in _as_list(jsondata.get("type"))
        if isinstance(v, str) and v.startswith("Category:")
    ]


def _category_parents(page) -> list[str]:
    """The parent categories of ``page``, in order and without duplicates.

    Taken from ``subclass_of`` in the jsondata, from the ``$ref`` of the ``allOf``
    entries of the jsonschema and from the string entries of its ``@context``.
    """
    parents: list[str] = []
    jsondata = page.get_slot_content("jsondata")
    if isinstance(jsondata, dict):
        parents.extend(
            v
            for v in _as_list(jsondata.get("subclass_of"))
            if isinstance(v, str) and v.startswith("Category:")
        )
    schema = page.get_slot_content("jsonschema")
    if isinstance(schema, dict):
        urls = [
            entry.get("$ref") if isinstance(entry, dict) else None
            for entry in _as_list(schema.get("allOf"))
        ]
        urls.extend(_as_list(schema.get("@context")))
        for url in urls:
            match = _CATEGORY_URL.search(url) if isinstance(url, str) else None
            if match:
                parents.append(urllib.parse.unquote(match.group(1)))
    return list(dict.fromkeys(parents))


def _property_refs(page) -> list[str]:
    """The ``Property:`` titles in the ``@context`` of the jsonschema of ``page``."""
    schema = page.get_slot_content("jsonschema")
    if not isinstance(schema, dict):
        return []
    found: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            value = value.get("@id")
        if isinstance(value, str) and value.startswith("Property:"):
            found.append(value)

    for entry in _as_list(schema.get("@context")):
        if isinstance(entry, dict):
            for value in entry.values():
                visit(value)
        else:
            visit(entry)
    return list(dict.fromkeys(found))


_TEMPLATE_NAMESPACES = ("JsonSchema", "Template", "Module", "MediaWiki")


def _template_refs(page) -> list[str]:
    """Template, JsonSchema, Module and MediaWiki titles that the jsonschema of
    ``page`` refers to by URL. Other namespaces (Item:, Property:, ...) are ignored."""
    schema = page.get_slot_content("jsonschema")
    if not isinstance(schema, dict):
        return []
    text = json.dumps(schema, indent=4, ensure_ascii=False)
    found = re.findall(PATTERNS["Template strings"].pattern.pattern, text, re.MULTILINE)
    return list(
        dict.fromkeys(
            t for t in found if t.split(":", 1)[0] in _TEMPLATE_NAMESPACES and ":" in t
        )
    )


# -- export -----------------------------------------------------------------
def build_envelope(
    ctx: Context,
    titles: list[str],
    *,
    include_categories: bool = False,
    category_depth: int = DEFAULT_CATEGORY_DEPTH,
    include_properties: bool = False,
    include_templates: bool = False,
    include_files: bool = False,
    max_dependencies: int = 200,
    cap: Optional[int],
) -> tuple[PageTransferEnvelope, dict]:
    """Read ``titles`` from the connected wiki into a transfer envelope.

    ``cap`` is the largest allowed size in bytes of the JSON envelope; ``None``
    means no limit. Exceeding it raises ``TooLarge`` with the ``osw page copy``
    command line for these titles.

    Every requested title must exist. Dependencies are collected by type:
    categories (the ``type`` and the parent categories, up to ``category_depth``
    levels), properties and templates (referred to by the requested pages and
    the included categories) and, with ``include_files``, the files that any
    collected page refers to. Items are never collected. A dependency whose type
    is not included is listed with ``included`` false when a requested page
    refers to it directly.

    Returns ``(envelope, info)``. ``info`` holds ``files`` (title, size and
    sha256 of each binary), ``hint`` (text or ``None``) and ``titles``. Turn both
    into the export result with :func:`export_result`.
    """
    if isinstance(titles, str):
        raise errors.InvalidInput("titles must be a list of titles, not a string.")
    requested = list(dict.fromkeys(titles))
    if not requested:
        raise errors.InvalidInput("titles must contain at least one page title.")
    for title in requested:
        _check_title(title)
    if category_depth < 1:
        raise errors.InvalidInput("category_depth must be at least 1.")
    if max_dependencies < 1:
        raise errors.InvalidInput("max_dependencies must be at least 1.")
    site = ctx.osw.site
    domain = _source_domain(ctx)

    def too_large(detail: str) -> errors.TooLarge:
        command = _cli_command(
            requested,
            domain,
            include_categories=include_categories,
            category_depth=category_depth,
            include_properties=include_properties,
            include_templates=include_templates,
            include_files=include_files,
        )
        return errors.TooLarge(
            f"{detail} The limit is {cap} bytes (OSW_MAX_FILE_BYTES; file bytes "
            "are base64 inside the package, so a file may be at most about 3/4 "
            "of the limit). Copy the pages with the CLI instead, which has no "
            f"limit: {command}"
        )

    fetched: dict[str, Any] = {}

    def get(page_title: str):
        if page_title not in fetched:
            fetched[page_title] = _get_page(site, page_title)
        return fetched[page_title]

    missing = [t for t in requested if not get(t).exists]
    if missing:
        names = ", ".join(f"'{t}'" for t in missing)
        raise errors.NotFound(
            f"Page {names} does not exist."
            if len(missing) == 1
            else f"Pages {names} do not exist."
        )

    hints: list[str] = []
    found: list[PageTransferDependency] = []
    seen = set(requested)
    complete = True

    def add(dep_title: str, kind: str, depth: int, include: bool) -> bool:
        """Record a dependency; True when it is new and included.

        A title that is already known is not recorded again. Past
        ``max_dependencies`` nothing is recorded and the walk is incomplete.
        """
        nonlocal complete
        if dep_title in seen:
            return False
        if len(found) >= max_dependencies:
            complete = False
            return False
        seen.add(dep_title)
        included = include and bool(get(dep_title).exists)
        found.append(
            PageTransferDependency(
                title=dep_title, depth=depth, included=included, kind=kind
            )
        )
        return included

    # categories: the types of the requested pages, then their parents
    seeds: list[str] = []
    for title in requested:
        # a category page is not a member of its own type category
        if _namespace_name(title) != "Category":
            seeds.extend(_category_types(get(title)))
        seeds.extend(_category_parents(get(title)))
    seeds = list(dict.fromkeys(seeds))
    if include_categories:
        queue: list[tuple[str, int]] = []
        for seed in seeds:
            if add(seed, "category", 1, True):
                queue.append((seed, 1))
        while queue and complete:
            current, depth = queue.pop(0)
            for parent in _category_parents(get(current)):
                if add(parent, "category", depth + 1, depth < category_depth):
                    queue.append((parent, depth + 1))
    else:
        for seed in seeds:
            add(seed, "category", 1, False)
    categories = [d.title for d in found if d.kind == "category" and d.included]

    # properties and templates of the requested pages and the included categories
    for kind, enabled, refs in (
        ("property", include_properties, _property_refs),
        ("template", include_templates, _template_refs),
    ):
        for source in requested + (categories if enabled else []):
            for ref in refs(get(source)):
                add(ref, kind, 1, enabled)

    if not complete:
        hints.append(
            f"The dependency walk stopped at max_dependencies={max_dependencies}; "
            "deeper dependencies were not checked."
        )

    # files that any collected page refers to; a file page is not scanned
    file_titles: list[str] = []
    if include_files:
        collected = requested + [d.title for d in found if d.included]
        for source in collected:
            if _is_file_title(source):
                continue
            for ref in sorted(get(source).find_file_page_refs_in_slots()):
                if ref in seen or ref in file_titles:
                    continue
                if get(ref).exists:
                    file_titles.append(ref)
                else:
                    hint = f"File page '{ref}' does not exist on the source."
                    if hint not in hints:
                        hints.append(hint)

    included = [d for d in found if d.included]
    by_depth = sorted(
        (d for d in included if d.kind == "category"), key=lambda d: -d.depth
    )  # stable: deepest first
    # category schemas refer to properties and templates, so these come first
    order = (
        [d.title for d in included if d.kind == "property"]
        + [d.title for d in included if d.kind == "template"]
        + [d.title for d in by_depth]
        + file_titles
        + requested
    )
    estimate = 0
    files: list[dict] = []
    pages: list[PagePackagePage] = []
    revision_ids: dict[str, int] = {}
    for page_title in order:
        page = get(page_title)
        package_page = page.to_package_page(
            unknown_namespace_in_main=True, include_label=False
        )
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
            url=_page_url(domain, requested[0]),
            revision_ids=revision_ids,
            exported_at=_now(),
        ),
        pages=pages,
        titles=requested,
        dependencies=found,
        dependencies_complete=complete,
    )
    if cap is not None and len(_envelope_bytes(envelope)) > cap:
        raise too_large("The package is larger than the limit.")
    info = {"titles": requested, "files": files, "hint": " ".join(hints) or None}
    return envelope, info


def export_result(envelope: PageTransferEnvelope, info: dict) -> dict:
    """The ``export_page`` result for an envelope and the ``info`` of ``build_envelope``."""
    data = _envelope_bytes(envelope)
    return {
        "titles": info["titles"],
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
    titles: list[str],
    include_files: bool = False,
    include_categories: bool = False,
    category_depth: int = DEFAULT_CATEGORY_DEPTH,
    include_properties: bool = False,
    include_templates: bool = False,
    max_dependencies: int = 200,
) -> dict:
    """Export pages with all their slots as one base64 package for import_page.

    ``titles`` is a list of full page titles. Pass the returned ``package`` and
    ``sha256`` to import_page on another instance. A File page carries its
    binary. With include_files, the files that the pages and the included
    dependencies refer to are added with their binaries. Dependencies are
    collected by type: include_categories adds the categories of the pages
    (their ``type`` and parent categories, up to category_depth levels, default
    10), include_properties the properties and include_templates the templates
    (for example JsonSchema pages) that the pages and the included categories
    refer to. Items are never collected. A dependency of a type that is not
    included is still listed, with included false, when a page refers to it
    directly. The walk stops after max_dependencies listed dependencies and
    says so in dependencies_complete and hint. The package is limited to
    OSW_MAX_FILE_BYTES decoded bytes (default 10000000); file bytes are base64
    inside the package, so a file is limited to about 7.5 MB at the default.
    Over the limit the call fails and names the CLI fallback, `osw page copy
    "<title>" --source <source domain> --target <target domain>`, which has no
    limit. A missing page is an error.
    """
    envelope, info = build_envelope(
        ctx,
        titles,
        include_categories=include_categories,
        category_depth=category_depth,
        include_properties=include_properties,
        include_templates=include_templates,
        include_files=include_files,
        max_dependencies=max_dependencies,
        cap=ctx.settings.max_file_bytes,
    )
    return export_result(envelope, info)


# -- save as page package directory ----------------------------------------
PACKAGES_FILE = "packages.json"
# Next to packages.json: what a plain page package cannot say (which pages were
# requested, the dependencies and their origin).
TRANSFER_FILE = "transfer.json"
TRANSFER_FORMAT = "osw-page-transfer"


def _package_layout(
    envelope: PageTransferEnvelope,
) -> tuple[list[tuple[Path, str, bytes]], list[PagePackagePage]]:
    """The package directory of an envelope.

    Returns ``(files, entries)``: ``(relative path, kind, bytes)`` of every file and
    the ``PagePackagePage`` of each page that lists its files by URL path.
    """
    files: list[tuple[Path, str, bytes]] = []
    entries: list[PagePackagePage] = []
    for page in envelope.pages:
        folder = NAMESPACE_CONST_TO_NAMESPACE_MAPPING.get(page.namespace)
        if folder is None:
            raise errors.InvalidInput(
                f"Package page '{page.name}' has an unknown namespace "
                f"{page.namespace!r}."
            )
        entry, slot_paths, file_path = new_package_page(
            page.name,
            page.namespace,
            {
                slot: value.content_model or SLOTS[slot]["content_model"]
                for slot, value in page.slots.items()
            },
            folder=folder,
            label=jsondata_label(
                page.slots["jsondata"].content if "jsondata" in page.slots else None,
                str_only=True,
            ),
            has_file=page.file_content_base64 is not None,
        )
        for slot, value in page.slots.items():
            text = slot_file_text(value.content)
            files.append((
                Path(*slot_paths[slot].split("/")),
                "slot",
                text.encode("utf-8"),
            ))
        if page.file_content_base64 is not None:
            raw = decode_base64_strict(
                page.file_content_base64, f"file_content_base64 of '{page.name}'"
            )
            files.append((Path(*file_path.split("/")), "file", raw))
        entries.append(entry)
    return files, entries


def _requested_titles(envelope: PageTransferEnvelope) -> list[str]:
    """The requested titles; for an old envelope without ``titles`` the last page."""
    return envelope.titles or [_title_of(envelope.pages[-1])]


def write_package_dir(
    envelope: PageTransferEnvelope, target: Path, *, overwrite: bool = False
) -> dict:
    """Write an envelope as a page package directory (``packages.json`` + files).

    The layout is the one ``WtPage.dump`` writes: slot files
    ``<Namespace>/<name>.slot_<slot>.<content model>``, the binary of a File page
    at ``<Namespace>/<name>``, and one ``packages.json`` (a ``PagePackageBundle``)
    that lists them by URL path, without inline content. ``transfer.json`` holds
    the requested titles, the dependencies and the origin, which
    :func:`read_package_dir` uses. Refuses to replace an existing file unless
    ``overwrite`` is true, and checks that before writing anything. Returns the
    relative paths written; never an absolute path.
    """
    layout, package_pages = _package_layout(envelope)
    target.mkdir(parents=True, exist_ok=True)

    requested = _requested_titles(envelope)[0]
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
    transfer = {
        "format": TRANSFER_FORMAT,
        "version": 1,
        "titles": _requested_titles(envelope),
        "dependencies": [d.dict(exclude_none=True) for d in envelope.dependencies],
        "dependencies_complete": envelope.dependencies_complete,
        "source": envelope.source.dict(),
    }
    written = [
        (Path(PACKAGES_FILE), "packages", b""),
        (
            Path(TRANSFER_FILE),
            "transfer",
            json.dumps(transfer, indent=4, ensure_ascii=False).encode("utf-8"),
        ),
        *layout,
    ]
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
    titles: list[str],
    dir_name: str,
    include_files: bool = False,
    include_categories: bool = False,
    category_depth: int = DEFAULT_CATEGORY_DEPTH,
    include_properties: bool = False,
    include_templates: bool = False,
    max_dependencies: int = 200,
    overwrite: bool = False,
) -> dict:
    """Save pages and their files as a page package in the files directory.

    ``titles`` is a list of full page titles. ``dir_name`` is a bare directory
    name (no path) inside the operator-configured files directory; it is
    created when missing. It gets a ``packages.json``, a ``transfer.json`` and
    one file per slot, in the layout of a page package that the osw page
    package tools read. Dependencies are collected as in export_page:
    include_categories, include_properties and include_templates add those
    pages, include_files adds the files that the collected pages refer to.
    Existing files are only replaced when ``overwrite`` is true. The size limit
    OSW_MAX_FILE_BYTES applies; over it use `osw page save-package` on the
    command line. Writes nothing to the wiki. Load the directory into a wiki
    with load_page_package. Returns the titles, the directory name and the
    relative file names, never a path.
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
        titles,
        include_categories=include_categories,
        category_depth=category_depth,
        include_properties=include_properties,
        include_templates=include_templates,
        include_files=include_files,
        max_dependencies=max_dependencies,
        cap=ctx.settings.max_file_bytes,
    )
    try:
        result = write_package_dir(envelope, target, overwrite=overwrite)
    except OSError as exc:
        raise _access_error("write", dir_name, exc) from None
    return {
        "titles": info["titles"],
        "dir_name": dir_name,
        "files": result["files"],
        "pages": [_title_of(p) for p in envelope.pages],
        "dependencies": [d.dict() for d in envelope.dependencies],
        "dependencies_complete": envelope.dependencies_complete,
        "hint": info["hint"],
    }


# -- load a page package directory ------------------------------------------
def _content_model_of_file(rel: str, slot: str) -> Optional[str]:
    """The content model of a slot file: the inverse of ``slot_file_name``.

    The suffix is the content model, except that ``lua`` stands for Scribunto.
    Without a suffix the default model of the slot is used.
    """
    suffix = Path(rel).suffix[1:]
    if not suffix:
        return SLOTS.get(slot, {}).get("content_model")
    return "Scribunto" if suffix == "lua" else suffix


def _read_inside(root: Path, rel: str) -> bytes:
    """The bytes of the file ``rel`` below ``root``.

    Raises ``InvalidInput`` naming ``rel`` when it points outside ``root`` or
    does not exist; a path is never part of the message.
    """
    resolved = root.resolve()
    candidate = (resolved / rel).resolve()
    if resolved != candidate and resolved not in candidate.parents:
        raise errors.InvalidInput(f"'{rel}' points outside the package directory.")
    try:
        return candidate.read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        raise errors.InvalidInput(
            f"The package lists '{rel}', which does not exist in the directory."
        ) from None


def _load_json_file(root: Path, rel: str, what: str) -> Any:
    try:
        return json.loads(_read_inside(root, rel).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise errors.InvalidInput(f"'{rel}' ({what}) is not valid JSON: {exc}") from exc


def read_package_dir(source: Path) -> PageTransferEnvelope:
    """Read a page package directory into a transfer envelope.

    The inverse of :func:`write_package_dir`: reads ``packages.json``, the slot
    files and the binaries it lists, in file order, and computes the digest of
    each binary. With a ``transfer.json`` the requested titles, dependencies and
    origin are taken from it. Without one (a plain page package) every page is a
    requested page, the origin domain is the host of the package ``baseURL`` and
    there are no revision ids. Raises ``InvalidInput`` naming the relative path
    for a file that is missing, unreadable as JSON or outside the directory.
    """
    bundle_data = _load_json_file(source, PACKAGES_FILE, "package list")
    try:
        bundle = PagePackageBundle.parse_obj(bundle_data)
    except PydanticValidationError as exc:
        raise errors.InvalidInput(
            f"'{PACKAGES_FILE}' does not validate: {exc}"
        ) from exc

    pages: list[PagePackagePage] = []
    base_url = ""
    for package in bundle.packages.values():
        base_url = base_url or package.baseURL or ""
        for entry in package.pages:
            title = _title_of(entry)
            slot_paths: dict[str, str] = {}
            if entry.urlPath:
                slot_paths["main"] = urllib.parse.unquote(entry.urlPath)
            for slot, value in entry.slots.items():
                if not value.urlPath:
                    raise errors.InvalidInput(
                        f"Slot '{slot}' of '{title}' has no urlPath in '{PACKAGES_FILE}'."
                    )
                slot_paths[slot] = urllib.parse.unquote(value.urlPath)
            slots: dict[str, PagePackagePageSlot] = {}
            for slot, rel in slot_paths.items():
                model = _content_model_of_file(rel, slot)
                if model == "json":
                    content: Any = _load_json_file(source, rel, f"slot '{slot}'")
                else:
                    try:
                        content = _read_inside(source, rel).decode("utf-8")
                    except UnicodeDecodeError:
                        raise errors.InvalidInput(
                            f"'{rel}' (slot '{slot}') is not UTF-8 text."
                        ) from None
                slots[slot] = PagePackagePageSlot(content=content, content_model=model)
            page = PagePackagePage(
                name=entry.name, namespace=entry.namespace, slots=slots
            )
            if entry.fileURLPath:
                raw = _read_inside(source, entry.fileURLPath)
                page.file_content_base64 = base64.b64encode(raw).decode("ascii")
                page.file_sha256 = _sha256(raw)
            pages.append(page)

    transfer_file = source / TRANSFER_FILE
    if transfer_file.is_file():
        transfer = _load_json_file(source, TRANSFER_FILE, "transfer data")
        if (
            not isinstance(transfer, dict)
            or transfer.get("format") != TRANSFER_FORMAT
            or transfer.get("version") != 1
        ):
            raise errors.InvalidInput(
                f"'{TRANSFER_FILE}' is not in the format {TRANSFER_FORMAT!r} version 1."
            )
        try:
            return PageTransferEnvelope(
                source=PageTransferSource.parse_obj(transfer.get("source")),
                pages=pages,
                titles=transfer.get("titles") or None,
                dependencies=[
                    PageTransferDependency.parse_obj(d)
                    for d in transfer.get("dependencies", [])
                ],
                dependencies_complete=transfer.get("dependencies_complete", True),
            )
        except PydanticValidationError as exc:
            raise errors.InvalidInput(
                f"'{TRANSFER_FILE}' does not validate: {exc}"
            ) from exc
    domain = urllib.parse.urlparse(base_url).netloc
    return PageTransferEnvelope(
        source=PageTransferSource(
            domain=domain, url=base_url, revision_ids={}, exported_at=_now()
        ),
        pages=pages,
        titles=[_title_of(p) for p in pages],
    )


@operation(
    group="page",
    surfaces=frozenset({"mcp"}),
    available=lambda s: s.files_dir is not None,
    writes=True,
    destructive_hint=False,
    idempotent_hint=True,
)
def load_page_package(
    ctx: Context,
    dir_name: str,
    overwrite: bool = False,
    dry_run: bool = True,
) -> dict:
    """Write a page package directory from the files directory to this instance.

    ``dir_name`` is a bare directory name (no path) inside the
    operator-configured files directory, for example one made by
    save_page_package. Reads ``packages.json``, the slot files and the binaries
    that it lists. ``dry_run`` defaults to true: nothing is written, the result
    tells what would happen; repeat with dry_run=false. The result and the rules
    are those of import_page: the requested pages are skipped when they exist
    and overwrite is false, dependency pages are never overwritten, a file is
    uploaded before the slots of its page, and there is no rollback. In a
    directory without ``transfer.json`` (a plain page package) every page is a
    requested page. A missing file or a name that points outside the directory
    is an error before anything is written. Every written page is recorded in
    the ledger.
    """
    root = _files_root(ctx.settings)
    source = resolve_bare_name(root, dir_name)
    try:
        if not source.is_dir():
            raise errors.NotFound(f"'{dir_name}' is not a directory.")
        envelope = read_package_dir(source)
    except OSError as exc:
        raise _access_error("read", dir_name, exc) from None
    return apply_envelope(
        ctx,
        envelope,
        overwrite=overwrite,
        dry_run=dry_run,
        tool="load_page_package",
    )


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


def _without_copied_from(slot: str, content: Any) -> Any:
    """The content of a slot for a comparison: jsondata without ``copied_from``."""
    return _strip_copied_from(content) if slot == "jsondata" else content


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
    requested = set(_requested_titles(envelope))

    results: list[dict] = []
    status: dict[str, str] = {}
    warnings: list[str] = []
    declared: Optional[bool] = None
    copied_at = _now()

    for package_page in envelope.pages:
        title = _title_of(package_page)
        role = (
            "page"
            if title in requested
            else "dependency"
            if title in included
            else "file"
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
            differs = (
                target.diff_slots(
                    {name: slot.content for name, slot in package_page.slots.items()},
                    normalize=_without_copied_from,
                )
                if existed
                else list(package_page.slots)
            )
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
                url = (
                    _page_url(envelope.source.domain, title)
                    if envelope.source.domain
                    else None
                )
                revision = envelope.source.revision_ids.get(title)
                if url is None:
                    summary = f"{SUMMARY_PREFIX} loaded from a page package directory"
                else:
                    summary = f"{SUMMARY_PREFIX} copied from {url}"
                    if revision is not None:
                        summary += f" revision {revision}"
                if file_differs:
                    _upload(site, title, binaries[title], summary)
                    uploaded = True
                if declared is None:
                    declared = _copied_from_declared(site, warnings)
                contents: dict[str, Any] = {}
                for name, slot in package_page.slots.items():
                    content = slot.content
                    if (
                        name == "jsondata"
                        and declared
                        and url is not None
                        and isinstance(content, dict)
                    ):
                        content = copy.deepcopy(content)
                        origin = {"url": url, "revision_id": revision}
                        if revision is None:
                            del origin["revision_id"]
                        content[COPIED_FROM_KEY] = {**origin, "copied_at": copied_at}
                    contents[name] = content
                target.write_slots(
                    contents,
                    summary,
                    content_models={
                        name: slot.content_model
                        for name, slot in package_page.slots.items()
                    },
                )
                _record(ctx, tool, title, existed, package_page)
                if role == "dependency":
                    status[title] = "created"
                continue
        except Exception as exc:
            entry["action"] = "failed"
            entry["error"] = str(exc)
            if isinstance(exc, SlotsIgnoredError) and exc.written:
                # the wiki saved the page without the ignored slots
                _record(ctx, tool, title, existed, package_page, slots=exc.written)
            elif uploaded:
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
    requested pages and their files are skipped when they exist and overwrite
    is false; dependency pages are never overwritten and are reported as created,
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
