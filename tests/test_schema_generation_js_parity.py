"""Reference cases of the schema generation, ported from the wiki form editor.

store_entity() regenerates the jsonschema slot of a Category page the same way
the form editor does on save. The reference implementation is
osl.util.postProcessPage in PageBot.js of
mediawiki-extensions-OpenSemanticLab:
https://github.com/OpenSemanticLab/mediawiki-extensions-OpenSemanticLab/blob/e19619c/modules/ext.OpenSemanticLab.forms/PageBot.js#L375-L757

Each test below names the reference behaviour it pins. The known deviations are
pinned as well, so that a change to them is a deliberate one.
"""

import json

import pytest

from osw.core import (
    AddOverwriteClassOptions,
    apply_generated_jsonld_context,
    is_generated_schema_reference,
    remove_generated_schema_section,
    strip_root_identity_members,
    strip_root_members_equal_to_generated,
)
from tests.schema_harness import (
    GEN_POINTER,
    category,
    characteristic,
    make_store,
)


@pytest.fixture
def store(monkeypatch):
    return make_store(monkeypatch)


# ---------------------------------------------------------------------------
# remove_generated_schema_section: the "reset generated content" block
# ---------------------------------------------------------------------------


def test_remove_generated_section_drops_section_and_allof_pointer():
    schema = {
        "title": "hand",
        "allOf": [{"$ref": "/wiki/Category:Parent?action=raw"}, {"$ref": GEN_POINTER}],
        "$defs": {"generated": {"type": "object"}, "manual": {"type": "string"}},
    }

    remove_generated_schema_section(schema)

    assert "generated" not in schema["$defs"]
    assert schema["$defs"]["manual"] == {"type": "string"}
    assert schema["allOf"] == [{"$ref": "/wiki/Category:Parent?action=raw"}]


def test_remove_generated_section_drops_root_ref_pointer():
    """generate_root_ref=True puts the pointer in the root $ref, not in allOf.

    PageBot.js removes that form too. Leaving it behind pointed the schema at a
    $defs entry that had just been deleted.
    """
    schema = {"$ref": GEN_POINTER, "$defs": {"generated": {"type": "object"}}}

    remove_generated_schema_section(schema)

    assert "$ref" not in schema
    assert "generated" not in schema["$defs"]


def test_remove_generated_section_keeps_a_foreign_root_ref():
    schema = {"$ref": "#/$defs/manual", "$defs": {"generated": {}, "manual": {}}}

    remove_generated_schema_section(schema)

    assert schema["$ref"] == "#/$defs/manual"


@pytest.mark.parametrize("stored", ["a string", ["a", "list"], 5])
def test_remove_generated_section_tolerates_a_non_dict_slot(stored):
    """A jsonschema slot is not guaranteed to hold an object.

    get_slot_content() returns whatever the slot holds, and a slot stored with a
    non-json content model gives a string. Raising here aborted the whole
    store_entity() call.
    """
    assert remove_generated_schema_section(stored) == stored


def test_remove_generated_section_uses_the_given_keys():
    schema = {"defs": {"gen": {}}, "allOf": [{"$ref": "#/defs/gen"}]}

    remove_generated_schema_section(schema, def_key="defs", gen_def_key="gen")

    assert schema["defs"] == {}
    assert schema["allOf"] == []


# ---------------------------------------------------------------------------
# apply_generated_jsonld_context: the @context contract
# https://github.com/OpenSemanticLab/mediawiki-extensions-OpenSemanticLab/issues/57
# ---------------------------------------------------------------------------

PARENT = "/wiki/Category:Parent?action=raw&slot=jsonschema"
SOFTWARE = "/wiki/Category:Software?action=raw&slot=jsonschema"
CHAR = "/wiki/Category:Char?action=raw&slot=jsonschema"


def test_context_switch_from_root_level_puts_references_before_manual():
    """The WebService case on the dev wiki.

    The parent context defines the prefix 'schema', the page maps a property of
    the same name. Appending the parent after the manual block let the prefix
    win and the property lost its SMW mapping. The manual block has to stay last.
    """
    manual = {"schema": "Property:HasUrlSchema", "url": "Property:HasUrl"}
    schema = {"@context": [manual]}

    apply_generated_jsonld_context(
        schema, [[SOFTWARE, {}]], had_generated_section=False
    )

    assert schema["@context"] == [SOFTWARE, {}, manual]


