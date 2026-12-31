"""Schema templates must render values like Handlebars.js in the form editor.

pybars rendered a list with its Python repr, so a CharacteristicType property
with "range": ["Category:X"] got the range "['Category:X']" from store_entity()
and "Category:X" from the wiki form editor. The expected strings are the output
of Handlebars.js 4 for the same template and data.
"""

import json

import pytest

from osw.utils.templates import (
    compile_handlebars_template,
    eval_compiled_handlebars_template,
)

TEMPLATE = "[{{{v}}}] [{{v}}] {{#if v}}T{{else}}F{{/if}} {{#each v}}<{{{.}}}>{{/each}}"


@pytest.mark.parametrize(
    "value, expected",
    [
        (["A"], "[A] [A] T <A>"),
        (1.0, "[1] [1] T "),
        (["A", "B"], "[A,B] [A,B] T <A><B>"),
        ([], "[] [] F "),
        ([True, None], "[true,] [true,] T <true><>"),
        ([[1, 2], 3], "[1,2,3] [1,2,3] T <1,2><3>"),
        ([1.0, 2.5], "[1,2.5] [1,2.5] T <1><2.5>"),
        (True, "[true] [true] T "),
        (None, "[] [] F "),
    ],
)
def test_values_render_like_handlebars_js(value, expected):
    template = compile_handlebars_template(TEMPLATE)

    assert eval_compiled_handlebars_template(template, {"v": value}) == expected


def test_list_valued_range_renders_like_the_form_editor():
    template = compile_handlebars_template(
        '{"range": "{{{range}}}", "n": {{#each range}}{{@index}}{{/each}}}'
    )

    rendered = eval_compiled_handlebars_template(
        template, {"range": ["Category:OSW2cfa957f5e824cf38da52d547cebe73d"]}
    )

    assert json.loads(rendered) == {
        "range": "Category:OSW2cfa957f5e824cf38da52d547cebe73d",
        "n": 0,
    }


@pytest.mark.parametrize(
    "template, expected",
    [
        ("{{{description.[0].text}}}", "first"),
        ("{{{description.[1].text}}}", ""),
        ("{{{description.length}}}", "1"),
        ("{{#with description.[0]}}{{{text}}}{{/with}}", "first"),
    ],
)
def test_paths_into_a_list_resolve(template, expected):
    data = {"description": [{"text": "first"}]}

    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template(template), data
    )

    assert rendered == expected


def test_the_data_passed_in_is_not_modified():
    data = {"v": ["A"], "nested": {"w": ["B"]}}

    eval_compiled_handlebars_template(compile_handlebars_template("{{{v}}}"), data)

    assert type(data["v"]) is list
    assert type(data["nested"]["w"]) is list


@pytest.mark.parametrize(
    "template, data, expected",
    [
        ("{{#v}}<{{.}}>{{/v}}", {"v": ["A", "B"]}, "<A><B>"),
        ("{{#v}}<{{.}}>{{else}}none{{/v}}", {"v": []}, "none"),
        ("{{#v}}<{{.}}>{{/v}}", {"v": "abc"}, "<abc>"),
        ("[{{{v.count}}}]", {"v": ["A"]}, "[]"),
        ("[{{{v.pop}}}]", {"v": ["A"]}, "[]"),
        ("[{{{v.[3]}}}]", {"v": ["A"]}, "[]"),
        ("[{{{v.length}}}]", {"v": ["A", "B"]}, "[2]"),
        ("[{{{v}}}]", {"v": 1e-07}, "[1e-7]"),
        ("[{{{v}}}]", {"v": [1e-07, 0.5]}, "[1e-7,0.5]"),
        ("[{{{v}}}]", {"v": 1e-05}, "[0.00001]"),
        ("[{{{v}}}]", {"v": 1e21}, "[1e+21]"),
        ("[{{{v}}}]", {"v": 1.2345678901234568e20}, "[123456789012345680000]"),
        ("[{{{v}}}]", {"v": -2.5e-08}, "[-2.5e-8]"),
        ("[{{{v}}}]", {"v": 0.1}, "[0.1]"),
    ],
)
def test_review_cases_render_like_handlebars_js(template, data, expected):
    """Cases from the review of https://github.com/OpenSemanticLab/osw-python/pull/252:
    a section block over a list loops, a name that is no index or length renders
    empty instead of a list method, an index past the end renders empty, and a
    float renders like a JavaScript number. Expected: Handlebars.js 4."""
    rendered = eval_compiled_handlebars_template(
        compile_handlebars_template(template), data
    )

    assert rendered == expected
