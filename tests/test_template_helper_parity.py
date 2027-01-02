"""The Handlebars helpers of the wiki form editor render the same in pybars.

Each expected string is the output of Handlebars.js 4 with the helper source of
MwJson_editor.js in mediawiki-extensions-MwJson, for the same template and data.
dateformat uses flatpickr.formatDate in English. Only inputs that do not depend
on the time zone of the machine are used: a time without an offset is local
time in both, the epoch tokens u and U are absolute.
"""

import re
import uuid

import pytest

from osw.utils.templates import (
    compile_handlebars_template,
    eval_compiled_handlebars_template,
)


@pytest.mark.parametrize(
    "template, data, expected",
    [
        ("{{#when a 'eq' b}}T{{else}}F{{/when}}", {"a": 1, "b": "1"}, "T"),
        ("{{#when a '===' b}}T{{else}}F{{/when}}", {"a": 1, "b": "1"}, "F"),
        ("{{#when a 'noteq' b}}T{{else}}F{{/when}}", {"a": "x", "b": "y"}, "T"),
        ("{{#when a 'gt' b}}T{{else}}F{{/when}}", {"a": "10", "b": 9}, "T"),
        ("{{#when a 'gt' b}}T{{else}}F{{/when}}", {"a": "", "b": -1}, "T"),
        ("{{#when a 'lteq' b}}T{{else}}F{{/when}}", {"a": "2", "b": "2"}, "T"),
        ("{{#when a 'or' b}}T{{else}}F{{/when}}", {"a": "", "b": "x"}, "T"),
        ("{{#when a 'and' b}}T{{else}}F{{/when}}", {"a": "x", "b": ""}, "F"),
        ("{{#when a 'mod' b}}T{{else}}F{{/when}}", {"a": 10, "b": 5}, "T"),
        ("{{#when a 'mod' b}}T{{else}}F{{/when}}", {"a": 7, "b": 2}, "F"),
        ("{{#when a 'eq' b}}T{{else}}F{{/when}}", {"a": None}, "T"),
        ('{{#split "/" -1}}https://test.com/target{{/split}}', {}, "target"),
        ('{{#split "/" 2}}https://test.com/target{{/split}}', {}, "test.com"),
        ('[{{#split "/" 9}}a/b{{/split}}]', {}, "[]"),
        (
            '{{#each_split "https://test.com/target" "/"}}{{.}},{{/each_split}}',
            {},
            "https:,,test.com,target,",
        ),
        ('{{#each_split s ","}}<{{.}}>{{/each_split}}', {"s": "a,b,,c"}, "<a><b><><c>"),
        ("{{#substring 0 4}}My-test-string{{/substring}}", {}, "My-t"),
        ('{{#substring -2 ""}}My-test-string{{/substring}}', {}, "ng"),
        ("{{#substring 0 -2}}My-test-string{{/substring}}", {}, "My-test-stri"),
        ("{{#patternformat '00'}}2{{/patternformat}}", {}, "02"),
        ("{{patternformat '0.0000' 1.129141}}", {}, "1.1291"),
        ("{{patternformat '00.0000' '1.1'}}", {}, "01.1000"),
        ("{{patternformat '_____' 'abc'}}", {}, "__abc"),
        ("{{patternformat '000' 7}}", {}, "007"),
        ("{{calc 1 '+' 1}}", {}, "2"),
        ("{{calc (calc 1 '+' 1) '*' 10}}", {}, "20"),
        ("{{#calc 3 '*'}}2{{/calc}}", {}, "6"),
        ("{{calc 7 '/' 2}}", {}, "3.5"),
        ("{{calc 7 '%' 3}}", {}, "1"),
        ("{{calc 0.1 '+' 0.2}}", {}, "0.30000000000000004"),
        ("{{calc 1 '/' 0}}", {}, "Infinity"),
        ("{{calc a '+' 1}}", {"a": "4"}, "5"),
        (
            "{{dateformat 'Y-m-d H:i:S' d}}",
            {"d": "2024-02-04T04:31:08"},
            "2024-02-04 04:31:08",
        ),
        (
            "{{dateformat 'D, j M y, h:i K' d}}",
            {"d": "2024-02-04T16:05:09"},
            "Sun, 4 Feb 24, 4:05 PM",
        ),
        (
            "{{dateformat 'l F J, W, n/w, G, s' d}}",
            {"d": "2024-12-31T09:05:07"},
            "Tuesday December 31st, 1, 12/2, 09, 7",
        ),
        (
            "{{dateformat 'Y_m_d-H_i_s' d}}",
            {"d": "2026-03-01T23:59:01"},
            "2026_03_01-23_59_1",
        ),
        ("{{dateformat 'Y \\\\Y' d}}", {"d": "2026-03-01T23:59:01"}, "2026 Y"),
        ("{{#each s}}[{{.}}]{{else}}none{{/each}}", {"s": "abc"}, "none"),
        ("{{#each s}}[{{.}}]{{else}}none{{/each}}", {"s": 5}, "none"),
        (
            "{{#each s}}[{{@index}}:{{.}}:{{@last}}]{{else}}none{{/each}}",
            {"s": ["x", "y"]},
            "[0:x:false][1:y:true]",
        ),
        ("{{#each s}}[{{@key}}={{.}}]{{/each}}", {"s": {"a": 1, "b": 2}}, "[a=1][b=2]"),
        ("{{#each s}}[{{.}}]{{else}}none{{/each}}", {"s": []}, "none"),
        ("{{patternformat '0.00' 0.125}}", {}, "0.13"),
        ("{{patternformat '0.00' 1.005}}", {}, "1.00"),
        ("{{patternformat '00.0' -2.25}}", {}, "-2.3"),
        ("{{patternformat '.00' 3.14159}}", {}, "3.14"),
        ("{{patternformat '000' 'abcdef'}}", {}, "def"),
        ("{{#when a 'gteq' b}}T{{else}}F{{/when}}", {"a": "abc", "b": "abc"}, "T"),
        ("{{#when a '!==' b}}T{{else}}F{{/when}}", {"a": 1, "b": 1}, "F"),
        ("{{#when a 'lt' b}}T{{else}}F{{/when}}", {"a": "x", "b": 1}, "F"),
        ("{{calc '2.5kg' '*' 2}}", {}, "5"),
        ("{{calc 'abc' '+' 1}}", {}, "NaN"),
        ("{{calc -7 '%' 3}}", {}, "-1"),
        (
            "{{dateformat 'u U' d}}",
            {"d": "2024-02-04T04:31:08.050Z"},
            "1707021068050 1707021068.05",
        ),
        ("{{dateformat 'u' d}}", {"d": "2024-02-04"}, "1707004800000"),
    ],
)
def test_helper_renders_like_handlebars_js(template, data, expected):
    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template(template), data
    )

    assert rendered == expected