def test_context_added_characteristic_goes_before_the_manual_entries():
    manual = {"a": {"@id": "Property:HasA", "@type": "@id"}}
    schema = {"@context": [PARENT, {"a": "Property:HasA"}, manual]}

    apply_generated_jsonld_context(
        schema,
        [[PARENT, CHAR, {"a": "Property:HasA", "c": "Property:HasC"}]],
        had_generated_section=True,
    )

    assert schema["@context"] == [
        PARENT,
        CHAR,
        {"a": "Property:HasA", "c": "Property:HasC"},
        manual,
    ]


def test_context_removed_characteristic_and_its_terms_disappear():
    manual = {"m": "Property:HasM"}
    schema = {"@context": [PARENT, CHAR, {"a": "x", "c": "y"}, manual]}

    apply_generated_jsonld_context(
        schema, [[PARENT, {"a": "x"}]], had_generated_section=True
    )

    assert schema["@context"] == [PARENT, {"a": "x"}, manual]


def test_context_first_object_belongs_to_the_generator():
    """A manual mapping in the first object is replaced, it has to go into a
    later object."""
    schema = {"@context": [PARENT, {"a": "Property:HasA", "x": "Property:MyX"}]}

    apply_generated_jsonld_context(
        schema, [[PARENT, {"a": "Property:HasA"}]], had_generated_section=True
    )

    assert schema["@context"] == [PARENT, {"a": "Property:HasA"}]


def test_context_manual_strings_after_the_first_object_stay():
    external = "https://example.org/context.jsonld"
    schema = {"@context": [PARENT, {}, external, {"m": "Property:HasM"}]}

    apply_generated_jsonld_context(schema, [[PARENT, {}]], had_generated_section=True)

    assert schema["@context"] == [PARENT, {}, external, {"m": "Property:HasM"}]


def test_context_merges_the_contexts_of_several_templates():
    schema = {}

    apply_generated_jsonld_context(
        schema,
        [[PARENT, {"a": "x"}], [PARENT, CHAR, {"b": "y"}]],
        had_generated_section=False,
    )

    assert schema["@context"] == [PARENT, CHAR, {"a": "x", "b": "y"}]


def test_context_keeps_a_hand_written_external_context_in_its_place():
    """Review of #256: only a wiki schema reference counts as generated."""
    external = "https://schema.org/"

    schema = {"@context": external}
    apply_generated_jsonld_context(schema, [[PARENT, {}]], had_generated_section=False)
    assert schema["@context"] == [external, PARENT, {}]

    schema = {"@context": [CHAR, external, {"a": "x"}]}
    apply_generated_jsonld_context(
        schema, [[PARENT, {"a": "y"}]], had_generated_section=True
    )
    assert schema["@context"] == [PARENT, external, {"a": "y"}]


def test_context_without_any_template_context_drops_the_stale_entries():
    """Review of #256: the rebuild also runs with no template context."""
    manual = {"m": "Property:HasM"}
    schema = {"@context": [CHAR, {"c": "Property:HasC"}, manual]}

    apply_generated_jsonld_context(schema, [], had_generated_section=True)

    assert schema["@context"] == [{}, manual]


def test_context_drops_a_reference_the_manual_part_repeats():
    manual = {"m": "Property:HasM"}
    schema = {"@context": [PARENT, {}, PARENT, manual]}

    apply_generated_jsonld_context(schema, [[PARENT, {}]], had_generated_section=True)

    assert schema["@context"] == [PARENT, {}, manual]


def test_context_warns_about_a_manual_mapping_in_the_first_object(caplog):
    schema = {"@context": [PARENT, {"a": "x", "mine": "Property:MyX"}]}

    with caplog.at_level("WARNING", logger="osw.core"):
        apply_generated_jsonld_context(
            schema, [[PARENT, {"a": "x"}]], had_generated_section=True
        )

    assert "mine" in caplog.text


def test_a_save_without_template_context_drops_stale_mappings(store):
    """No template emits a context, the old generated mappings still go."""
    manual = {"m": "Property:HasM"}
    stored = {
        "title": "hand",
        "@context": [CHAR, {"c": "Property:HasC"}, manual],
        "allOf": [{"$ref": GEN_POINTER}],
        "$defs": {"generated": {"type": "object"}},
    }
    template = '{"title": "{{name}}", "type": "object"}'

    schema = store(characteristic(), template, stored)

    assert schema["@context"] == [{}, manual]


