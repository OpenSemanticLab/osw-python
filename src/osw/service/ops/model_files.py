"""List the files of the generated model directory.

The directory holds the generated pydantic model (``entity.py``) and the JSON
schemas fetched for it. This operation only names the files; the content is
read through the ``osw-model://`` resources of the MCP server.

Results never contain the directory path.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from osw import core
from osw.service import errors
from osw.service.context import Context
from osw.service.registry import operation


def model_dir() -> Path:
    """Return the directory of the generated model and the fetched schemas.

    Uses :func:`osw.core.get_model_dir_path`, the directory the schemas are
    written to, so the listing always matches what the code generator wrote.
    ``osw.core`` is already imported by the other operations, so this adds no
    import cost.
    """
    return Path(core.get_model_dir_path())


@operation(
    group="model",
    surfaces=frozenset({"mcp"}),
    read_only_hint=True,
    idempotent_hint=True,
)
def list_model_files(ctx: Context) -> dict:
    """List the files of the generated OSW model of this server process.

    These are the generated pydantic model module (entity.py) and the JSON
    schemas that were fetched for it, one file per schema. Read a file with
    the resource whose uri is returned for it (osw-model://<file name>). The
    content is the copy held by the server process, so in Docker it is the
    copy inside the container. Returns the file names, their sizes in bytes
    and their uris, sorted by name, never a path. Only regular files are
    listed.
    """
    directory = model_dir()
    files = []
    try:
        for entry in directory.iterdir():
            if entry.suffix != ".pyc" and entry.is_file():
                files.append(
                    {
                        "name": entry.name,
                        "size": entry.stat().st_size,
                        "uri": "osw-model://" + quote(entry.name, safe=""),
                    }
                )
    except OSError as exc:
        kind = exc.strerror or type(exc).__name__
        raise errors.FileAccessError(
            f"Could not list the model files: {kind}."
        ) from None
    files.sort(key=lambda f: f["name"])
    return {"files": files, "count": len(files)}