def test_now_is_an_iso_timestamp_in_utc():
    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template("{{_now_}}"), {}
    )

    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", rendered)


def test_uuid_is_a_random_version_4_uuid():
    template = compile_handlebars_template("{{_uuid_}}")

    first = eval_compiled_handlebars_template(template, {})
    second = eval_compiled_handlebars_template(template, {})

    assert uuid.UUID(first).version == 4
    assert first != second


def test_dateformat_accepts_now_as_subexpression():
    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template("{{dateformat 'Y' (_now_)}}"), {}
    )

    assert re.fullmatch(r"\d{4}", rendered)


@pytest.mark.parametrize(
    "template, expected",
    [
        ("{{pageUrl 'Item:OSW01'}}", "/wiki/Item:OSW01"),
        ("{{pageUrl 'A&B c+d?'}}", "/wiki/A%26B_c%2Bd%3F"),
        ("{{pageUrl 'Item:OSW01#OSW02'}}", "/wiki/Item:OSW01#OSW02"),
        (
            "{{{fileUrl 'A&B.png' 100 50}}}",
            "/w/index.php?title=Special:Redirect/file/A%26B.png&width=100&height=50",
        ),
        # double braces escape the '&' of the query, in Handlebars.js as well
        (
            "{{fileUrl 'A.png' 100 50}}",
            "/w/index.php?title=Special:Redirect/file/A.png&amp;width=100&amp;height=50",
        ),
        ("{{pageUrl ''}}", ""),
    ],
)
def test_page_and_file_url_follow_mw_util_get_url(template, expected):
    """mw.util.getUrl() with $wgArticlePath /wiki/$1 and $wgScript /w/index.php,
    the configuration of OpenSemanticLab. The example of fileUrl is the one in
    MwJson_editor.js."""
    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template(template), {}
    )

    assert rendered == expected


