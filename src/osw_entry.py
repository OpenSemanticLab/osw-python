"""Console-script shims for the ``osw`` and ``osw-mcp`` entry points.

Importing :mod:`osw` writes a one-off notice to the ``osw`` logger, unless
``OSW_LOG_LEVEL`` is already set in the environment (see
``src/osw/__init__.py``). That notice is meant for library users, who are
told where osw's logging lives and how to change it. For the two console
scripts, osw is the application rather than a library, so the notice is
clutter, and this module sets the environment variable before osw is
imported to suppress it. Nothing inside the osw package can do this itself:
importing any of its submodules imports the package first, and the notice
has already been written by the time control reaches that submodule. So the
suppression has to happen here, outside the osw package, before osw enters
the picture at all.

For the ``osw`` command, the shim also hides the messages ``oold`` writes
when a model class or a controller replaces an earlier registration for the
same category (see ``_quiet_model_registration``). Set
``OSW_LOG_MODEL_REGISTRATION=1`` to show them again. ``osw-mcp`` keeps them:
its stderr goes to the MCP client's log file, not to the model.
"""

from __future__ import annotations

import logging
import os

#: The level the shim sets. It is the name of osw's own DEFAULT_LOG_LEVEL,
#: written out rather than imported, because importing osw here would emit
#: the very notice this module exists to suppress. A test in
#: tests/test_osw_entry.py keeps the two in step. osw-mcp uses it: the
#: server's stderr goes to the MCP client's log file, not to the model.
_DEFAULT_LEVEL = "INFO"

#: The level the shim sets for the osw CLI. A caller, often an agent, reads
#: the CLI's stderr together with stdout, so INFO records such as
#: "Connecting to ..." are left out by default. OSW_LOG_LEVEL=INFO restores
#: them, and the --log-level option does so for one command.
_CLI_LEVEL = "WARNING"


def _suppress_import_notice(level: str = _DEFAULT_LEVEL):
    """Sets OSW_LOG_LEVEL before osw is imported, so its notice stays quiet

    Uses setdefault so a value the caller already set is left alone.
    """
    os.environ.setdefault("OSW_LOG_LEVEL", level)


#: Environment variable that shows the model registration messages again.
REGISTRATION_ENV_VAR = "OSW_LOG_MODEL_REGISTRATION"
_TRUE_VALUES = ("1", "true", "yes", "on")

#: The message templates oold.model uses for a registration that replaces an
#: earlier one (oold/model/__init__.py, _put_type and _put_controller).
#: Matched exactly, so a change to oold's wording makes the messages visible
#: again rather than hiding anything else.
_REGISTRATION_TEMPLATES = frozenset({
    "Type %s: %s replaces %s",
    "Controller %s: %s takes precedence over %s",
})


class _RegistrationFilter(logging.Filter):
    """Drops oold's 'replaces' and 'takes precedence over' records

    Every other record of the oold.model logger passes, whatever its level.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return record.msg not in _REGISTRATION_TEMPLATES


def _quiet_model_registration():
    """Hides oold's model registration messages unless the variable asks for them

    Loading the model packages registers classes from several of them for
    the same categories, and oold reports each replacement as a WARNING on
    the oold.model logger. Nothing configures that logger, so Python's
    last-resort handler prints every one of them to stderr, ahead of the real
    output of each CLI call. An agent that runs the CLI reads that stderr, so
    the lines fill its context. They describe the expected setup, not a
    problem. Only cli() calls this: the stderr of osw-mcp goes to the MCP
    client's log file, where the lines cost no context. The filter sits on the
    oold.model logger itself, so it applies before any handler, including
    one an application adds.
    """
    if os.environ.get(REGISTRATION_ENV_VAR, "").strip().lower() in _TRUE_VALUES:
        return
    logger = logging.getLogger("oold.model")
    if not any(isinstance(f, _RegistrationFilter) for f in logger.filters):
        logger.addFilter(_RegistrationFilter())


def cli():
    _suppress_import_notice(_CLI_LEVEL)
    _quiet_model_registration()
    # Imported here, not at module level: a module-level import would run
    # osw/__init__.py before _suppress_import_notice() had a chance to set
    # the environment variable.
    from osw.cli.main import app

    app()


def mcp():
    _suppress_import_notice()
    # Imported here, not at module level, for the same reason as in cli()
    # above: osw/__init__.py must not run before the variable is set.
    from osw.mcp.server import main

    main()
