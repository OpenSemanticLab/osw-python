"""Handlebars helpers of the wiki form editor, for pybars.

The form editor renders schema templates with Handlebars.js and the helpers that
MwJson_editor.js of mediawiki-extensions-MwJson registers. store_entity() renders
the same templates with pybars, so it needs the same helpers with the same
results, or a template renders differently or fails. Each helper below is a port
of the JavaScript one, including its JavaScript type coercion.

pybars calls a helper with the current context first, a block helper with the
block options second, then the hash-less parameters.
"""

import datetime
import decimal
import math
import re
import urllib.parse
import uuid
from typing import Any

from pybars import Compiler
from pybars._compiler import OMeta, _each, handlebars_grammar

ARTICLE_PATH = "/wiki/$1"
"""$wgArticlePath of the wiki, used by pageUrl"""
SCRIPT = "/w/index.php"
"""$wgScript of the wiki, used by fileUrl"""


def _is_options(value: Any) -> bool:
    return isinstance(value, dict) and "fn" in value and "inverse" in value


def _block_text(this, options) -> str:
    return "".join(options["fn"](this))


def _js_number(value: Any) -> float:
    """Number(value) in JavaScript."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0.0
        try:
            return float(text)
        except ValueError:
            return math.nan
    return math.nan


def _js_parse_float(value: Any) -> float:
    """parseFloat(value) in JavaScript: the longest numeric prefix."""
    if isinstance(value, bool):
        return math.nan
    if isinstance(value, (int, float)):
        return float(value)
    match = re.match(
        r"\s*([+-]?(Infinity|\d+\.?\d*(e[+-]?\d+)?|\.\d+(e[+-]?\d+)?))",
        str(value),
        re.IGNORECASE,
    )
    return float(match.group(1)) if match else math.nan


def _js_number_str(value: float) -> Any:
    """The rendering of a JavaScript number: no '.0', Infinity and NaN."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value.is_integer() and abs(value) < 1e21:
        return int(value)
    return value


def _js_truthy(value: Any) -> bool:
    if isinstance(value, float) and math.isnan(value):
        return False
    return bool(value)


def _js_loose_equal(left: Any, right: Any) -> bool:
    """left == right in JavaScript, for the JSON value types."""
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bool) or isinstance(right, bool):
        return _js_number(left) == _js_number(right)
    if isinstance(left, (int, float)) != isinstance(right, (int, float)):
        if isinstance(left, (int, float)) and isinstance(right, str):
            return float(left) == _js_number(right)
        if isinstance(right, (int, float)) and isinstance(left, str):
            return float(right) == _js_number(left)
        return False
    return left == right


def _js_strict_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return type(left) is type(right) and left == right


def helper_when(this, options, left, operator, right):
    """{{#when a 'eq' b}}...{{else}}...{{/when}}"""

    def gt(lft, rgt):
        return _js_number(lft) > _js_number(rgt)

    def lt(lft, rgt):
        return _js_number(lft) < _js_number(rgt)

    def mod(lft, rgt):
        result = (
            math.fmod(_js_number(lft), _js_number(rgt)) if _js_number(rgt) else math.nan
        )
        return result == 0

    operators = {
        "eq": _js_loose_equal,
        "==": _js_loose_equal,
        "===": _js_strict_equal,
        "noteq": lambda lft, rgt: not _js_loose_equal(lft, rgt),
        "!=": lambda lft, rgt: not _js_loose_equal(lft, rgt),
        "!==": lambda lft, rgt: not _js_strict_equal(lft, rgt),
        "gt": gt,
        ">": gt,
        "gteq": lambda lft, rgt: gt(lft, rgt) or _js_loose_equal(lft, rgt),
        ">=": lambda lft, rgt: gt(lft, rgt) or _js_loose_equal(lft, rgt),
        "lt": lt,
        "<": lt,
        "lteq": lambda lft, rgt: lt(lft, rgt) or _js_loose_equal(lft, rgt),
        "<=": lambda lft, rgt: lt(lft, rgt) or _js_loose_equal(lft, rgt),
        "or": lambda lft, rgt: lft if _js_truthy(lft) else rgt,
        "||": lambda lft, rgt: lft if _js_truthy(lft) else rgt,
        "and": lambda lft, rgt: rgt if _js_truthy(lft) else lft,
        "&&": lambda lft, rgt: rgt if _js_truthy(lft) else lft,
        "mod": mod,
        "%": mod,
    }
    if _js_truthy(operators[operator](left, right)):
        return options["fn"](this)
    return options["inverse"](this)


