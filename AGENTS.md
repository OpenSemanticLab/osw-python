# Agent notes

This file lists the places that must be kept in step with other code. For setup, quality checks (`make check`, `make test`) and commit message rules, see [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/dev.md](docs/dev.md).

## Places to keep in step

### MCP result compaction: `src/osw/mcp/compact.py`

This module comes from https://github.com/OpenSemanticLab/osw-python/pull/244. It is not on `stage` yet.

- `OMIT` removes fields from MCP tool results. It is keyed by operation name.
- `_NOTES` appends notes to MCP tool descriptions. It is keyed by operation name.
- When you add an operation in `src/osw/service/ops/`, rename one, or add, rename or remove a field in an operation result, check `OMIT` and `_NOTES`.
- Also update the "Compact tool results" design note in `docs/tools/mcp.md` when the rules change.
- A new operation whose result repeats its own arguments, such as a `title` or `category` echo, needs an `OMIT` entry. Do not omit a key that carries new information.
- `tests/test_mcp_compact.py` (also from PR #244) checks that every name in `OMIT` and `_NOTES` is a registered MCP operation, and that every omitted key is a key of its operation's result. No test detects a new operation that needs an `OMIT` entry, so check for one by hand.

### osl-tasks skill: `src/osw/skills/osl-tasks/SKILL.md`

- The skill names operations and result fields of the `osw` CLI and the MCP server.
- When you change one of them, update the skill and bump its `version` in the front matter.

### oold registration filter: `src/osw_entry.py`

- `_REGISTRATION_TEMPLATES` hides two oold log messages from the `osw` CLI. It matches their exact message templates.
- When oold changes the wording of these messages, update the templates.
- The tests in `tests/test_osw_entry.py` fail when the wording no longer matches.
