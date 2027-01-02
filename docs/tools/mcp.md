# MCP server

`osw[mcp]` ships an [MCP](https://modelcontextprotocol.io) server that exposes a
live OpenSemanticLab instance to MCP clients such as Claude Code. It wraps
`OswExpress` and provides tools to search (semantic / SPARQL / page titles /
page content),
introspect category schemas, read entities and every page slot, create/update
and delete entities, and read and write file pages, as text or as binary content. The transport is
stdio; SSE and HTTP are not supported.

A registered server runs the `osw-mcp` console script, and there are two ways to
reach it: let `uvx` fetch it for each server, or install `osw[mcp]` once and
register the command directly. See
[Which command to register for the MCP server](#which-command-to-register-for-the-mcp-server).

**No host paths:** no MCP tool takes or returns a local path. File content
moves as MCP resources and tool parameters, and the server touches its own disk
only inside a directory the operator configures with `OSW_FILES_DIR`, by bare
file name. See [Files](#files). Everything that needs an arbitrary path lives in
the CLI (`osw file download`, `osw file upload`, `osw ledger path`).

**One server per instance:** each server process is pinned to exactly one OSL
instance for its whole lifetime; there is no tool to switch at runtime.
`OSW_DOMAIN` must be set, either in the server entry's `env` block or in the
`.env` file that entry names. Without it the server refuses to start rather than
register tools that would all fail.

`osw-mcp` also answers two flags from a shell, for checking an install rather
than for an MCP client to pass: `-h` / `--help` prints usage and exits, and
`-V` / `--version` prints one line with the osw version, the location of the
osw package and the Python version, then exits. Neither one starts the server
or needs an instance or credentials. Any other argument, including a
shortened form of these two flags, is rejected with a usage error.

## Quick install

For Claude Code, one command registers the server. Replace the domain and the
credential file path with your own:

```bash
claude mcp add osw-dev \
  -e OSW_DOMAIN=wiki-dev.open-semantic-lab.org \
  -e OSW_CRED_FILEPATH=/abs/path/to/accounts.pwd.yaml \
  -- uvx --from "osw[mcp]" osw-mcp
```

Notes:

- `osw-dev` is the server name and becomes the tool prefix, so every call site
  reads `mcp__osw-dev__get_entity`. Pick one name per instance, e.g. `osw-prod`.
- `osw-mcp` is the program `uvx` runs. It is the console script this package
  installs, so it does not change.
- On Windows, write the path with forward slashes.
- The default scope is `local`: this project, your machine only. Use `-s user`
  for every project, or `-s project` to write a shared `.mcp.json`.
- List what is registered with `claude mcp list`.

### Which command to register for the MCP server

- **To pin the `osw` version per server, register the `uvx` command**, as in the
  example above and in every other example on this page. The package
  specification is part of the entry, so one server can name a version or a
  checkout that the others do not use. `uvx` needs no install of its own. The
  cost is that changing the version means editing every entry that should
  change. Note that `uvx` reuses an installed `osw` tool whenever that
  installation satisfies the specification, so an unpinned `osw[mcp]` runs the
  installed version if there is one. Write an explicit version, for example
  `osw[mcp]==2.6.2`, when a server must be independent of it.

- **To let all servers share one `osw` version, register the installed
  `osw-mcp` command.** Install `osw[mcp]` as a uv tool ([Setup](index.md#setup)),
  then register that command in place of the whole `uvx --from ...` invocation:

    ```bash
    claude mcp add osw-dev \
      -e OSW_DOMAIN=wiki-dev.open-semantic-lab.org \
      -e OSW_CRED_FILEPATH=/abs/path/to/accounts.pwd.yaml \
      -- osw-mcp
    ```

    In JSON that entry is `"command": "osw-mcp"` with an empty `args` array.
    `uv tool upgrade osw` then changes the version for every server at once. The
    cost is that `osw-mcp` has to be on the PATH of the client, and that no
    server can keep an older version.

Everything else about an entry, `env` included, is the same either way.

## Registering a server

A server entry can carry its settings in two ways:

- **Directly in the entry's `env` block.** Every variable from the
  [reference table](configuration.md#variable-reference) can be set there, so
  no `.env` file is needed at all.
- **In a `.env` file**, named by `OSW_ENV_FILE` in the `env` block. Useful when
  several tools share one settings file, or when the client config is committed
  and the settings file is not.

Prefer the `env` block naming `OSW_CRED_FILEPATH` and `OSW_DOMAIN`, so the
destination instance is visible in the entry itself. Never put `OSW_PASSWORD`
in a committed `.mcp.json`.

```json
{
  "mcpServers": {
    "osw": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "osw[mcp]", "osw-mcp"],
      "env": {
        "OSW_CRED_FILEPATH": "/abs/path/to/accounts.pwd.yaml",
        "OSW_DOMAIN": "wiki-dev.open-semantic-lab.org"
      }
    }
  }
}
```

At startup the server checks that the credential file has an entry matching
`OSW_DOMAIN`. If it does not, the server stops and names the iris the file does
contain, never their secrets.

Registering the same entry from a shell is easiest with `add-json`, which takes
it verbatim. Note that a Windows path needs forward slashes or doubled
backslashes to be valid JSON:

```bash
claude mcp add-json osw '{"type":"stdio","command":"uvx","args":["--from","osw[mcp]","osw-mcp"],"env":{"OSW_CRED_FILEPATH":"/abs/path/to/accounts.pwd.yaml","OSW_DOMAIN":"wiki-dev.open-semantic-lab.org"}}'
```

## More than one instance

Register one server per instance, each pinned to a single `OSW_DOMAIN`. The two
entries below show both styles side by side: `osw-dev` puts everything in a
`.env` file, `osw-prod` names the credential file and the domain directly. One
credential file can serve any number of servers, since it is keyed by iri.

```json
{
  "mcpServers": {
    "osw-dev": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "osw[mcp]", "osw-mcp"],
      "env": { "OSW_ENV_FILE": "/abs/path/to/dev.env" }
    },
    "osw-prod": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "osw[mcp]", "osw-mcp"],
      "env": {
        "OSW_CRED_FILEPATH": "/abs/path/to/accounts.pwd.yaml",
        "OSW_DOMAIN": "wiki.open-semantic-lab.org",
        "OSW_READ_ONLY": "true"
      }
    }
  }
}
```

`dev.env` has to pin the instance itself, since the server will not infer one:

```dotenv
OSW_DOMAIN=wiki-dev.open-semantic-lab.org
OSW_CRED_FILEPATH=/abs/path/to/accounts.pwd.yaml
```

The instance is then part of the tool name at every call site
(`mcp__osw-prod__get_entity`), so the destination is visible in the permission
prompt, read-only is settable per instance, and permissions can differ per
instance:

```json
{
  "permissions": {
    "allow": ["mcp__osw-dev"],
    "ask": ["mcp__osw-prod"]
  }
}
```

## Files

The server moves file content in four ways and also serves the generated model files. None of them accepts or returns a
host path.

- **Resource `osw-file://{title}`** returns the bytes of a wiki file. `title` is
  a full `File:` page title, percent-encoded, for example `File:A/B.png` is read
  as `osw-file://File%3AA%2FB.png`. A file larger than `OSW_MAX_FILE_BYTES` is
  refused with an error that names the variable. A missing file is reported as an
  invalid-params error.
- **Resource `osw-ledger://current`** returns the provenance ledger of the pinned
  instance as JSON (its domain and its entries). It does not include the path of
  the ledger file.
- **Resource `osw-model://entity`** returns the Python source of the generated
  pydantic model module `osw.model.entity` of the server process, as
  `text/x-python`. It is read from disk at call time, so it reflects a
  regeneration by `create_or_update_entity`, `export_entity_jsonld` or
  `fetch_schema`. When the server runs in Docker, this is the module inside the
  container. A source longer than `OSW_MAX_CHARS` characters is refused with an
  error that names the variable and the size; it is never truncated. The error
  and the content do not include the path of the module file.
- **Tool `list_model_files` and resource `osw-model://{file_name}`** give
  access to the other files in the directory of the generated model: the JSON
  schemas that were fetched for it (`<schema name>.json`) and `entity.py`.
  `list_model_files` returns the name, the size in bytes and the resource uri of
  each regular file, sorted by name. Subdirectories and compiled
  files are not listed. The resource returns the text of one file as
  `text/plain`; `file_name` is a bare name, percent-encoded. The content is the
  copy held by the server process, so in Docker it is the copy inside the
  container. A name with a path separator or another unsafe character is
  refused, a missing file is reported as an invalid-params error, and a file
  longer than `OSW_MAX_CHARS` characters is refused with an error that names the
  variable; it is never truncated. Neither the results nor the errors include a
  path. `osw-model://entity` stays available and returns the same source as
  `osw-model://entity.py`.
- **`upload_file_content`** uploads base64 content to a file page. Use it for
  binary content the client already holds. For text, use `write_file_text`. The
  decoded size is limited by `OSW_MAX_FILE_BYTES`.
- **`download_file_to_dir` and `upload_file_from_dir`** move a file between the
  wiki and one directory on the host that runs the server. They are registered
  only when the operator sets `OSW_FILES_DIR`. The caller passes a bare file
  name such as `report.pdf`; a name with a path separator, `..`, a drive prefix,
  a Windows reserved device name or other unsafe characters is rejected on every
  platform, and so is a name that resolves outside the directory (for example
  through a symbolic link). Results contain the title, the file name and the
  size, never a path. `download_file_to_dir` refuses to replace an existing file
  unless `overwrite=true`, and it stays available in read-only mode because it
  writes nothing to the wiki. `upload_file_from_dir` is a wiki write.
- **Existing pages (`upload_file_content`, `upload_file_from_dir`,
  `write_file_text`):** the tools take `overwrite` and `overwrite_meta`. Both
  default to false when you do not give them. The page keeps its uuid, and
  every check runs before any byte is sent. A refusal leaves the file and the
  entity unchanged.
  - The page does not exist: the file is stored and a new entity is written,
    whatever the two flags are. Its uuid is read from the title when the title
    is an OSW-ID, otherwise it is generated. The label defaults to the file
    name with its suffix, for example `photo.png`.
  - The page exists and `overwrite` is not given or false: the upload is
    refused with an error that says to use `overwrite=true`. Before this
    change, `overwrite=false` still replaced the file bytes, so it no longer
    does that.
  - The page exists, `overwrite` is not given or false, and
    `overwrite_meta=true`: refused as a contradiction. The error names both
    flags.
  - The page exists, `overwrite=true`, and `overwrite_meta` is not given or
    false: the file is stored and the stored name and label are kept, as long
    as the name matches and no given label differs from the stored one.
  - The same, but the name differs or a given label differs: refused, and the
    error names the stored and the new values and suggests
    `overwrite_meta=true`. A label that is not given does not count as a
    different label; see Labels below.
  - The page exists, `overwrite=true` and `overwrite_meta=true`: the file is
    stored and the name and label are replaced. The uuid stays the stored one.
  - On an existing page, a file suffix that differs from the suffix of the page
    title, for example a `.png` file for the page `File:OSWabc.bmp`, is refused
    whatever `overwrite_meta` says. The comparison ignores case, so `.BMP`
    matches `.bmp`. A new page is not checked.
  - **Labels:** `upload_file_content`, `upload_file_from_dir` and
    `write_file_text` take `labels`, a list of objects with `text` and `lang`.
    `lang` defaults to `en` and the list can hold one entry per language. The
    wiki label model supports `en` and `de`. An empty text, another language
    or the same language twice is refused with a `ValidationError`. `labels`
    replaces the default label (the file name with its suffix) and counts as the new label in
    the rules above, so without `overwrite_meta=true` a label that differs from
    the stored one is refused before anything is uploaded.
    Without `overwrite_meta=true` and with no label given, the stored label is kept
    and never causes a refusal. When the page has no label, or only the
    placeholder "Unnamed file", the file name is used as the label.
  Errors and results never contain a path.

  `download_file_to_dir` names the local file with `filename_mode`, unless you
  pass `file_name`, which always wins. The modes are `name_and_osw_id` (the
  default, for example `My_textfile_OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt`),
  `name` (`My_textfile.txt`) and `osw_id`
  (`OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt`). The name is the one stored on the
  file page. A page without a stored name is saved under the `osw_id` form.

  `upload_file_from_dir` reads the file name to find the target page. A name of
  the form `<name>_<OSW-ID><suffixes>` goes to the page of that OSW-ID and
  uses the PascalCase of `<name><suffixes>` as the name of a new page, for
  example `MyTextfileTxt`. The default label is `<name><suffixes>`, for example
  `My_textfile.txt`. A name of the form
  `<OSW-ID><suffixes>` goes to the page of that OSW-ID. A missing page is
  created with the PascalCase file name as its name. An existing page keeps its stored
  name and label, so a file downloaded with `filename_mode=osw_id` uploads back
  with `overwrite=true` alone. Any other name creates a new page with a new
  OSW-ID. The parameters `title` and `name` override what the file name gives.

  `name` is the machine-readable name and is stored exactly as given. It never
  sets the suffix: a new page takes the suffix from the file name or the given
  title, an existing page from its title. Without `name` a new page stores the
  PascalCase file name with its suffix, for example `ReUse Mainpage.png` is
  stored as `ReuseMainpagePng`. An existing page keeps its stored name, with one
  exception: with `overwrite_meta=true`, no `name` and a real file name (the
  file name in `upload_file_from_dir`, the `<name>` part of
  `<name>_<OSW-ID><suffixes>`, or the file name of a non-OSW-ID `title`) the
  name is replaced by the PascalCase of that file name with its suffix. An
  OSW-ID alone as file name or title carries no name, so the stored name stays,
  also with `overwrite_meta=true`.

  One uuid belongs to one page. A new title whose OSW-ID is already held
  by another page (any namespace) is refused before anything is uploaded. A given label
  has a suffix only if its last dot segment has 1 to 10 letters or digits and at
  least one letter. That suffix must match the
  file suffix (new page) or the page title suffix (existing page), ignoring
  case. `Foto`, `Version 2.1`, `Dr. Smith`, `Fig. 3 overview` and `e.g. sample` have no
  suffix and are accepted.

```json
"env": {
  "OSW_DOMAIN": "wiki-dev.open-semantic-lab.org",
  "OSW_FILES_DIR": "/abs/path/to/osw-files"
}
```

> **Warning:** use a dedicated directory that holds only files you are willing
> to transfer. A client can upload any file in `OSW_FILES_DIR` to the wiki, and
> can overwrite files in it when it passes `overwrite=true`.

**Docker:** the server sees only the container's filesystem. With the osw
image, set `OSW_FILES_DIR=/data/files`. The image creates `files/` in the host
folder mounted at `/data`, so no extra mount is needed (see
[Docker](docker.md#host-folder)). With another image, mount a host folder and
point `OSW_FILES_DIR` at the mount path inside the container. The folder must
exist when the server starts, or the server refuses to start.

**Size limit:** `OSW_MAX_FILE_BYTES` defaults to 10000000 bytes. This default has
not been tested against the message size limits of MCP clients, so lower or raise
it to match yours. The limit does not apply to the two `files_dir` tools, which
stream in chunks and are meant for large files.

**Roots:** the server does not use the MCP Roots feature. The 2026-07-28 version
of the specification deprecates it and recommends passing files through tool
parameters, resource URIs or server configuration instead, which is what the
resources and `OSW_FILES_DIR` do.

## Notes and caveats

- `status` reports the active instance and connection state, never the password.
- **Safe deletes:** the server records every entity it creates or modifies in a
  local provenance ledger. It deletes those without extra prompting, but refuses
  to delete anything it did not create unless the caller passes
  `confirm_external_delete=true`.

## Design notes

Why the MCP server is shaped the way it is, and how that differs from the CLI:

- **No host paths on the MCP surface.** MCP does not imply a shared host: a
  server can be containerised or remote, so a path argument is either
  meaningless or a way to reach a filesystem nobody granted access to. File
  content therefore moves as resources and tool parameters. The only disk access
  is the directory the operator configures with `OSW_FILES_DIR`, addressed by
  bare file name, so the operator decides what the server can reach. A CLI runs
  where the command was typed, under that user's own permissions, and an agent
  calling it goes through whatever command permissions already apply.
- **One instance per server process.** Which instance a tool call reaches has to
  be readable from the configuration rather than inferred, so the server never
  picks one for you, not even when the credential file holds exactly one iri.
- **stdio only.** SSE is deprecated upstream, and HTTP would need a
  per-connection auth model this server does not have: it holds one set of wiki
  credentials, which every client would share.
- **Compact tool results.** Every tool result goes into the calling model's
  context. The server serializes a result as JSON without indentation and
  leaves out what the model does not need: arguments of the call that the
  result would repeat (e.g. `title` in `get_entity`), fields that repeat other
  fields (e.g. `declared_unused` in `get_field_usage`, `titles` and `urls` in
  `create_or_update_entity`, and `titles` in `search_ask` with printouts), and
  default values (`truncated` when false, `count` when it equals the number of
  returned items, `changed: true` in `set_slot`). `truncated: true`,
  `exists: false`, `skipped`, error payloads and the `status` result always
  stay. The server instructions and the tool descriptions state these rules.
  The CLI returns the complete result, also with `--json`, so the op functions
  keep every field and only the MCP layer (`src/osw/mcp/compact.py`) drops
  them.
- **`mcp` is an extra, not a base dependency.** The SDK pulls in a server stack
  (starlette, uvicorn, sse-starlette) that nothing in the Python API or the CLI
  needs, so only users who actually run the server pay for it.

## Notes for developers

To try an unreleased branch against a real client, run it from the checkout. The
same two options apply as above.

Point `uvx` at the checkout instead of at PyPI. Everything else about the
registration stays the same:

```bash
uvx --reinstall --from "/abs/path/to/osw-python[mcp]" osw-mcp
```

`--reinstall` is what makes `uvx` use your latest edits, since it caches the
wheel it builds. In a JSON `args` array, a Windows path needs forward slashes or
doubled backslashes.

Or install the checkout as an editable uv tool. The server then registers as
plain `osw-mcp`, no client config contains the checkout path, and edits take
effect at the next server start without a reinstall:

```bash
cd /path/to/osw-python
uv tool install --reinstall --editable ".[mcp]"
```

`osw` and `osw-mcp` then import from `src/` in that checkout. Four consequences:

- Both commands follow the checked-out branch, so switching branches changes
  what a registered server runs.
- Run the install command again after a change to `pyproject.toml`. uv
  re-resolves from the checkout and installs the difference.
- Returning to a released version needs `--reinstall`. Without it uv finds the
  requirement satisfied, keeps the editable environment and rewrites only the
  tool receipt, so receipt and environment disagree.
- On Windows, an install that has to replace the tool environment fails with
  `os error 5` while an `osw-mcp` server from it is running, because the running
  process locks the tool's `Scripts` directory. Stop the MCP clients first.

One difference decides between `uvx` and the editable install.
`create_or_update_entity` always calls `fetch_schema`, which regenerates
`src/osw/model/entity.py` inside the installed package. `export_entity_jsonld`
calls it only when the generated model has no class for the entity's category
yet. `uvx` builds a
non-editable wheel, so the regenerated file is written into the uv cache. Under
an editable install, as under `pip install -e` or `uv sync`, it is written into
your working tree, where git tracks it. Note that `export_entity_jsonld` is
declared read-only and can still trigger this. The remaining read tools
(`get_entity`, `get_slot`, `get_category_schema`, ...) read raw page slots and
never trigger it. So choose `uvx` whenever a client may call either of those two
operations, and the editable install otherwise.