@pytest.mark.parametrize(
    "context, had_generated_section, expected",
    [
        (PARENT, False, [PARENT, {}]),
        ({"m": "x"}, False, [PARENT, {}, {"m": "x"}]),
        ({"g": "x"}, True, [PARENT, {}]),
        (None, True, [PARENT, {}]),
    ],
)
def test_context_string_object_or_missing_counts_as_one_entry(
    context, had_generated_section, expected
):
    schema = {"@context": context} if context is not None else {}

    apply_generated_jsonld_context(schema, [[PARENT, {}]], had_generated_section)

    assert schema["@context"] == expected


# ---------------------------------------------------------------------------
# strip_root_identity_members
# ---------------------------------------------------------------------------


def test_strip_retires_the_identity_of_a_copied_category():
    """The reference case from PageBot.js: a copied category.

    A member at root takes precedence over the same member pulled in through
    allOf, so the root copy of uuid and the 'default' of type typed instances as
    the source category. The siblings on the same object are hand written and
    have to survive.
    """
    root = {
        "uuid": "source-uuid",
        "properties": {
            "type": {
                "default": ["Category:Source"],
                "items": {"type": "string"},
                "minItems": 1,
            },
            "hand": {"type": "string"},
        },
    }
    generated = {
        "uuid": "copy-uuid",
        "properties": {"type": {"default": ["Category:Copy"]}},
    }

    assert strip_root_identity_members(root, generated) is True
    assert "uuid" not in root
    assert root["properties"]["type"] == {"items": {"type": "string"}, "minItems": 1}
    assert root["properties"]["hand"] == {"type": "string"}


def test_strip_drops_containers_that_only_held_the_type_default():
    root = {"properties": {"type": {"default": ["Category:X"]}}}
    generated = {"properties": {"type": {"default": ["Category:X"]}}}

    assert strip_root_identity_members(root, generated) is True
    assert "properties" not in root


def test_strip_keeps_a_partial_override_of_a_generated_property():
    """Issue 60: a root definition overrides a generated one, also partially.

    The real case is CyclingDataRow, whose root sets the PascalCase title
    'StepType' of a generated property to name the generated enum class.
    https://github.com/OpenSemanticLab/mediawiki-extensions-OpenSemanticLab/issues/60
    """
    root = {
        "title": "X",
        "type": "object",
        "required": ["type"],
        "properties": {
            "step_type": {"title": "StepType", "type": "string"},
            "hand": {"type": "string"},
        },
        "allOf": [{"$ref": GEN_POINTER}],
    }
    generated = {
        "type": "object",
        "required": ["type"],
        "allOf": [{"$ref": "/wiki/Category:Parent?action=raw"}],
        "properties": {"step_type": {"title": "step_type", "type": "string"}},
    }
    before = json.loads(json.dumps(root))

    assert strip_root_identity_members(root, generated) is False
    assert root == before


def test_strip_removes_root_allof_refs_the_generated_section_repeats():
    """allOf is a conjunction, so a root copy of a generated parent ref adds
    nothing, but it keeps the parent after it was removed from subclass_of."""
    parent = {"$ref": "/wiki/Category:Parent?action=raw"}
    mixin = {"$ref": "/wiki/Category:Mixin?action=raw"}
    root = {"allOf": [parent, mixin, {"$ref": GEN_POINTER}]}

    assert strip_root_identity_members(root, {"allOf": [parent]}) is True
    assert root["allOf"] == [mixin, {"$ref": GEN_POINTER}]


def test_strip_keeps_the_identity_the_generated_section_does_not_define():
    root = {"uuid": "own", "properties": {"type": {"default": ["Category:X"]}}}

    assert strip_root_identity_members(root, {"properties": {"p": {}}}) is False
    assert root["uuid"] == "own"
    assert root["properties"]["type"]["default"] == ["Category:X"]


# ---------------------------------------------------------------------------
# store_entity(): the generation as a whole
# ---------------------------------------------------------------------------


def test_partial_generation_failure_keeps_the_stored_schema(store):
    """One template renders, a later one fails: nothing may be written.

    The form editor aborts the save when any template fails. Writing the part
    that did render replaced the stored generated section with a fragment, so a
    transient failure of one template silently dropped the rest of the schema.
    """
    stored = {
        "title": "hand",
        "allOf": [{"$ref": GEN_POINTER}],
        "$defs": {"generated": {"type": "object", "required": ["type"]}},
    }
    good = '{"properties": {"from_parent": {"type": "string"}}}'
    broken = '{"title": {{name}}'  # not valid JSON

    schema = store(characteristic(), broken, stored, parent_template=good)

    assert schema == stored


