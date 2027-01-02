---
name: osl-page-copy
description: Use when copying pages, with their slots and files, from one OpenSemanticLab (OSL) wiki to another, or when saving pages as a page package directory and loading it into a wiki. Requires the `osw` CLI or the osw MCP server.
metadata:
  version: "2.11.0"
---

# OSL page copy

Copy one or more pages with all their slots, their files and optionally the
files and dependency pages they refer to, from a source wiki to a target wiki.
A dry run comes first and writes nothing.

Commands are shown in CLI form where one exists. The MCP tools are
`export_page`, `import_page`, `download_file_content`, `get_ledger`,
`save_page_package` and `load_page_package`.

## What this skill needs

This skill calls the `osw` CLI or the osw MCP server, and installing the skill
file does not install either of them. Run `osw page --help` first. It fails
when the CLI is missing or too old to have the `page` group. If it fails and
this session has no osw MCP tool, ask the user to install the `osw` package,
plus the `mcp` extra and a registered server for the MCP tools. Then stop.

## When to use this skill

- Copying pages, or a File page with its binary, between two instances.
- Copying pages together with the files they refer to.
- Checking which dependency pages a copied page needs on the target.
- Saving pages as a page package directory, for edit or version control, and
  writing such a directory to a wiki.

## The copy flow with two MCP servers

Use one osw MCP server per instance. The source server has `export_page`, the
target server has `import_page`.

1. Call `export_page` on the source server with `titles`, a list of full page
   titles. Add dependencies by type (see "Choosing the dependencies"):
   `include_files`, `include_categories`, `include_properties` and
   `include_templates`.
2. Call `import_page` on the target server with the `package` and `sha256`
   fields of that result, unchanged. `dry_run` is true by default, so this
   call writes nothing and the result tells what would happen.
3. Read the result: the action of each page and the status of each dependency
   (below). Tell the user what would be written. Stop when a dependency needs
   attention and the user has not decided how to handle it.
4. Call `import_page` again with the same arguments and `dry_run=false`. Add
   `overwrite=true` only when the user wants an existing page replaced.

The package is a base64 string. Pass it on without decoding or reading it.

When the MCP servers run behind a router that offers a relay tool, use that
tool instead of calling the two tools yourself. The router configuration sets
the name of the relay tool and the names of its rules. Use the rule that
calls `export_page` on the source and `import_page` on the target. The `rule`
argument of the relay tool lists the rule names; if no name shows which rule
that is, ask the user. The router moves the package from the source to
the target without returning it to you. A copy is two calls with the same
arguments: first without `dry_run` in `target_args` (the default is true),
then with `dry_run: false` in `target_args`. The first call is the dry run.

## The result of a dry run and of a write

The result of `import_page` lists titles, actions, slot names and digests. It
never contains page content.

Action of each page in `pages`:

| action | meaning |
| --- | --- |
| `create` | the page does not exist on the target and is created |
| `update` | the page exists, differs, and `overwrite` is true |
| `unchanged` | the page exists and is identical, nothing is written |
| `skip` | the page exists and `overwrite` is false (or it is a differing dependency) |
| `failed` | the write failed; the remaining pages are not processed |

The role of each page is `page` (a requested page, written last, in the order
of `titles`), `file` (a file a collected page refers to) or `dependency`. A file is uploaded before the slots
of its page. There is no rollback: pages written before a failure stay.

Status of each dependency in `dependencies`:

| status | meaning |
| --- | --- |
| `created` | an included dependency was missing on the target and was created |
| `missing` | the dependency does not exist on the target (in a dry run, it would be created when it is included) |
| `exists_identical` | an included dependency exists on the target and is identical |
| `exists_differs` | an included dependency exists on the target and differs; it is never overwritten |
| `exists_unchecked` | the dependency exists on the target, its content was not compared because it was not exported |

When `dependencies_complete` is false, the dependency walk stopped at
`max_dependencies`, and deeper dependencies were not checked. `hint` and
`warnings` give details.

## Choosing the dependencies

Each type has its own switch, in `export_page`, `save_page_package` and the CLI
commands. All are off by default.

| option | what it adds |
| --- | --- |
| `include_categories` | the categories in `type` of the pages and their parent categories (`subclass_of`, `allOf` and `@context` references), up to `category_depth` levels (default 10) |
| `include_properties` | the `Property:` pages in the `@context` of the pages and of the included categories |
| `include_templates` | the pages (for example `JsonSchema:`) that the schemas of the pages and of the included categories refer to by URL |
| `include_files` | the files that any collected page refers to, for example the icon of a category, with their binaries |

