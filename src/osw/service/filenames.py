"""File names for wiki file transfer, shared by the CLI and the mcp tools.

Kept free of heavy imports so the service and CLI layers can use it without
loading :mod:`osw.express`. It covers both directions:

- download: :class:`FilenameMode` and :func:`build_target_fn` build the local
  file name from the OSW-ID name and the name stored on the file page
- upload: :func:`parse_upload_file_name` reads a local file name and
  :func:`plan_upload` decides which page it goes to and which name is stored
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Union

from osw.service import errors
from osw.utils.wiki import OSW_ID_PATTERN, get_uuid, title_from_full_title

_logger = logging.getLogger(__name__)


class FilenameMode(Enum):
    """Options for the file name a download is saved under"""

    osw_id = "osw_id"
    """The OSW-ID and the suffixes, as the file is named on the wiki, e.g.,
    'OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt'"""
    name = "name"
    """The original file name and the suffixes, e.g., 'My_textfile.txt'"""
    name_and_osw_id = "name_and_osw_id"
    """Both, separated by an underscore, e.g.,
    'My_textfile_OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt'"""


def coerce_filename_mode(mode: Union[FilenameMode, str]) -> FilenameMode:
    """Returns the FilenameMode for its value, raising InvalidInput for another"""
    try:
        return FilenameMode(mode)
    except ValueError:
        raise errors.InvalidInput(
            f"Unknown filename_mode '{mode}'. Use one of: "
            f"{', '.join(m.value for m in FilenameMode)}."
        ) from None


def build_target_fn(
    mode: Union[FilenameMode, str], osw_id_fn: str, name: Optional[str]
) -> str:
    """Builds the file name a download is saved under

    Parameters
    ----------
    mode
        which of the forms listed in FilenameMode to build
    osw_id_fn
        the name of the file on the wiki, the OSW-ID and the suffixes, e.g.,
        'OSW02a0e8a917594129b3b8f2f48e2c3f7f.drawio.png'
    name
        the original file name, stored in the JSON data of the file page. The
        OSW-ID form is used if it is empty, since the other forms have nothing to
        build on then.

    Returns
    -------
        the file name, without a directory
    """
    mode = FilenameMode(mode)
    if mode == FilenameMode.osw_id:
        return osw_id_fn
    if not name:
        _logger.warning(
            f"No name is stored for '{osw_id_fn}', falling back to the OSW-ID as "
            f"the file name."
        )
        return osw_id_fn
    # the OSW-ID itself carries no dot, so every dot in osw_id_fn opens a suffix
    suffixes = "".join(Path(osw_id_fn).suffixes)
    osw_id = osw_id_fn[: len(osw_id_fn) - len(suffixes)]
    stem = Path(name).name
    if suffixes and stem.endswith(suffixes):
        # the name is stored without the suffixes, but does not have to be
        stem = stem[: -len(suffixes)]
    if mode == FilenameMode.name:
        return f"{stem}{suffixes}"
    return f"{stem}_{osw_id}{suffixes}"


@dataclass(frozen=True)
class ParsedFileName:
    """A local file name split into its parts"""

    osw_id_fn: str
    """The OSW-ID and the suffixes, which is the title of the file page"""
    name: Optional[str]
    """The part before the OSW-ID, None if the file name starts with the OSW-ID"""


def _is_osw_id_fn(text: str) -> bool:
    # the pattern accepts a bare uuid, but an OSW-ID is only one with its prefix
    return text.startswith("OSW") and OSW_ID_PATTERN.match(text) is not None


def parse_upload_file_name(file_name: str) -> Optional[ParsedFileName]:
    """Reads a local file name as '<name>_<OSW-ID><suffixes>' or
    '<OSW-ID><suffixes>'

    Returns None if the file name carries no OSW-ID. The OSW-ID is recognized
    by :data:`osw.utils.wiki.OSW_ID_PATTERN`.
    """
    if _is_osw_id_fn(file_name):
        return ParsedFileName(osw_id_fn=file_name, name=None)
    for index, char in enumerate(file_name):
        if char == "_" and index > 0 and _is_osw_id_fn(file_name[index + 1 :]):
            return ParsedFileName(
                osw_id_fn=file_name[index + 1 :], name=file_name[:index]
            )
    return None


@dataclass
class UploadPlan:
    """How to build the file controller for an upload"""

    controller_kwargs: Dict[str, Any] = field(default_factory=dict)
    """Keyword arguments for the file controller, besides the session"""
    upload_name: Optional[str] = None
    """The name the upload is made under, None for the local file name"""


def plan_upload(
    file_name: str,
    title: Optional[str],
    name: Optional[str],
    page_exists: Callable[[str], bool],
    stored_name: Optional[Callable[[str], Optional[str]]] = None,
) -> UploadPlan:
    """Decides the target page and the stored name of an upload

    Parameters
    ----------
    file_name
        the local file name, without a directory
    title
        an explicit full title of the target page, which wins over the file name
    name
        an explicit name, which wins over the file name
    page_exists
        takes a full page title and tells whether the page exists. Only called
        for a file name that is an OSW-ID alone, and with an explicit title
        only if that title is the file name.
    stored_name
        takes a full page title and returns the name stored on that page, None
        if there is none. Only called for an existing page and a file name that
        is an OSW-ID alone, which carries no name: the upload then keeps the
        stored name instead of storing the OSW-ID as the name.

    Returns
    -------
        the plan, see UploadPlan
    """
    parsed = parse_upload_file_name(file_name)
    if parsed is None:
        if title:
            return UploadPlan(
                {"title": title_from_full_title(title), "namespace": "File"}, name
            )
        return UploadPlan({}, name)
    page_title = title_from_full_title(title) if title else parsed.osw_id_fn
    kwargs: Dict[str, Any] = {"title": page_title, "namespace": "File"}
    if parsed.name is not None:
        if not title:
            # name and OSW-ID: the page is the one the OSW-ID names
            kwargs["uuid"] = get_uuid(parsed.osw_id_fn)
        if name is not None:
            return UploadPlan(kwargs, name)
        kwargs["name"] = parsed.name
        # upload as '<name><suffixes>', so the default label holds no OSW-ID
        return UploadPlan(
            kwargs, build_target_fn(FilenameMode.name, parsed.osw_id_fn, parsed.name)
        )
    # OSW-ID alone
    if title and page_title != parsed.osw_id_fn:
        return UploadPlan(kwargs, name)
    full_title = f"File:{parsed.osw_id_fn}"
    if not page_exists(full_title):
        if not title:
            # no page yet: create it with that OSW-ID. The name is the local
            # file name unless one is given.
            kwargs["uuid"] = get_uuid(parsed.osw_id_fn)
        return UploadPlan(kwargs, name)
    kept = stored_name(full_title) if name is None and stored_name else None
    if not kept:
        return UploadPlan(kwargs, name)
    # the existing page of that OSW-ID keeps its name. The upload name only
    # fills in a label the page does not have yet.
    kwargs["name"] = kept
    return UploadPlan(
        kwargs, build_target_fn(FilenameMode.name, parsed.osw_id_fn, kept)
    )