def helper_split(this, options, find, index):
    """{{#split "/" -1}}https://test.com/target{{/split}} => target"""
    parts = _block_text(this, options).split(find)
    index = int(_js_number(index))
    if index < 0:
        index = len(parts) + index
    return parts[index] if 0 <= index < len(parts) else None


def helper_each_split(this, options, string, find):
    """{{#each_split "a/b" "/"}}{{.}},{{/each_split}} => a,b,"""
    return "".join("".join(options["fn"](item)) for item in str(string).split(find))


def helper_substring(this, options, start, end):
    """{{#substring 0 4}}My-test-string{{/substring}} => My-t, like slice()."""
    text = _block_text(this, options)
    start = int(_js_number(start))
    if end == "":
        return text[start:]
    return text[start : int(_js_number(end))]


def _to_fixed(number: float, digits: int) -> str:
    """number.toFixed(digits) in JavaScript, which rounds a tie away from zero."""
    if math.isnan(number):
        return "NaN"
    exact = decimal.Decimal(number).quantize(
        decimal.Decimal(1).scaleb(-digits), rounding=decimal.ROUND_HALF_UP
    )
    return f"{exact:f}"


def helper_patternformat(this, *args):
    """{{patternformat '00.0000' '1.1'}} => 01.1000, also as block helper."""
    if args and _is_options(args[0]):
        pattern = args[1] if len(args) > 1 else None
        value = _block_text(this, args[0])
    else:
        pattern = args[0] if args else None
        value = args[1] if len(args) > 1 else None
        if not value and value != 0:
            return ""
    if not pattern:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(_js_number_str(float(value)))
    value = str(value)
    pre_pattern = pattern.split(".")[0]
    post_pattern = pattern.split(".")[1] if "." in pattern else ""
    if post_pattern != "":
        value = _to_fixed(_js_parse_float(value), len(post_pattern))
        if pre_pattern != "":
            integer, fraction = value.split(".")[0], value.split(".")[1]
            value = (pre_pattern + integer)[-len(pre_pattern) :] + "." + fraction
    else:
        # substr(-0) in JavaScript keeps the whole string
        value = (pre_pattern + value)[-len(pre_pattern) :] if pre_pattern else value
    return value


def helper_calc(this, *args):
    """{{calc 1 '+' 1}} => 2, {{#calc 3 '*'}}2{{/calc}} => 6"""
    if args and _is_options(args[0]):
        # a block helper has to return text
        result = helper_calc(this, args[1], args[2], _block_text(this, args[0]))
        return "" if result is None else str(result)
    left, operator, right = [*args, None, None, None][:3]
    left, right = _js_parse_float(left), _js_parse_float(right)
    if operator == "+":
        result = left + right
    elif operator == "-":
        result = left - right
    elif operator == "*":
        result = left * right
    elif operator == "/":
        if right == 0:
            result = (
                math.nan
                if left == 0 or math.isnan(left)
                else math.copysign(math.inf, left)
            )
        else:
            result = left / right
    elif operator == "%":
        result = math.fmod(left, right) if right else math.nan
    else:
        return None
    return _js_number_str(result)


def helper_now(this, *args):
    """{{_now_}} => 2024-02-04T04:31:08.050Z, like Date.toISOString()"""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def helper_uuid(this, *args):
    """{{_uuid_}} => a random version 4 UUID"""
    return str(uuid.uuid4())


_WEEKDAYS = [
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
]
_MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


def _ordinal(day: int) -> str:
    rest = day % 100
    if 3 < rest < 21:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(rest % 10, "th")


def _parse_js_date(value: Any) -> datetime.datetime:
    """new Date(Date.parse(value)) in local time."""
    if isinstance(value, datetime.datetime):
        parsed = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        parsed = datetime.datetime.fromisoformat(text)
        # a date without a time is UTC, a date with a time and no offset is local
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone()