Items are never added as dependencies: an `Item:` page that a page names is not
copied. A dependency of a type that is switched off is still listed in
`dependencies` with `included` false when a requested page refers to it
directly. `max_dependencies` limits the number of listed dependencies.

## Dependency pages and page packages

Dependency pages (categories, properties, templates and the like) are usually part of a page package. Copying them between instances makes them diverge from the package version. An update of the page package on the target can later change them and break the copied page. Recommended ways: a change in a dev branch of the page package, a new version of the page package, or a page patch.

When a status is `missing`, `exists_differs` or `exists_unchecked`, or the
dependencies are incomplete, the result carries this text in `guidance`. Do not
copy dependency pages as a way around a missing page package. Tell the user
which dependencies need attention and which of the ways above applies.

## Large pages and the CLI

`export_page` and `import_page` are limited to OSW_MAX_FILE_BYTES decoded
bytes of package (default 10000000). File bytes are base64 inside the package,
so a file may be at most about 7.5 MB at the default. Over the limit,
`export_page` fails and its error names the CLI command. The CLI has no limit
and does not move the content through an agent:

```
osw page copy "Item:OSW..." --source wiki-a.example.org --target wiki-b.example.org
osw page copy "Item:OSW..." "Item:OSW..." --source wiki-a.example.org --target wiki-b.example.org --include-files --include-categories --include-properties
osw page copy "Item:OSW..." --source wiki-a.example.org --target wiki-b.example.org --no-dry-run
```

`osw page copy` takes one or more titles. It is a dry run unless `--no-dry-run`
is given, with the same rules and result as `import_page`. `--overwrite`
replaces an existing page. Both domains need credentials, as for any `osw`
command.

To read the binary of a single file, use the `download_file_content` tool. It
returns `content_base64`, `size`, `sha256` and `media_type`, and is limited by
the same setting.

## Saving pages as a page package directory and loading it

```
osw page save-package "Item:OSW..." --dir ./my-package --include-files --include-categories
osw page load-package --dir ./my-package
osw page load-package --dir ./my-package --no-dry-run
```

`save-package` writes `packages.json`, `transfer.json` and one file per slot, in
the layout of the osw page package tools
(`<Namespace>/<name>.slot_<slot>.<content model>`, the binary of a File page at
`<Namespace>/<name>`). It writes nothing to the wiki and has no size limit.
Existing files are replaced only with `--overwrite`. The directory can be
inspected or edited before it is loaded.

`load-package` reads such a directory and writes it to the active wiki (set it
with `--instance` or the environment), with the same rules and result as
`osw page copy`. It is a dry run unless `--no-dry-run` is given, and an existing
page is replaced only with `--overwrite`. `transfer.json` says which pages were
requested and which are dependencies; dependencies are never overwritten. In a
directory without `transfer.json`, a plain page package, every page is treated
as requested.

The MCP tools `save_page_package` and `load_page_package` do the same inside
the directory that the operator configured with OSW_FILES_DIR. They exist only
when that is set, and `load_page_package` only when writes are allowed. Pass a
bare directory name as `dir_name`, never a path. `save_page_package` uses the
size limit above. `load_page_package` has a `dry_run` that defaults to true.

## Provenance

Every page that an import or a copy writes gets:

- an edit summary (and an upload summary for a file) of the form
  `[osw import_page] copied from https://<source domain>/wiki/<title> revision <id>`,
  with the revision id of the page on the source at the time of the export;
  without ` revision <id>` when the source has no revision ids, for example a
  plain page package with a `baseURL`;
  `[osw import_page] loaded from a page package directory` when the package has
  no source domain. An edited package directory still carries the source URL
  in its summary, because `transfer.json` keeps the origin;
- an entry in the ledger of the target instance, with the tool name
  (`import_page`, `copy_page`, `load_page_package` or `load_package_from_dir`), the operation (`create` or `update`) and the
  slots written.

Use the `get_ledger` tool to list the entries, newest first. It takes an
optional `limit` and reports `truncated` when more entries exist. When the
Entity category of the target declares the optional property `copied_from`, the
same origin (url, revision id and time) is also written into the jsondata of
the copied page.