@pytest.mark.parametrize(
    "template, data, expected",
    [
        ("[{{dateformat 'Y-m-d' x}}]", {}, "[0NaN-aN-aN]"),
        ("[{{dateformat 'Y-m-d' x}}]", {"x": ""}, "[0NaN-aN-aN]"),
        ("[{{dateformat 'Y-m-d' x}}]", {"x": "not a date"}, "[0NaN-aN-aN]"),
        (
            "[{{dateformat 'Y-m-d D l M F K h G' x}}]",
            {"x": "garbage"},
            "[0NaN-aN-aN     AM 12 12]",
        ),
        ("[{{dateformat 'Y-m-d' x}}]", {"x": "2024-02-04T04:31:08"}, "[2024-02-04]"),
        ("[{{patternformat '00.00' x}}]", {"x": "abc"}, "[aN.undefined]"),
        ("[{{patternformat '00.00' x}}]", {"x": "Infinity"}, "[ty.undefined]"),
        ("[{{patternformat '.00' x}}]", {"x": "abc"}, "[NaN]"),
        ("[{{#split '/' x}}a/b/c{{/split}}]", {"x": "abc"}, "[]"),
        ("[{{#split '/' x}}a/b/c{{/split}}]", {"x": 1}, "[b]"),
        ("[{{#substring x 2}}abcdef{{/substring}}]", {"x": "abc"}, "[ab]"),
        ("[{{#substring 2 x}}abcdef{{/substring}}]", {}, "[cdef]"),
        ("[{{#substring 1 x}}abcdef{{/substring}}]", {"x": "Infinity"}, "[bcdef]"),
        ('[{{#substring x ""}}abcdef{{/substring}}]', {"x": "-Infinity"}, "[abcdef]"),
        ("[{{calc x '+' 1}}]", {"x": "1_000"}, "[2]"),
        ("[{{calc x '+' 1}}]", {"x": "inf"}, "[NaN]"),
        ("[{{#when x 'gt' 0}}T{{else}}F{{/when}}]", {"x": "nan"}, "[F]"),
        ("[{{#when x 'eq' 255}}T{{else}}F{{/when}}]", {"x": "0xff"}, "[T]"),
        ("[{{#when x 'eq' 16}}T{{else}}F{{/when}}]", {"x": "0x1_0"}, "[F]"),
        ("[{{#when x 'eq' -1}}T{{else}}F{{/when}}]", {"x": "0x-1"}, "[F]"),
        ("[{{#when x 'eq' 0}}T{{else}}F{{/when}}]", {"x": "0x"}, "[F]"),
        ("[{{#when x 'eq' 1000}}T{{else}}F{{/when}}]", {"x": "1e3"}, "[T]"),
        ("[{{#when x 'eq' 0}}T{{else}}F{{/when}}]", {"x": "  "}, "[T]"),
        ("[{{calc 1 '/' 3}}]", {}, "[0.3333333333333333]"),
    ],
)
def test_review_edge_cases_render_like_handlebars_js(template, data, expected):
    """Cases from the review of https://github.com/OpenSemanticLab/osw-python/pull/257:
    an invalid or missing date, NaN and Infinity in patternformat, split and
    substring, an undefined end of substring, and Number() of strings like
    '0xff' or 'inf'. Where Handlebars.js renders, the helpers render the same
    and do not raise. Expected: Handlebars.js 4 with the helper source of
    MwJson_editor.js. Not covered: a literal like 1e-7, which Handlebars.js
    reads as a path to an undefined field and pybars does not compile."""
    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template(template), data
    )

    assert rendered == expected


def test_dateformat_with_z_on_an_invalid_date_raises_like_to_iso_string():
    """toISOString() throws on an Invalid Date, so the form editor fails too."""
    with pytest.raises(ValueError):
        eval_compiled_handlebars_template(
            compile_handlebars_template("{{dateformat 'Z' x}}"), {"x": "no date"}
        )
