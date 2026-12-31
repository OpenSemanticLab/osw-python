# CLI

## Quick start

Both adapters need an instance and credentials. The quickest start is a
gitignored `.env` file in your project root:

```dotenv
OSW_DOMAIN=wiki-dev.open-semantic-lab.org
OSW_USERNAME=your-user
OSW_PASSWORD=your-password
```

The CLI searches upward from the working directory for it, so `osw status`
now reports the instance, the username (whether it comes from `OSW_USERNAME`
or a credential file), and connection state. The MCP server takes its
settings from the `env` block of its registration instead, see
[Registering a server](mcp.md#registering-a-server). Every variable is listed
under [Configuration](configuration.md).

## Command line

```bash
osw status
osw search ask '[[Category:Item]]' --limit 5
osw entity get 'Item:OSW1234...' --json | jq .
osw file cat 'File:Example.csv'                            # inline text
osw file download 'File:Example.csv' --target-dir ./tmp    # to disk
osw file download 'File:Example.csv' --filename-mode name   # keep the stored name
osw file upload ./My_textfile_OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt
```

`osw file download` saves the file under a name that depends on
`--filename-mode`: `name_and_osw_id` (the default, for example
`My_textfile_OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt`), `name`
(`My_textfile.txt`) or `osw_id` (`OSW02a0e8a917594129b3b8f2f48e2c3f7f.txt`). The
name is the one stored on the file page. A page without a stored name is saved
under the `osw_id` form.

`osw file upload` reads the local file name to find the target page. A name of
the form `<name>_<OSW-ID><suffixes>` goes to the page of that OSW-ID and stores
the PascalCase of `<name><suffixes>` as the name of a new page, for example
`MyTextfileTxt`. The default label is `<name><suffixes>`, for example
`My_textfile.txt`. A name of the form `<OSW-ID><suffixes>` goes to the
page of that OSW-ID. A missing page is created with the PascalCase file name as its name.
An existing page keeps its stored name and label, so a file downloaded with
`--filename-mode osw_id` uploads back with `--overwrite` alone. Any other name,
for example `photo.png`, creates a new page with a new OSW-ID. `--target-title`
and `--name` override what the file name gives.

`--name` is the machine-readable name and is stored exactly as given. It never
sets the suffix: a new page takes the suffix from the local file name, an
existing page from its title. Without `--name` a new page stores the PascalCase
file name with its suffix, for example `ReUse Mainpage.png` is stored as
`ReuseMainpagePng` and `photo.png` as `PhotoPng`. An existing page keeps its stored name, with one exception: with
`--overwrite-meta` and a real file name (the local file name, or the `<name>`
part of `<name>_<OSW-ID><suffixes>`) and no `--name`, the name is replaced by
the PascalCase of that file name with its suffix. A file named `<OSW-ID><suffixes>`
carries no name, so the stored name stays, also with `--overwrite-meta`.

One uuid belongs to one page. A new page whose OSW-ID is already held by
another page, for example `x_<OSW-ID>.csv` while `File:<OSW-ID>.txt`
exists, is refused before anything is uploaded.

Commands are grouped by subject:

| Group | Commands |
| --- | --- |
| `entity` | `get`, `put`, `export`, `delete`, `validate` |
| `file` | `info`, `cat`, `write`, `download`, `upload` |
| `search` | `ask`, `titles`, `content`, `entities`, `sparql`, `label` |
| `slot` | `list`, `get`, `set` |
| `schema` | `get`, `props`, `usage` |
| `skill` | `install` |
| `instances` | `list`, `status` |
| `ledger` | `path` |
| top level | `status` |

`osw search entities` finds pages in the wiki that are instances of a
category, while `osw instances` is about the OSL servers this process can
connect to.

`osw instances list` lists the iris the process can connect to: the
env-configured domain plus every entry of a configured credential file.

`osw instances status` reports the same instances in more detail. For each
one it prints the iri, whether it is the active one, the username that would
be used, and whether a connection succeeded. It never prints passwords. The
instances are contacted one after another and a single attempt has no
timeout, so an unreachable instance delays the command until its connection
attempt gives up.

Global options apply to every command. They belong to the `osw` command
itself, so they come before the subcommand, the same way `git` and `docker`
options do: `osw --instance <iri> status`, not `osw status --instance <iri>`.
Typing them after the subcommand now produces an error that names the correct
form.

- `--instance IRI` picks the instance. Optional: it is only required when
  `OSW_DOMAIN` is not set and the configured credential file holds more than
  one iri.
- `--json` / `-j` writes machine-readable JSON to stdout and keeps osw's own
  progress output on stderr, so it pipes cleanly into `jq`.
- `--read-only` refuses write operations.
- `--verbose` / `-v` shows full tracebacks instead of a one-line message, and
  prints the source report described under
  [Where settings come from](configuration.md#where-settings-come-from) also
  for a command that succeeds. Without it, only a failing command prints the
  report.
- `--log-level LEVEL` sets the log level of osw for this one command:
  `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` or `OFF`, in any case. It
  overrides `OSW_LOG_LEVEL`. Without it, the CLI starts at `WARNING`, see
  [Where messages go](configuration.md#where-messages-go).
- `--version` / `-V` prints one line with the osw version, the location of
  the osw package and the Python version, then exits, needing no instance or
  credentials.

`--help` / `-h` works on `osw` itself and after any subcommand or group, e.g.
`osw entity --help` or `osw entity get -h`, and prints that command's own
help.

Failures exit non-zero with a short message on stderr and no traceback.

### Uploading over an existing file page

`osw file upload` and `osw file write` take `--overwrite/--no-overwrite` and
`--overwrite-meta/--no-overwrite-meta`. Both default to false when you do not
give them. The page keeps its uuid in every case. Every check runs before any
byte is sent, and a refusal leaves the file and the entity unchanged.

- The page does not exist: the file is stored and a new entity is written,
  whatever the two options are. The uuid is read from the title when the title
  is an OSW-ID, otherwise it is generated.
- The page exists and `--overwrite` is not given (or `--no-overwrite`): the
  upload is refused. Use `--overwrite` to replace the file. Before this change,
  `--no-overwrite` still replaced the file bytes, so it no longer does that.
- The page exists, `--overwrite` is not given (or `--no-overwrite`) and
  `--overwrite-meta` is given: the upload is refused as a contradiction. The error names both options.
- The page exists, `--overwrite` is given, and `--overwrite-meta` is not given
  or false: the file is stored and the stored name and label are kept, as long
  as the name matches and no given label differs from the stored one.
- The page exists, `--overwrite` is given, `--overwrite-meta` is not given or
  false, and the name differs or a given label differs: the upload is refused.
  The error names the stored and the new values and suggests `--overwrite-meta`.
- The page exists and both `--overwrite` and `--overwrite-meta` are given: the
  file is stored and the name and label are replaced. The uuid stays the stored
  one.

On an existing page, a file suffix that differs from the suffix of the page
title, for example a `.png` file for the page `File:OSWabc.bmp`, is refused
whatever `--overwrite-meta` says. The comparison ignores case, so `.BMP` matches
`.bmp`. A new page is not checked.

The label of a new upload defaults to the file name with its suffix, for
example `ReUse Mainpage.png`. For `<name>_<OSW-ID><suffixes>` it is
`<name><suffixes>`. A given label whose last dot segment has 1 to 10 letters or
digits and at least one letter has a
suffix, and that suffix must match the file suffix for a new page or the page
title suffix for an existing page, ignoring case. `Foto`, `Version 2.1`, `Dr. Smith`,
`Fig. 3 overview` and `e.g. sample` have
no suffix and are accepted; `Foto.jpg` for a `.png` file is refused.

`--label VALUE` sets the label instead. It works on `osw file upload` and
`osw file write` and can be repeated, once per language. `VALUE` is `LANG=TEXT`
or plain `TEXT`. When `VALUE` starts with a language code of 2 or 3 lowercase
letters followed by `=`, that code is the language. Otherwise the whole value is
the text and the language is `en`. For example `--label Foto` gives an English
label, and `--label de=Foto --label en=Photo` gives two labels. The wiki label
model supports `en` and `de`; another language, an empty text or the same
language twice is refused with a `ValidationError`. A label given this way
counts as the new label in the rules above: without `--overwrite-meta`, a label
that differs from the stored one is refused before anything is uploaded.

Without `--overwrite-meta` and with no label given, the stored label is kept and
never causes a refusal. When the page has no label, or only the placeholder
"Unnamed file", the file name is used as the label.

## Tasks and projects

There is no dedicated command group for tasks. Reading local todos into an
OSL wiki as Task entities, and reading tasks, projects and persons back out,
is done with the generic `entity`, `schema` and `search` commands against the
three OSL core categories (Task, Person, Project).

**Configuration.** Four environment variables affect this, and all are
optional: `OSW_PERSON_IRI`, `OSW_TASK_CATEGORY`, `OSW_PERSON_CATEGORY` and
`OSW_PROJECT_CATEGORY`. Reading always queries the shared OSL core category,
since MediaWiki category membership includes the whole subclass tree, so a
task kept in a local subclass is found without any configuration. The three
category overrides only change where a newly created task, person or project
is written.

**Vocabularies.** `status` and `prio` store the page name of a wiki item, not
a word. Read the allowed values from the category schema with `osw schema get
<task category> --resolve`: `status` carries them in `enum`, and `prio` names
the category that holds them in `range`. A stock instance offers To do, In
work and Done for `status`, and High, Medium and Low for `prio`. A due date is
written to `end_date_time`, since the Task category has no due-date property.

### The Claude Code skill

The skill that drives this ships at `src/osw/skills/osl-tasks/SKILL.md`.
Install it one of two ways:

1. `osw skill install`, which copies it to `~/.claude/skills/osl-tasks/`.
2. `/plugin marketplace add OpenSemanticLab/osw-python` then
   `/plugin install osl-tasks`.

A new Claude Code session picks it up with no further action.

Path 2 installs the skill file only. The skill drives the `osw` CLI and the
MCP server, so install the package separately, and register the MCP server as
described in [MCP server](mcp.md).