def _format_token(token: str, date: datetime.datetime) -> str:
    js_weekday = (date.weekday() + 1) % 7
    hour12 = date.hour % 12 or 12
    epoch = date.timestamp()
    return {
        "D": _WEEKDAYS[js_weekday][:3],
        "F": _MONTHS[date.month - 1],
        "G": f"{hour12:02d}",
        "H": f"{date.hour:02d}",
        "J": f"{date.day}{_ordinal(date.day)}",
        "K": "PM" if date.hour > 11 else "AM",
        "M": _MONTHS[date.month - 1][:3],
        "S": f"{date.second:02d}",
        "U": str(_js_number_str(round(epoch * 1000) / 1000)),
        "W": str(date.isocalendar()[1]),
        "Y": f"{date.year:04d}",
        "Z": date
        .astimezone(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "d": f"{date.day:02d}",
        "h": str(hour12),
        "i": f"{date.minute:02d}",
        "j": str(date.day),
        "l": _WEEKDAYS[js_weekday],
        "m": f"{date.month:02d}",
        "n": str(date.month),
        "s": str(date.second),
        "u": str(round(epoch * 1000)),
        "w": str(js_weekday),
        "y": f"{date.year:04d}"[2:],
    }[token]


_FORMAT_TOKENS = set("DFGHJKMSUWYZdhijlmnsuwy")


def helper_dateformat(this, format, date=None, options=None):
    """{{dateformat 'Y-m-d' (_now_)}}, like flatpickr.formatDate() in English."""
    if date is None or _is_options(date):
        date, format = format, "YYYY-MM-DD HH:MM"
    parsed = _parse_js_date(date)
    result = []
    for i, char in enumerate(format):
        escaped = i > 0 and format[i - 1] == "\\"
        if char in _FORMAT_TOKENS and not escaped:
            result.append(_format_token(char, parsed))
        elif char != "\\":
            result.append(char)
    return "".join(result)


def _wiki_url_encode(title: str) -> str:
    """mw.util.wikiUrlencode()"""
    encoded = urllib.parse.quote(title, safe="")
    for code, char in (
        ("%20", "_"),
        ("%3B", ";"),
        ("%40", "@"),
        ("%24", "$"),
        ("%21", "!"),
        ("%2A", "*"),
        ("%28", "("),
        ("%29", ")"),
        ("%2C", ","),
        ("%2F", "/"),
        ("%7E", "~"),
        ("%3A", ":"),
    ):
        encoded = encoded.replace(code, char)
    return encoded


def helper_page_url(this, title=None, *args):
    """{{pageUrl 'Item:OSW01'}} => /wiki/Item:OSW01, like mw.util.getUrl()"""
    if not title or not isinstance(title, str):
        return ""
    page, _, fragment = title.partition("#")
    url = ARTICLE_PATH.replace("$1", _wiki_url_encode(page))
    if fragment:
        url += "#" + fragment.replace(" ", "_")
    return url


def helper_file_url(this, name=None, width=None, height=None, *args):
    """{{fileUrl 'A&B.png' 100 50}}, like mw.util.getUrl() with parameters"""
    if not name or not isinstance(name, str):
        return ""
    params = {}
    if width and not _is_options(width):
        params["width"] = width
    if height and not _is_options(height):
        params["height"] = height
    url = SCRIPT + "?title=" + _wiki_url_encode("Special:Redirect/file/" + name)
    if params:
        url += "&" + urllib.parse.urlencode(params)
    return url


def helper_each(this, options, context):
    """#each of Handlebars.js: a string or number renders the else block.

    pybars iterates over the characters of a string, so a schema template got
    one entry per character where the form editor got none.
    """
    if isinstance(context, (str, int, float, bool)):
        return options["inverse"](this)
    return _each(this, options, context)


HELPERS = {
    "when": helper_when,
    "split": helper_split,
    "each_split": helper_each_split,
    "substring": helper_substring,
    "patternformat": helper_patternformat,
    "calc": helper_calc,
    "_now_": helper_now,
    "_uuid_": helper_uuid,
    "dateformat": helper_dateformat,
    "pageUrl": helper_page_url,
    "fileUrl": helper_file_url,
    "each": helper_each,
}
"""Helpers of MwJson_editor.js, besides join and replace in templates.py"""


_INTEGER_RULE = (
    "integer ::= '-'?:sign <digit>+:ds => int((sign if sign else '') + ''.join(ds))"
)
_NUMBER_RULE = (
    "integer ::= '-'?:sign <digit>+:ds <fraction>?:frac"
    " => (float if frac else int)((sign if sign else '') + ''.join(ds)"
    " + ('.' + frac if frac else ''))\n"
    "fraction ::= '.' <digit>+:fs => ''.join(fs)"
)
if _INTEGER_RULE not in handlebars_grammar:
    raise ImportError("the pybars grammar has changed, update _INTEGER_RULE")


class JsCompiler(Compiler):
    """pybars Compiler that parses number literals like Handlebars.js.

    pybars accepts only integers as literal parameters, so {{calc 0.1 '+' 0.2}}
    failed to compile. Handlebars.js accepts -?[0-9]+(.[0-9]+)? as a number.
    """

    _handlebars = OMeta.makeGrammar(
        handlebars_grammar.replace(_INTEGER_RULE, _NUMBER_RULE), {}, "handlebars"
    )
