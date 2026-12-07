"""Validation of a bare file name against a root directory.

Shared by every operation that lets a caller name a file inside one fixed
directory without ever passing a path. Errors never contain an absolute path.
"""

from __future__ import annotations

from pathlib import Path

from osw.service import errors

_FORBIDDEN_CHARS = frozenset('/\\:*?"<>|')
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def resolve_bare_name(root: Path, file_name: str) -> Path:
    """Resolve a bare ``file_name`` to a path directly inside ``root``.

    The same checks run on every platform, so a name that is unsafe on
    Windows is refused on Linux too. Raises :class:`errors.InvalidInput` for a
    name that is not a plain file name and :class:`errors.FileAccessError`
    when the file system cannot resolve it. The file itself need not exist.
    """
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
            kind = exc.strerror or type(exc).__name__
            raise errors.FileAccessError(
                f"Could not resolve '{file_name}': {kind}."
            ) from None
        raise errors.InvalidInput(f"{shown} cannot be resolved.") from None
    if candidate_parent != root_resolved:
        raise errors.InvalidInput(
            f"{shown} does not resolve to a file directly inside the "
            "directory."
        )
    return candidate
