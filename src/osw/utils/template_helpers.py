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
import warnings
from typing import Any, Optional

from pybars import Compiler
from pybars._compiler import OMeta, _each, handlebars_grammar

from osw.utils.js_values import JsFloat, js_number_to_string

ARTICLE_PATH = "/wiki/$1"
"""$wgArticlePath of the wiki, used by pageUrl"""
SCRIPT = "/w/index.php"
"""$wgScript of the wiki, used by fileUrl"""


def _is_options(value: Any) -> bool:
    return isinstance(value, dict) and "fn" in value and "inverse" in value


def _block_text(this, options) -> str:
    return "".join(options["fn"](this))


_JS_DECIMAL = re.compile(r"[+-]?(Infinity|(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?)")
_JS_RADIX = {
    "0x": (16, re.compile(r"[0-9a-fA-F]+")),
    "0X": (16, re.compile(r"[0-9a-fA-F]+")),
    "0o": (8, re.compile(r"[0-7]+")),
    "0O": (8, re.compile(r"[0-7]+")),
    "0b": (2, re.compile(r"[01]+")),
    "0B": (2, re.compile(r"[01]+")),
}


def _js_number(value: Any) -> float:
    """Number(value) in JavaScript.

    pybars gives None for a missing value, which is undefined in JavaScript, so
    None is NaN. Strings follow StringToNumber, not Python float(): '0xff' is
    255, while '1_000', '0x1_0', 'inf' and 'nan' are NaN.
    """
    if value is None:
        return math.nan
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0.0
        if text[:2] in _JS_RADIX:
            base, digits = _JS_RADIX[text[:2]]
            if not digits.fullmatch(text[2:]):
                return math.nan
            return float(int(text[2:], base))
        if _JS_DECIMAL.fullmatch(text):
            return float(text.replace("Infinity", "inf"))
        return math.nan
    return math.nan


def _js_parse_float(value: Any) -> float:
    """parseFloat(value) in JavaScript: the longest numeric prefix."""
    if isinstance(value, bool):
        return math.nan
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return math.nan
    match = re.match(
        r"\s*([+-]?(Infinity|\d+\.?\d*([eE][+-]?\d+)?|\.\d+([eE][+-]?\d+)?))",
        str(value),
    )
    return float(match.group(1).replace("Infinity", "inf")) if match else math.nan


def _js_number_str(value: float) -> Any:
    """A number that renders like in JavaScript: no '.0', 1e-7, Infinity, NaN."""
    if math.isnan(value) or math.isinf(value):
        return js_number_to_string(value)
    if value.is_integer() and abs(value) < 2**53:
        return int(value)
    return JsFloat(value)


def _js_slice_index(value: Any, length: int) -> int:
    """An index of String.prototype.slice: ToIntegerOrInfinity, then clamped."""
    number = _js_number(value)
    if math.isnan(number):
        number = 0.0
    if number < 0:
        return max(length + int(max(number, -length - 1)), 0)
    return min(int(min(number, length)), length)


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
    """{{#split "/" -1}}https://test.com/target{{/split}} => target

    result[index] in JavaScript is a property lookup: an index that is no
    integer, NaN or out of range gives undefined, which renders empty.
    """
    parts = _block_text(this, options).split(find)
    number = _js_number(index)
    if number < 0:
        if isinstance(index, str):
            # result.length + "-1" concatenates in JavaScript
            return None
        number = len(parts) + number
    key = (
        index if isinstance(index, str) and number >= 0 else js_number_to_string(number)
    )
    if not re.fullmatch(r"0|[1-9]\d*", str(key)) or int(key) >= len(parts):
        return None
    return parts[int(key)]


def helper_each_split(this, options, string, find):
    """{{#each_split "a/b" "/"}}{{.}},{{/each_split}} => a,b,"""
    return "".join("".join(options["fn"](item)) for item in str(string).split(find))