def test_full_generation_applies_every_template(store):
    """The counterpart: with both templates valid, both are applied."""
    good = '{"properties": {"from_parent": {"type": "string"}}}'
    template = '{"title": "{{name}}", "properties": {"own": {"type": "number"}}}'

    schema = store(characteristic(), template, None, parent_template=good)

    generated = schema["$defs"]["generated"]
    assert generated["properties"]["from_parent"] == {"type": "string"}
    assert generated["properties"]["own"] == {"type": "number"}


@pytest.mark.parametrize("definitions", [True, False])
def test_a_non_dict_stored_slot_is_replaced(store, definitions):
    """A malformed jsonschema slot must not abort the upload of the entity."""
    entity = characteristic() if definitions else category()
    template = '{"title": "{{name}}", "type": "object"}'

    schema = store(entity, template, "this slot is not an object")

    assert isinstance(schema, dict)
    assert schema["title"] == entity.name


def test_replace_remote_does_not_merge_into_the_remote_schema(store):
    """'replace remote' removes what is not in the local entity.

    The policy leaves the remote jsonschema slot on the page object, so the
    regeneration merged the new schema into the stale remote one. A page with a
    corrupted schema could then not be repaired by storing it again.
    """
    stored = {"title": "hand", "properties": {"stale": {"type": "string"}}}
    template = '{"title": "{{name}}", "properties": {"gen": {"type": "number"}}}'

    schema = store(
        category(),
        template,
        stored,
        overwrite=AddOverwriteClassOptions.replace_remote,
        offline=False,
    )

    assert "stale" not in schema["properties"]
    assert schema["properties"]["gen"] == {"type": "number"}


def test_root_level_second_save_with_a_changed_template_unions(store):
    """Known deviation, shared with the form editor.

    ROOT_LEVEL mode merges into the stored schema and merge_deep() concatenates
    arrays. Nothing marks which root members the last generation wrote, so an
    entry a later template no longer produces cannot be told from a hand written
    one and stays. The form editor behaves the same way. Pinned here so that a
    change is a deliberate one.
    """
    first_template = '{"title": "{{name}}", "required": ["gen"]}'
    second_template = '{"title": "{{name}}", "required": ["other"]}'

    first = store(category(), first_template, None)
    assert first["required"] == ["gen"]

    second = store(category(), second_template, first)

    assert second["required"] == ["gen", "other"]


@pytest.mark.parametrize(
    "entry, generated",
    [
        (
            "/wiki/Category:OSW0e7fab2262fb4427ad0fa454bc868a0d?action=raw&slot=jsonschema",
            True,
        ),
        # single characters osw-python rendered from a string subclass_of
        ("/wiki/d?action=raw&slot=jsonschema", True),
        ("/wiki/?action=raw&slot=jsonschema", True),
        # hand written: a fragment, another query, an external context
        (
            "/wiki/Category:OSWd2520fa016844e01af0097a85bb25b25?action=raw&slot=jsonschema"
            "#/properties/prefix_units/items",
            False,
        ),
        ("/wiki/JsonSchema:Label?action=raw", False),
        ("https://schema.org/", False),
        ("Category:OSW0e7fab2262fb4427ad0fa454bc868a0d", False),
    ],
)
def test_generated_reference_is_the_form_the_templates_write(entry, generated):
    """Cases from the Category pages of the dev wiki."""
    assert is_generated_schema_reference(entry) is generated


def test_context_drops_junk_references_wherever_they_stand():
    """ClassA on the dev wiki held 43 of them, before and after its first object."""
    manual = {"m": "Property:HasM"}
    schema = {
        "@context": [
            "/wiki/d?action=raw&slot=jsonschema",
            {},
            "/wiki/c?action=raw&slot=jsonschema",
            manual,
        ]
    }

    apply_generated_jsonld_context(schema, [[PARENT, {}]], had_generated_section=True)

    assert schema["@context"] == [PARENT, {}, manual]


def test_context_keeps_a_reference_with_a_fragment():
    fragment = PARENT + "#/properties/units/items"
    schema = {"@context": [PARENT, fragment, {}]}

    apply_generated_jsonld_context(schema, [[PARENT, {}]], had_generated_section=True)

    assert schema["@context"] == [PARENT, fragment, {}]


