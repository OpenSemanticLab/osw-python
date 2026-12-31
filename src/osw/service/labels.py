"""The label option of the file upload operations.

One definition serves the CLI (``--label``, repeatable, ``LANG=TEXT`` or plain
text) and the MCP tools (``labels``, a list of ``{"text", "lang"}`` objects).
Parsing only splits a CLI value; :func:`build_labels` validates, so both
surfaces refuse the same input with the same error.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, List, Optional

import typer
from pydantic import BaseModel

import osw.model.entity as model_entity
from osw.service import errors

DEFAULT_LANG = "en"

_LANG_PATTERN = re.compile(r"^[a-z]{2,3}$")


class LabelInput(BaseModel):
    """One label: its text and its language code (default ``en``)."""

    text: str
    lang: Optional[str] = DEFAULT_LANG


def parse_label_option(value: str) -> LabelInput:
    """Split a CLI ``--label`` value into text and language.

    ``LANG=TEXT`` sets the language when ``LANG`` is 2 or 3 lowercase letters.
    Anything else, including a value with another prefix before ``=``, is the
    text itself and the language is ``en``.
    """
    lang, sep, text = value.partition("=")
    if sep and _LANG_PATTERN.match(lang):
        return LabelInput(text=text, lang=lang)
    return LabelInput(text=value, lang=DEFAULT_LANG)


LabelsParam = Optional[List[LabelInput]]
"""The ``labels`` parameter of an operation. The MCP schema is a list of
``{"text", "lang"}`` objects. The CLI cannot take that type, so
:data:`CliLabelsParam` stands in for it there (see ``osw.cli.main``)."""

CliLabelsParam = Annotated[
    Optional[List[str]],
    typer.Option(
        "--label",
        metavar="[LANG=]TEXT",
        help=(
            "Label of the file page. Repeat for several languages. Use "
            "LANG=TEXT, for example de=Foto, or plain TEXT for English. "
            "Default: the file name."
        ),
    ),
]
"""The CLI form of ``labels``: plain strings, each mapped through
:func:`parse_label_option` before the operation runs."""


def build_labels(labels: Optional[List[Any]]) -> Optional[List[model_entity.Label]]:
    """Validate ``labels`` and return them as label models.

    Raises :class:`~osw.service.errors.ValidationError` for an empty text, a
    language that is not 2 or 3 lowercase letters, or a language given twice.
    ``None`` (and an empty list) mean no label was given.
    """
    if not labels:
        return None
    result: List[model_entity.Label] = []
    seen = set()
    for item in labels:
        if isinstance(item, dict):
            item = LabelInput(**item)
        text = item.text
        lang = item.lang or DEFAULT_LANG
        if not text.strip():
            raise errors.ValidationError("A label needs a text, but the text is empty.")
        if not _LANG_PATTERN.match(lang):
            raise errors.ValidationError(
                f"'{lang}' is not a valid label language. Use 2 or 3 lowercase "
                "letters, for example 'en' or 'de'."
            )
        if lang in seen:
            raise errors.ValidationError(
                f"The label language '{lang}' is given more than once. Give "
                "each language once."
            )
        seen.add(lang)
        supported = [code.value for code in model_entity.LangCode]
        if lang not in supported:
            raise errors.ValidationError(
                f"The label language '{lang}' is not supported by the wiki "
                f"label model. Supported: {', '.join(supported)}."
            )
        result.append(model_entity.Label(text=text, lang=lang))
    return result