def helper_substring(this, options, start, end=None):
    """{{#substring 0 4}}My-test-string{{/substring}} => My-t, like slice().

    An undefined end slices to the end of the string, like slice(start).
    """
    text = _block_text(this, options)
    begin = _js_slice_index(start, len(text))
    if end == "" or end is None:
        return text[begin:]
    return text[begin : _js_slice_index(end, len(text))]


def _to_fixed(number: float, digits: int) -> str:
    """number.toFixed(digits) in JavaScript, which rounds a tie away from zero."""
    if math.isnan(number) or math.isinf(number) or abs(number) >= 1e21:
        return js_number_to_string(number)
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
            parts = value.split(".")
            # value.split('.')[1] is undefined in JavaScript for NaN or Infinity
            integer, fraction = parts[0], parts[1] if len(parts) > 1 else "undefined"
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


def _parse_js_date(value: Any) -> Optional[datetime.datetime]:
    """new Date(Date.parse(value)) in local time, None for an Invalid Date.

    Only ISO 8601 is read. Date.parse also accepts other forms, which render
    as an invalid date here.
    """
    if isinstance(value, datetime.datetime):
        return value.astimezone()
    if not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    # a date without a time is UTC, a date with a time and no offset is local
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone()


# flatpickr.formatDate on an Invalid Date: every getter gives NaN, pad() keeps
# the last characters of "000NaN", a name lookup gives undefined, which joins
# as an empty string. Z calls toISOString(), which throws a RangeError.
_INVALID_DATE_TOKENS = {
    "D": "",
    "F": "",
    "G": "12",
    "H": "aN",
    "J": "NaNth",
    "K": "AM",
    "M": "",
    "S": "aN",
    "U": "NaN",
    "W": "NaN",
    "Y": "0NaN",
    "d": "aN",
    "h": "12",
    "i": "aN",
    "j": "NaN",
    "l": "",
    "m": "aN",
    "n": "NaN",
    "s": "NaN",
    "u": "NaN",
    "w": "NaN",
    "y": "N",
}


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


def helper_dateformat(this, *args):
    """{{dateformat 'Y-m-d' (_now_)}}, like flatpickr.formatDate() in English.

    With a format and a date that is missing or no date, it renders the result
    of flatpickr for an Invalid Date, e.g. '0NaN-aN-aN', instead of raising, so
    the template generation goes on like in the form editor. With a single
    argument the date is formatted with the default format; in JavaScript that
    argument ends up as the format and the date is invalid.
    """
    params = [a for a in args if not _is_options(a)]
    if len(params) >= 2:
        format, date = params[0], params[1]
    else:
        format, date = "YYYY-MM-DD HH:MM", params[0] if params else None
    parsed = _parse_js_date(date)
    format = str(format)
    result = []
    for i, char in enumerate(format):
        escaped = i > 0 and format[i - 1] == "\\"
        if char in _FORMAT_TOKENS and not escaped:
            if parsed is not None:
                result.append(_format_token(char, parsed))
            elif char == "Z":
                raise ValueError("Invalid time value")
            else:
                result.append(_INVALID_DATE_TOKENS[char])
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
_NUMBERS_LIKE_JS = _INTEGER_RULE in handlebars_grammar
if not _NUMBERS_LIKE_JS:
    warnings.warn(
        "The pybars grammar has changed, so number literals with decimals do not "
        "compile in schema templates. Update _INTEGER_RULE in "
        "osw.utils.template_helpers.",
        stacklevel=1,
    )


class JsCompiler(Compiler):
    """pybars Compiler that parses number literals like Handlebars.js.

    pybars accepts only integers as literal parameters, so {{calc 0.1 '+' 0.2}}
    failed to compile. Handlebars.js accepts -?[0-9]+(.[0-9]+)? as a number.
    """

    if _NUMBERS_LIKE_JS:
        _handlebars = OMeta.makeGrammar(
            handlebars_grammar.replace(_INTEGER_RULE, _NUMBER_RULE), {}, "handlebars"
        )