def test_definitions_section_save_keeps_a_root_override(store):
    """A save in definitions section mode keeps a partial root override.

    The removed general strip deleted it, so the override had no effect after
    the next save. See issue 60.
    """
    stored = {
        "title": "hand",
        "allOf": [{"$ref": GEN_POINTER}],
        "properties": {"step_type": {"title": "StepType"}},
        "$defs": {"generated": {"properties": {"step_type": {"title": "step_type"}}}},
    }
    template = (
        '{"title": "{{name}}",'
        ' "properties": {"step_type": {"title": "step_type", "type": "string"}}}'
    )

    schema = store(characteristic(), template, stored)

    assert schema["properties"]["step_type"] == {"title": "StepType"}
    assert schema["$defs"]["generated"]["properties"]["step_type"]["title"] == (
        "step_type"
    )


# ---------------------------------------------------------------------------
# strip_root_members_equal_to_generated: the one save into the new layout
# ---------------------------------------------------------------------------


def test_equal_strip_removes_the_root_copy_of_the_template_output():
    """Before the definitions section layout the templates wrote to the root."""
    root = {
        "type": "object",
        "uuid": "u",
        "required": ["type", "hand"],
        "properties": {"type": {"default": ["Category:X"]}, "hand": {"type": "string"}},
    }
    generated = {
        "type": "object",
        "uuid": "u",
        "required": ["type"],
        "properties": {"type": {"default": ["Category:X"]}},
    }

    assert strip_root_members_equal_to_generated(root, generated) is True
    assert root == {"required": ["hand"], "properties": {"hand": {"type": "string"}}}


def test_equal_strip_keeps_a_value_that_differs():
    """A differing value cannot be told from a deliberate override."""
    root = {"properties": {"step_type": {"title": "StepType"}}}
    generated = {"properties": {"step_type": {"title": "step_type"}}}

    assert strip_root_members_equal_to_generated(root, generated) is False
    assert root == {"properties": {"step_type": {"title": "StepType"}}}


def test_equal_strip_compares_arrays_element_by_element():
    """The readers union arrays, so a single entry is the unit."""
    root = {"defaultProperties": ["type", "hand"], "required": ["type"]}
    generated = {"defaultProperties": ["type"], "required": ["type"]}

    assert strip_root_members_equal_to_generated(root, generated) is True
    assert root == {"defaultProperties": ["hand"]}


def test_equal_strip_skips_the_members_promoted_to_root():
    root = {"title": "T", "description": "D", "@context": [{"a": "x"}]}
    generated = {"title": "T", "description": "D", "@context": [{"a": "x"}]}

    assert strip_root_members_equal_to_generated(root, generated) is False
    assert root["title"] == "T"


def test_a_save_into_the_definitions_layout_drops_the_root_copy(store):
    """The copy is removed once, on the save that creates $defs/generated."""
    stored = {
        "title": "hand",
        "type": "object",
        "required": ["type", "hand"],
        "properties": {"gen": {"type": "number"}, "hand": {"type": "string"}},
    }
    template = (
        '{"title": "{{name}}", "type": "object", "required": ["type"],'
        ' "properties": {"gen": {"type": "number"}}}'
    )

    schema = store(characteristic(), template, stored)

    assert schema["required"] == ["hand"]
    assert schema["properties"] == {"hand": {"type": "string"}}
    assert schema["$defs"]["generated"]["properties"]["gen"] == {"type": "number"}


def test_a_later_save_keeps_the_root(store):
    """With a generated section already present the root is left alone."""
    stored = {
        "title": "hand",
        "allOf": [{"$ref": GEN_POINTER}],
        "required": ["hand"],
        "properties": {"gen": {"type": "number"}},
        "$defs": {"generated": {"properties": {"gen": {"type": "number"}}}},
    }
    template = '{"title": "{{name}}", "properties": {"gen": {"type": "number"}}}'

    schema = store(characteristic(), template, stored)

    assert schema["properties"] == {"gen": {"type": "number"}}
    assert schema["required"] == ["hand"]


def test_equal_strip_does_not_take_true_for_one():
    """JSON-strict like mwjson.util.deepEqual: 1 and true differ in JavaScript."""
    root = {"x": 1, "y": [1]}

    assert (
        strip_root_members_equal_to_generated(root, {"x": True, "y": [True]}) is False
    )
    assert root == {"x": 1, "y": [1]}


def test_strip_keeps_an_allof_entry_with_hand_written_keys():
    """Review of https://github.com/OpenSemanticLab/osw-python/pull/251: only a
    bare {"$ref": ...} that the generated section repeats is removed."""
    parent = "/wiki/Category:Parent?action=raw"
    root = {"allOf": [{"$ref": parent, "title": "Parent"}, {"$ref": parent}]}

    assert strip_root_identity_members(root, {"allOf": [{"$ref": parent}]}) is True
    assert root["allOf"] == [{"$ref": parent, "title": "Parent"}]
