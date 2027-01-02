from __future__ import annotations

import ast
import importlib
import json
import logging
import os
import pathlib
import re
import warnings
from copy import deepcopy
from enum import Enum
from time import sleep
from typing import Any, Dict, List, Optional, Type, Union, overload
from uuid import UUID, uuid4

import black
import datamodel_code_generator
import isort
import rdflib
from jsonpath_ng.ext import parse
from mwclient.client import Site
from oold.backend.interface import (
    Backend,
    ResolveParam,
    ResolveResult,
    SetBackendParam,
    SetResolverParam,
    StoreParam,
    StoreResult,
    set_backend,
    set_resolver,
)
from oold.generator import Generator
from oold.model.v1 import _types as oold_type_registry
from oold.utils.codegen import OOLDJsonSchemaParser
from opensemantic.v1 import OswBaseModel
from pydantic import PydanticDeprecatedSince20
from pydantic.v1 import BaseModel, Field, PrivateAttr, create_model, validator
from pyld import jsonld

import osw.model.entity as model
from osw.defaults import params as default_params
from osw.utils.code_postprocessing import (
    remove_constraints_from_forward_refs,
    resolve_osw_id_type_hints,
)
from osw.utils.oold import (
    AggregateGeneratedSchemasParam,
    AggregateGeneratedSchemasParamMode,
    aggregate_generated_schemas,
    escape_json_strings,
    merge_deep,
    merge_generated_definitions,
)
from osw.utils.templates import (
    compile_handlebars_template,
    eval_compiled_handlebars_template,
)
from osw.utils.util import parallelize
from osw.utils.wiki import (
    get_full_title,
    get_namespace,
    get_osw_id,
    get_title,
    is_empty,
    namespace_from_full_title,
    remove_empty,
    title_from_full_title,
)
from osw.utils.wiki import (
    get_uuid as get_uuid_from_osw_id,
)
from osw.wiki_tools import SearchParam
from osw.wtsite import WtPage, WtSite

_logger = logging.getLogger(__name__)


def get_model_dir_path() -> str:
    """The directory the fetched json schemas are written to"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "model")


def write_schema_stub(model_dir_path: str, schema_name: str) -> str:
    """Writes an empty schema, so a $ref pointing at it still resolves

    A $ref is rewritten to a local file name before the page it names is
    fetched. When that page turns out not to exist, nothing writes the file,
    and datamodel-code-generator later fails with FileNotFoundError far away
    from the cause. An empty schema keeps generation going, and the reason is
    reported in the FetchSchemaResult instead.
    """
    schema_path = os.path.join(model_dir_path, schema_name + ".json")
    os.makedirs(os.path.dirname(schema_path), exist_ok=True)
    with open(schema_path, "w", encoding="utf-8") as f:
        f.write("{}")
    return schema_path


def collect_messages(
    target: Optional[List[str]], source: Optional[List[str]]
) -> Optional[List[str]]:
    """Adds the messages in source to target, skipping duplicates

    _FetchSchemaParam is copied shallowly for a recursive fetch, so target and
    source can be the very same list. That case is already merged and is left
    alone rather than iterated while being appended to.
    """
    if not source or target is source:
        return target
    if target is None:
        target = []
    for message in source:
        if message not in target:
            target.append(message)
    return target


def remove_unserializable_default_sentinels(content: str) -> str:
    """Replaces defaults that repr a datamodel-code-generator sentinel object

    datamodel-code-generator uses a bare `UNDEFINED = object()` sentinel with
    `is` identity checks. oold's merge_deep deep-copies schema dicts during
    allOf composition, which clones that sentinel into a look-alike object,
    defeating the identity guard, so the generator reprs it into source as
    `default_factory=lambda :Foo.parse_obj(<object object at 0x...>)`, which
    is not valid Python.

    Based on oold.generator.Generator.generate(), but matching the factory
    expression itself rather than everything up to the next closing paren:
    oold's pattern consumes the paren belonging to `parse_obj(`, which leaves
    a dangling `)` behind whenever the sentinel is wrapped in a call.
    """
    return re.sub(
        r"default_factory=lambda\s*:\s*"
        r"(?:[\w.]+\(<object object at 0x[0-9a-fA-F]+>\)"
        r"|<object object at 0x[0-9a-fA-F]+>)",
        "default=None",
        content,
    )


def ensure_valid_python_source(content: str, path: str) -> None:
    """Raises a descriptive SyntaxError if content is not valid Python

    _fetch_schema writes the generated model to a file that is imported right
    after (or, for non-final calls, on the next process start). A corrupt
    write poisons every later import of osw.model.entity, and there is
    previously-valid content sitting at `path` that would otherwise still
    work. Validating before opening the file for writing means a bad
    generation leaves that previous, valid content in place instead.
    """
    try:
        ast.parse(content)
    except SyntaxError as e:
        offending_line = ""
        if e.lineno is not None:
            lines = content.splitlines()
            if 0 < e.lineno <= len(lines):
                offending_line = lines[e.lineno - 1]
        message = (
            f"Generated model for '{path}' is not valid Python: "
            f"{e.msg} (line {e.lineno}): {offending_line!r}"
        )
        _logger.error(message)
        raise SyntaxError(message) from e


def reload_module_or_restore(module, path: str, previous_content: str = None) -> None:
    """Reloads module, putting previous_content back if the import fails

    ast.parse only proves the generated model is syntactically valid. It can
    still fail at import time, e.g. on an undefined name or an error raised
    while a class body is executed. Restoring the previous file content keeps
    later imports of osw.model.entity working instead of leaving a module on
    disk that raises for the rest of the installation's lifetime.
    """
    try:
        importlib.reload(module)
    except Exception as e:
        _logger.error(f"Generated model at '{path}' failed to import: {e}")
        if previous_content is not None:
            _logger.error(f"Restoring the previous content of '{path}'")
            with open(path, "w", encoding="utf-8") as f:
                f.write(previous_content)
            try:
                importlib.reload(module)
            except Exception as restore_error:
                # do not mask the original failure, but make it obvious that
                # the module is now broken in memory as well
                _logger.error(
                    f"Restoring '{path}' did not make it importable again: "
                    f"{restore_error}"
                )
        raise


def read_file_if_exists(path: str) -> str:
    """Returns the content of path, or None if it does not exist yet"""
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return f.read()


SCHEMA_DEF_KEY = "$defs"
"""Keyword for schema definitions, see AggregateGeneratedSchemasParam.def_key"""
SCHEMA_GEN_DEF_KEY = "generated"
"""Key of the generated section, see AggregateGeneratedSchemasParam.gen_def_key"""


def remove_generated_schema_section(
    schema: Any,
    def_key: str = SCHEMA_DEF_KEY,
    gen_def_key: str = SCHEMA_GEN_DEF_KEY,
) -> Any:
    """Removes the generated section and every reference that points to it.

    aggregate_generated_schemas() merges into an existing generated section and
    merge_deep() concatenates arrays, so a stale 'required' entry or 'type' would
    survive every regeneration. Mirrors osl.util.postProcessPage in PageBot.js of
    mediawiki-extensions-OpenSemanticLab, which drops the allOf entry and, with
    generate_root_ref, the root $ref. Modifies schema in place and returns it.

    A schema that is not an object is returned unchanged. get_slot_content()
    returns whatever the slot holds, and a slot stored with a non-json content
    model gives a string, for which raising here aborted the whole upload.
    """
    if not isinstance(schema, dict):
        return schema
    gen_def_pointer = f"#/{def_key}/{gen_def_key}"
    defs = schema.get(def_key)
    if isinstance(defs, dict):
        defs.pop(gen_def_key, None)
    # generate_root_ref=True points the root $ref at the section instead of allOf
    if schema.get("$ref") == gen_def_pointer:
        del schema["$ref"]
    if isinstance(schema.get("allOf"), list):
        schema["allOf"] = [
            entry
            for entry in schema["allOf"]
            if not (isinstance(entry, dict) and entry.get("$ref") == gen_def_pointer)
        ]
    return schema


CATEGORY_CATEGORY_UUID = "89aafe6d-ae5a-4f29-97ff-df7736d4cab6"
CATEGORY_ENTITY_UUID = "ce353767-c628-45bd-9d88-d6eb3009aec0"
# the definitions section mode is selected when this template is in the list
CHARACTERISTIC_TYPE_TITLE = "Category:OSWffe74f291d354037b318c422591c5023"


def _title_from_schema_ref(ref: Any) -> Optional[str]:
    """Page title of a $ref to a category schema, None for any other $ref.

    Accepts '/wiki/Category:X?action=raw&slot=jsonschema' and
    '.../Special:SlotResolver/Category/X.slot_jsonschema.json'.
    """
    if not isinstance(ref, str) or ref.startswith("#"):
        return None
    path = ref.split("?")[0]
    match = re.search(r"/Special:SlotResolver/([^/]+)/(.+)\.slot_[a-z]+\.json$", path)
    if match:
        return f"{match.group(1)}:{match.group(2)}"
    match = re.search(r"/wiki/(Category:[^/]+)$", path)
    if match:
        return match.group(1)
    if re.fullmatch(r"Category:[^/]+", path):
        return path
    return None


def collect_category_template_titles(
    get_pages, meta_category_titles: List[str]
) -> List[str]:
    """Titles of the category templates the wiki form editor applies.

    Mirrors the editor: the schema of the meta categories is bundled, the uuid of
    every schema is collected after the schemas below it (allOf, oneOf, anyOf,
    definitions, $defs, every entry of properties and the items of each property
    are followed in this order, so the most generic schema comes first) and the
    result starts with Category:Category. A referenced schema is followed only
    at its first occurrence, like in a bundled schema.
    Category:Category and Category:Entity are not collected. Follows
    osl.util.postProcessPage (PageBot.js) with editor.jsonschema.subschemas_uuids
    (MwJson_schema.js, _preprocess) in mediawiki-extensions-OpenSemanticLab and
    mediawiki-extensions-MwJson. A '/wiki/<title>?action=raw' reference is
    followed only for category pages, e.g. '/wiki/JsonSchema:Label?action=raw'
    is not followed. A 'Special:SlotResolver' reference is followed for any page.

    Parameters
    ----------
    get_pages
        callable that returns the page objects for a list of titles
    meta_category_titles
        titles of the meta categories, e.g. ["Category:Category"]
    """
    templates = ["Category:Category"]
    schema_cache: Dict[str, dict] = {}
    visited = set()

    def schema_of(title: str) -> dict:
        if title not in schema_cache:
            schema = {}
            for page in get_pages([title]):
                if page.title == title:
                    schema = page.get_slot_content("jsonschema") or {}
            if not schema:
                _logger.warning(
                    f"No jsonschema found for {title}. Its templates are not "
                    "applied, which can select the wrong schema generation mode."
                )
            schema_cache[title] = schema
        return schema_cache[title]

    def walk(schema: Any) -> None:
        if not isinstance(schema, dict):
            return
        ref_title = _title_from_schema_ref(schema.get("$ref"))
        if ref_title is not None:
            # a bundled schema is included once, later refs point to it
            if ref_title not in visited:
                visited.add(ref_title)
                walk(schema_of(ref_title))
            return
        for key in ("allOf", "oneOf", "anyOf"):
            sub = schema.get(key)
            for entry in sub if isinstance(sub, list) else [sub]:
                walk(entry)
        for key in ("definitions", "$defs"):
            if isinstance(schema.get(key), dict):
                for entry in schema[key].values():
                    walk(entry)
        if isinstance(schema.get("properties"), dict):
            for entry in schema["properties"].values():
                walk(entry)
                if isinstance(entry, dict):
                    walk(entry.get("items"))
        uuid = schema.get("uuid")
        if uuid and uuid not in (CATEGORY_CATEGORY_UUID, CATEGORY_ENTITY_UUID):
            title = "Category:" + get_osw_id(uuid)
            if title not in templates:
                templates.append(title)

    for title in meta_category_titles:
        visited.add(title)
        walk(schema_of(title))
    return templates


_GENERATED_REFERENCE = re.compile(r"/wiki/[^?#]*\?action=raw&slot=jsonschema")


def is_generated_schema_reference(entry: Any) -> bool:
    """Whether an @context entry has the form a schema template writes.

    The templates write /wiki/<title>?action=raw&slot=jsonschema, also for a
    broken title, e.g. the single characters osw-python rendered from a string
    subclass_of before it iterated strings like Handlebars.js. Any other string,
    including a reference with a fragment, is hand written.
    """
    return isinstance(entry, str) and _GENERATED_REFERENCE.fullmatch(entry) is not None


def apply_generated_jsonld_context(
    schema: dict, generated_contexts: List[Any], had_generated_section: bool
) -> None:
    """Replaces the generated part of the root @context, keeps the manual part.

    Port of osl.util.applyGeneratedJsonLdContext in PageBot.js. JSON-LD needs
    the @context at the root, so the generated and the manual entries share one
    array. Contract: the generated entries come first, the parent and
    characteristic schema references followed by the generated object, which is
    the first object of the array. Every entry after it is manual. A later term
    definition replaces an earlier one, so the manual entries override the
    generated ones, like every other root member overrides $defs/generated.

    The generated prefix, up to and including the first object, is rebuilt from
    generated_contexts on every save. Only a string of the form the templates
    write counts as generated (is_generated_schema_reference), wherever it
    stands: it is removed and the new references take the place of the first
    old one. Any other string, e.g. a hand-written "https://schema.org/", is
    manual and stays in its place. Without a generated section the schema was never generated
    in this layout: its first object is manual and is kept. A string or object
    @context counts as an array with one entry. Modifies schema in place.
    """
    existing = schema.get("@context")
    if isinstance(existing, list):
        entries = existing
    else:
        entries = [existing] if existing else []
    first_object = next(
        (i for i, entry in enumerate(entries) if isinstance(entry, dict)), None
    )
    if first_object is None:
        prefix, manual = entries, []
    elif had_generated_section:
        prefix, manual = entries[:first_object], entries[first_object + 1 :]
        dropped = set(entries[first_object]) - {
            key
            for context in generated_contexts
            for entry in (context if isinstance(context, list) else [context])
            if isinstance(entry, dict)
            for key in entry
        }
        if dropped:
            _logger.warning(
                "@context mappings in the generated object that no template "
                f"produces are replaced: {sorted(dropped)}. A manual mapping "
                "belongs in an object after the first one."
            )
    else:
        prefix, manual = entries[:first_object], entries[first_object:]

    references: List[str] = []
    generated_object: dict = {}
    for context in generated_contexts:
        for entry in context if isinstance(context, list) else [context]:
            if isinstance(entry, dict):
                generated_object = merge_deep(generated_object, entry)
            elif entry and entry not in references:
                references.append(entry)

    rebuilt: List[Any] = []
    placed = False
    for entry in prefix:
        if is_generated_schema_reference(entry):
            if not placed:
                rebuilt.extend(references)
                placed = True
        else:
            rebuilt.append(entry)
    if not placed:
        rebuilt.extend(references)
    manual = [entry for entry in manual if not is_generated_schema_reference(entry)]
    schema["@context"] = [*rebuilt, generated_object, *manual]


PROMOTED_TO_ROOT = frozenset({
    "title",
    "title*",
    "description",
    "description*",
    "@context",
    "$defs",
    "allOf",
    "$ref",
    "$comment",
})
"""Root members the generation writes on purpose, or that the spec requires there"""


def _json_equal(left: Any, right: Any) -> bool:
    """Equality of JSON values like mwjson.util.deepEqual: true is not 1."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


def strip_root_members_equal_to_generated(
    root_schema: dict, generated_schema: dict
) -> bool:
    """Removes root members whose value the generated section reproduces.

    For the one save that moves a schema from the root level layout to the
    definitions section layout. Before that layout the templates wrote their
    output to the root, so the root holds a copy of it next to the hand written
    schema. From the next save on that copy overrides $defs/generated, and a
    template change has no effect.

    Only a value the current templates still produce at the same path is
    removed, so a deliberate override is kept. Arrays are compared element by
    element, like the readers merge them: an entry the generated array also
    holds is removed, the rest stays. A value at a generated path that differs
    cannot be told from an override and is kept. Modifies root_schema in place
    and returns True when anything was removed.
    """
    removed = False

    def strip(target: dict, generated: dict, is_root: bool) -> None:
        nonlocal removed
        for key in list(generated):
            if (is_root and key in PROMOTED_TO_ROOT) or key not in target:
                continue
            value, generated_value = target[key], generated[key]
            if isinstance(value, dict) and isinstance(generated_value, dict):
                strip(value, generated_value, False)
                if not value:
                    del target[key]
                    removed = True
            elif isinstance(value, list) and isinstance(generated_value, list):
                kept = [
                    entry
                    for entry in value
                    if not any(_json_equal(entry, g) for g in generated_value)
                ]
                if len(kept) != len(value):
                    removed = True
                    if kept:
                        target[key] = kept
                    else:
                        del target[key]
            elif _json_equal(value, generated_value):
                del target[key]
                removed = True

    strip(root_schema, generated_schema, True)
    return removed


def strip_root_identity_members(root_schema: dict, generated_schema: dict) -> bool:
    """Removes the page identity from the root when the generated section defines it.

    Port of osl.util.stripRootIdentityMembers in PageBot.js. The root holds the
    hand-written schema and wins over the generated section, also where it covers
    a generated member only partially, so root members are not removed because
    the generated section defines them too. Two exceptions, both left at root by
    schemas from before the definitions section mode and inherited by a copied
    category: the page identity, 'uuid' and the default of properties.type, which
    derives from the page, so a differing root value is always wrong and an equal
    one changes nothing, and root allOf refs that the generated section repeats,
    which add nothing to the conjunction but keep a parent after it was removed
    from subclass_of. Modifies root_schema in place and returns True when anything
    was removed.
    """
    removed = False
    if "uuid" in root_schema and "uuid" in generated_schema:
        del root_schema["uuid"]
        removed = True
    root_type = (root_schema.get("properties") or {}).get("type")
    generated_type = (generated_schema.get("properties") or {}).get("type")
    if (
        isinstance(root_type, dict)
        and "default" in root_type
        and isinstance(generated_type, dict)
        and "default" in generated_type
    ):
        del root_type["default"]
        removed = True
        # the containers only existed to hold the default, so drop them too
        if not root_type:
            del root_schema["properties"]["type"]
        if not root_schema["properties"]:
            del root_schema["properties"]
    generated_allof = generated_schema.get("allOf")
    generated_refs = [
        e["$ref"]
        for e in (generated_allof if isinstance(generated_allof, list) else [])
        if isinstance(e, dict) and e.get("$ref")
    ]
    if isinstance(root_schema.get("allOf"), list) and generated_refs:
        kept = [
            e
            for e in root_schema["allOf"]
            # only a bare {"$ref": ...}: an entry with further keys such as
            # title or options carries hand-written content
            if not (
                isinstance(e, dict) and e.get("$ref") in generated_refs and len(e) == 1
            )
        ]
        if len(kept) != len(root_schema["allOf"]):
            root_schema["allOf"] = kept
            removed = True
    return removed


def _local_pointer_target(schema: dict, ref: Any) -> Optional[dict]:
    """Return the dict a local JSON pointer ('#/...') points to in the schema
    document, or None if the pointer is not local, bare, or unresolvable."""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    node = schema
    for token in ref[2:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or token not in node:
            return None
        node = node[token]
    return node if isinstance(node, dict) else None


def _resolve_local_root_pointers(schema: dict, document: Optional[dict] = None) -> dict:
    """Inline local JSON pointers ('#/...') held by the root '$ref' or by entries
    of the root 'allOf' of a schema.

    The code generator copies the root of a referenced schema into the referencing
    node, where a local pointer would be looked up in the wrong document. The
    pointer target is merged first, the keys of the node holding the pointer win
    (as in resolveSchema of MwJson_util.js). Unresolvable pointers, remote
    references and a pointer that repeats (cycle) are left unchanged. '$defs' is
    kept. The input is not modified.

    Pointers are looked up in 'document' if given (e.g. the page schema when
    'schema' is its '$defs/generated' section), otherwise in 'schema'.

    Limit: local pointers in the root 'anyOf'/'oneOf', in 'properties' and in
    content that was inlined from a target are not resolved.
    """
    schema = deepcopy(schema)
    resolved = set()
    while True:
        lookup = schema if document is None else document
        ref = schema.get("$ref")
        target = _local_pointer_target(lookup, ref)
        if target is not None:
            if ref in resolved:
                break
            resolved.add(ref)
            rest = {k: v for k, v in schema.items() if k != "$ref"}
            schema = merge_deep(deepcopy(target), rest)
            continue
        all_of = schema.get("allOf")
        if not isinstance(all_of, list):
            break
        refs = [
            entry["$ref"]
            for entry in all_of
            if isinstance(entry, dict)
            and _local_pointer_target(lookup, entry.get("$ref")) is not None
        ]
        if not refs or any(r in resolved for r in refs):
            break
        base: dict = {}
        kept = []
        for entry in all_of:
            target = (
                _local_pointer_target(lookup, entry.get("$ref"))
                if isinstance(entry, dict)
                else None
            )
            if target is None:
                kept.append(entry)
                continue
            resolved.add(entry["$ref"])
            entry_rest = {k: v for k, v in entry.items() if k != "$ref"}
            base = merge_deep(base, merge_deep(deepcopy(target), entry_rest))
        rest = {k: v for k, v in schema.items() if k != "allOf"}
        if kept:
            rest["allOf"] = kept
        schema = merge_deep(base, rest)
    return schema


# Reusable type definitions
class OverwriteOptions(Enum):
    """Options for overwriting properties"""

    true = True
    """Always overwrite a property"""
    false = False
    """Never overwrite a property"""
    only_empty = "only empty"
    """Only overwrite if the property is empty"""
    # todo: implement "merge",
    # todo: implement "append",
    #   Don't replace the properties but for properties of type array or dict, append
    #   the values of the local entity to the remote entity, make sure  # to not
    #   append duplicates
    # todo: implement "only older",
    # todo: implement read out from the version history of the page


class AddOverwriteClassOptions(Enum):
    replace_remote = "replace remote"
    """Replace the entity with the new one, removes all properties that are not
    present in the local entity"""
    keep_existing = "keep existing"
    """Keep the entity, does not add or remove any properties, if the page exists, the
    entity is not stored"""
    none = None
    """Not an option to choose from, will be replaced by the default remote properties
    """


OVERWRITE_CLASS_OPTIONS = Union[OverwriteOptions, AddOverwriteClassOptions]


def _explicitly_set_empty(entity: OswBaseModel, jsondata: dict) -> dict:
    """Returns the top-level jsondata entries the caller set to an empty value.

    remove_empty() cannot tell an empty value that was assigned on purpose from
    one that is merely a default, so it strips both. Assigning an empty value is
    how a property gets cleared, though: the merge in _apply_overwrite_policy()
    starts from the remote content, so a local key that was stripped leaves the
    remote value in place and the property can never be emptied. pydantic records
    the fields that were explicitly supplied in __fields_set__, which is enough to
    keep those and drop the rest.

    Parameters
    ----------
    entity:
        The entity the jsondata was serialized from
    jsondata:
        The serialized entity, before remove_empty() has been applied

    Returns
    -------
    result:
        The subset of jsondata that is empty but was explicitly set
    """
    fields_set = getattr(entity, "__fields_set__", None)
    if not fields_set:
        return {}
    fields = getattr(entity, "__fields__", {})
    keys = set()
    for name in fields_set:
        # json() is called without by_alias, so the key is the field name. Accept
        # the alias too, so that a field declared with one (model.PrefectFlow
        # names 'schema_' after 'schema') is matched either way.
        keys.add(name)
        if name in fields:
            keys.add(fields[name].alias)
    return {
        key: value for key, value in jsondata.items() if key in keys and is_empty(value)
    }


class OSW(BaseModel):
    """Bundles core functionalities of OpenSemanticWorld (OSW)"""

    uuid: str = "2ea5b605-c91f-4e5a-9559-3dff79fdd4a5"
    _protected_keywords = (
        "_osl_template",
        "_osl_footer",
    )  # private properties included in model export

    class Config:
        arbitrary_types_allowed = True  # necessary to allow e.g. np.array as type

    site: WtSite

    def __init__(self, **data: Any):
        super().__init__(**data)

        # implement resolver backend with osw.load_entity
        class OswDefaultBackend(Backend):
            # oold.backend.interface is pydantic v2, so we cannot use
            # our v1 OSW model as attribute directly
            osw_obj: Any

            # stub satisfying the oold Backend interface; resolve() does the work
            def resolve_iris(self, iris: List[str]) -> dict[str, dict]:  # ty: ignore[empty-body]
                pass

            def resolve(self, request: ResolveParam):
                # print("RESOLVE", request)
                osw_obj: OSW = self.osw_obj
                entities = osw_obj.load_entity(
                    OSW.LoadEntityParam(titles=request.iris)
                ).entities
                # load_entity() skips pages it cannot build, so the returned
                # list can be shorter than request.iris. Pair by full title
                # instead of by position, so a skipped page does not shift
                # every following entity onto the wrong iri.
                entities_by_title = {
                    get_full_title(entity): entity for entity in entities
                }
                nodes = {}
                for iri in request.iris:
                    entity = entities_by_title.get(iri)
                    if entity is None:
                        _logger.warning(f"Could not resolve iri '{iri}'")
                    # ResolveResult.nodes is typed Dict[str, Union[None, ...]],
                    # and oold indexes it by iri without checking for the key,
                    # so an unresolved iri has to be present and None
                    nodes[iri] = entity
                return ResolveResult(nodes=nodes)

            def store_jsonld_dicts(self, jsonld_dicts):
                pass

            def store(self, request: StoreParam):
                osw_obj: OSW = self.osw_obj
                osw_obj.store_entity(
                    OSW.StoreEntityParam(
                        entities=list(request.nodes.values()), overwrite=True
                    ),
                )
                return StoreResult(success=True)

            def query():
                pass

        r = OswDefaultBackend(osw_obj=self)
        set_resolver(SetResolverParam(iri="Item", resolver=r))
        set_resolver(SetResolverParam(iri="Category", resolver=r))
        set_resolver(SetResolverParam(iri="Property", resolver=r))
        set_resolver(SetResolverParam(iri="File", resolver=r))
        set_backend(SetBackendParam(iri="Item", backend=r))
        set_backend(SetBackendParam(iri="Category", backend=r))
        set_backend(SetBackendParam(iri="Property", backend=r))
        set_backend(SetBackendParam(iri="File", backend=r))

    @property
    def mw_site(self) -> Site:
        """Returns the mwclient Site object of the OSW instance."""
        return self.site.mw_site

    def close_connection(self):
        """Close the connection to the OSL instance."""
        self.mw_site.connection.close()

    @staticmethod
    def get_osw_id(uuid: Union[str, UUID]) -> str:
        """Generates a OSW-ID based on the given uuid by prefixing "OSW" and removing
        all '-' from the uuid-string

        Parameters
        ----------
        uuid
            uuid object, e.g. UUID("2ea5b605-c91f-4e5a-9559-3dff79fdd4a5")

        Returns
        -------
            OSW-ID string, e.g. OSW2ea5b605c91f4e5a95593dff79fdd4a5
        """
        return "OSW" + str(uuid).replace("-", "")

    @staticmethod
    def get_uuid(osw_id: str) -> UUID:
        """Returns the uuid for a given OSW-ID. Kept for backwards compatibility,
        the implementation lives in osw.utils.wiki.get_uuid()

        Parameters
        ----------
        osw_id
            OSW-ID string, e.g. OSW2ea5b605c91f4e5a95593dff79fdd4a5, with or
            without file suffixes, e.g.
            OSW2ea5b605c91f4e5a95593dff79fdd4a5.drawio.png

        Returns
        -------
            uuid object, e.g. UUID("2ea5b605-c91f-4e5a-9559-3dff79fdd4a5")
        """
        return get_uuid_from_osw_id(osw_id)

    class SortEntitiesResult(OswBaseModel):
        by_name: Dict[str, List[OswBaseModel]]
        by_type: Dict[str, List[OswBaseModel]]

    @staticmethod
    def sort_list_of_entities_by_class(
        entities: List[OswBaseModel],
        exclude_typeless: bool = True,
        raise_error: bool = False,
    ) -> SortEntitiesResult:
        """Sorts a list of entities by class name and type.

        Parameters
        ----------
        entities:
            List of entities to be sorted
        exclude_typeless:
            Exclude entities, which are instances of a class that does not
            define a field 'type'
        raise_error:
            Raise an error if an entity can not be processed because it is an
            instance of class that does not define a field 'type'
        """
        by_name = {}
        by_type = {}
        for entity in entities:
            # Get class name
            name = entity.__class__.__name__
            # See if the class has a type field
            if "type" not in entity.__class__.__fields__:
                if raise_error:
                    raise AttributeError(
                        f"Instance '{entity}' of class '{name}' can not be processed "
                        f"as the class does not define a field 'type'."
                    )
                if exclude_typeless:
                    _logger.warning(
                        f"Skipping instance '{entity}' of class '{name}' as the class "
                        f"does not define a field 'type'."
                    )
                    # Excludes the respective entity from the list which will be
                    #  processed further:
                    continue
                model_type = None
            else:
                # Get class type if available
                model_type = entity.__class__.__fields__["type"].get_default()[0]
            # Add entity to by_name
            if name not in by_name:
                by_name[name] = []
            by_name[name].append(entity)
            # Add entity to by_type
            if model_type not in by_type:
                by_type[model_type] = []
            by_type[model_type].append(entity)

        return OSW.SortEntitiesResult(by_name=by_name, by_type=by_type)

    class SchemaRegistration(BaseModel):
        """dataclass param of register_schema()"""

        class Config:
            arbitrary_types_allowed = True  # allow any class as type

        model_cls: Type[OswBaseModel]
        """The model class"""
        schema_uuid: str  # Optional[str] = model_cls.__uuid__
        """The schema uuid"""
        schema_name: str  # Optional[str] = model_cls.__name__
        """The schema name"""
        schema_bases: List[str] = Field(default=["Category:Item"])
        """A list of base schemas (referenced by allOf)"""

    def register_schema(self, schema_registration: SchemaRegistration):
        """Registers a new or updated schema in OSW by creating the corresponding
        category page.

        Parameters
        ----------
        schema_registration
            see SchemaRegistration
        """
        entity = schema_registration.model_cls

        jsondata = {}
        jsondata["uuid"] = schema_registration.schema_uuid
        jsondata["label"] = {"text": schema_registration.schema_name, "lang": "en"}
        jsondata["subclass_of"] = schema_registration.schema_bases

        if issubclass(entity, BaseModel):
            entity_title = "Category:" + OSW.get_osw_id(schema_registration.schema_uuid)

            page = WtPage(wtSite=self.site, title=entity_title)
            if page.exists:
                page = self.site.get_page(
                    WtSite.GetPageParam(titles=[entity_title])
                ).pages[0]

            page.set_slot_content("jsondata", jsondata)

            schema = json.loads(
                entity.schema_json(indent=4).replace("$ref", "dollarref")
            )

            jsonpath_expr = parse("$..allOf")
            # Replace local definitions (#/definitions/...) with embedded definitions
            #  to prevent resolve errors in json-editor
            for match in jsonpath_expr.find(schema):
                result_array = []
                for subschema in match.value:
                    # pprint(subschema)
                    value = subschema["dollarref"]
                    if value.startswith("#"):
                        definition_jsonpath_expr = parse(
                            value.replace("#", "$").replace("/", ".")
                        )
                        for def_match in definition_jsonpath_expr.find(schema):
                            # pprint(def_match.value)
                            result_array.append(def_match.value)
                    else:
                        result_array.append(subschema)
                match.full_path.update_or_create(schema, result_array)

            all_refs_resolved = True
            bare_ref_jsonpath_expr = parse("$..dollarref")
            # pydantic only wraps a $ref in allOf when the field carries extra
            #  metadata (e.g. Field(description=...)). A plain nested-model
            #  field produces a bare {"$ref": ...} that is not reachable via
            #  the "$..allOf" jsonpath above, so replace those local
            #  definitions (#/definitions/...) with embedded definitions too,
            #  to prevent a dangling ref once "definitions" is removed below
            for match in bare_ref_jsonpath_expr.find(schema):
                value = match.value
                if value.startswith("#"):
                    definition_jsonpath_expr = parse(
                        value.replace("#", "$").replace("/", ".")
                    )
                    def_matches = definition_jsonpath_expr.find(schema)
                    for def_match in def_matches:
                        match.context.full_path.update_or_create(
                            schema, def_match.value
                        )
                    if not def_matches:
                        all_refs_resolved = False
            if "definitions" in schema and all_refs_resolved:
                del schema["definitions"]

            if "allOf" not in schema:
                schema["allOf"] = []
            for base in schema_registration.schema_bases:
                schema["allOf"].append({
                    "$ref": f"/wiki/{base}?action=raw&slot=jsonschema"
                })

            page.set_slot_content("jsonschema", schema)
        else:
            _logger.error("Unsupported entity type")
            return

        page.edit()
        _logger.info("Entity stored at " + page.get_url())

    class SchemaUnregistration(BaseModel):
        """dataclass param of register_schema()"""

        class Config:
            arbitrary_types_allowed = True  # allow any class as type

        model_cls: Optional[Type[OswBaseModel]]
        """The model class"""
        model_uuid: Optional[str]
        """The model uuid"""
        comment: Optional[str]
        """The comment for the deletion, to be left behind"""

    def unregister_schema(self, schema_unregistration: SchemaUnregistration):
        """deletes the corresponding category page

        Parameters
        ----------
        schema_unregistration
            see SchemaUnregistration
        """
        uuid = ""
        if schema_unregistration.model_uuid:
            uuid = schema_unregistration.model_uuid
        elif (
            not uuid
            and schema_unregistration.model_cls
            and issubclass(schema_unregistration.model_cls, BaseModel)
        ):
            uuid = schema_unregistration.model_cls.__uuid__
        else:
            _logger.error("Neither model nor model id provided")

        entity_title = "Category:" + OSW.get_osw_id(uuid)
        page = self.site.get_page(WtSite.GetPageParam(titles=[entity_title])).pages[0]
        page.delete(schema_unregistration.comment)

    class FetchSchemaMode(Enum):
        """Modes of the FetchSchemaParam class

        Attributes
        ----------
        append:
            append to the current model
        replace:
            replace the current model
        """

        append = "append"  # append to the current model
        replace = "replace"  # replace the current model

    class FetchSchemaParam(BaseModel):
        """Param for fetch_schema()

        Attributes
        ----------
        schema_title:
            one or multiple titles (wiki page name) of schemas (default: Category:Item)
        mode:
            append or replace (default) current schema, see FetchSchemaMode
        """

        schema_title: Optional[Union[List[str], str]] = "Category:Item"
        mode: Optional[str] = (
            "replace"
            # type 'FetchSchemaMode' requires: 'from __future__ import annotations'
        )
        generate_annotations: Optional[bool] = True
        """generate custom schema keywords in Fields and Classes.
        Required to update the schema in OSW without information loss"""
        generator_options: Optional[Dict[str, Any]] = None
        """custom options for the datamodel-code-generator"""
        offline_pages: Optional[Dict[str, WtPage]] = None
        """pages to be used offline instead of fetching them from the OSW instance"""
        result_model_path: Optional[Union[str, pathlib.Path]] = None
        """path to the generated model file, if None,
        the default path ./model/entity.py is used"""

        class Config:
            arbitrary_types_allowed = True

    class FetchSchemaResult(BaseModel):
        fetched_schema_titles: Optional[List[str]] = None
        """List of titles of the schemas that were fetched.
        This includes the requested schemas and their dependencies."""
        error_messages: Optional[List[str]] = None
        """List of critical errors that did interrupt the fetch process"""
        warning_messages: Optional[List[str]] = None
        """List of warnings that did not interrupt the fetch process"""

    def fetch_schema(
        self, fetchSchemaParam: FetchSchemaParam = None
    ) -> FetchSchemaResult:
        """Loads the given schemas from the OSW instance and auto-generates python
        datasclasses within osw.model.entity from it

        Parameters
        ----------
        fetchSchemaParam
            See FetchSchemaParam, by default None
        """
        if not isinstance(fetchSchemaParam.schema_title, list):
            fetchSchemaParam.schema_title = [fetchSchemaParam.schema_title]
        first = True
        last = False
        results = []
        # the page cache is enabled once for the whole operation, because the same
        # schema pages are read repeatedly while $refs are resolved. The state is
        # taken and restored here and not per schema title: _fetch_schema would
        # snapshot the state its own predecessor has already changed. The restore
        # runs in a finally block so that an early return or an exception in
        # _fetch_schema cannot leave the cache enabled for the rest of the process.
        site_cache_state = self.site.get_cache_enabled()
        self.site.enable_cache()
        try:
            for schema_title in fetchSchemaParam.schema_title:
                last = schema_title == fetchSchemaParam.schema_title[-1]
                mode = fetchSchemaParam.mode
                if not first:  # 'replace' makes only sense for the first schema
                    mode = "append"
                res = self._fetch_schema(
                    OSW._FetchSchemaParam(
                        schema_title=schema_title,
                        mode=mode,
                        final=last,
                        generate_annotations=fetchSchemaParam.generate_annotations,
                        generator_options=fetchSchemaParam.generator_options,
                        offline_pages=fetchSchemaParam.offline_pages,
                        result_model_path=fetchSchemaParam.result_model_path,
                    )
                )
                results.append(res)
                first = False
        finally:
            if not site_cache_state:
                self.site.disable_cache()  # restore original state

        # merge unique results and return
        merged_result = OSW.FetchSchemaResult(
            fetched_schema_titles=[], error_messages=[], warning_messages=[]
        )
        for result in results:
            if result.fetched_schema_titles:
                merged_result.fetched_schema_titles.extend(result.fetched_schema_titles)
            if result.error_messages:
                merged_result.error_messages.extend(result.error_messages)
            if result.warning_messages:
                merged_result.warning_messages.extend(result.warning_messages)
        return OSW.FetchSchemaResult(
            fetched_schema_titles=(
                list(set(merged_result.fetched_schema_titles))
                if len(merged_result.fetched_schema_titles) > 0
                else None
            ),
            error_messages=(
                list(set(merged_result.error_messages))
                if len(merged_result.error_messages) > 0
                else None
            ),
            warning_messages=(
                list(set(merged_result.warning_messages))
                if len(merged_result.warning_messages) > 0
                else None
            ),
        )

    class _FetchSchemaParam(BaseModel):
        """Internal param for _fetch_schema()

        Attributes
        ----------
        schema_title:
            the title (wiki page name) of the schema (default: Category:Item)
        root:
            marks the root iteration for a recursive fetch (internal param,
            default: True)
        mode:
            append or replace (default) current schema, see FetchSchemaMode
        """

        schema_title: Optional[str] = "Category:Item"
        root: Optional[bool] = True
        """marks the root iteration for a recursive fetch (internal param, default: True)"""
        final: Optional[bool] = True
        """if multiple schemas are fetched this marks the final run to cleanup the code"""
        mode: Optional[str] = (
            "replace"
            # type 'FetchSchemaMode' requires: 'from __future__ import annotations'
        )
        generate_annotations: Optional[bool] = False
        """generate custom schema keywords in Fields and Classes.
        Required to update the schema in OSW without information loss"""
        generator_options: Optional[Dict[str, Any]] = None
        """custom options for the datamodel-code-generator"""
        offline_pages: Optional[Dict[str, WtPage]] = None
        """pages to be used offline instead of fetching them from the OSW instance"""
        result_model_path: Optional[Union[str, pathlib.Path]] = None
        """path to the generated model file, if None,
        the default path ./model/entity.py is used"""
        fetched_schema_titles: Optional[List[str]] = []
        """keep track of fetched schema titles to prevent recursion"""
        warning_messages: Optional[List[str]] = None

        class Config:
            arbitrary_types_allowed = True

    def _fetch_schema(
        self, fetchSchemaParam: _FetchSchemaParam = None
    ) -> FetchSchemaResult:
        """Loads the given schema from the OSW instance and autogenerates python
        datasclasses within osw.model.entity from it

        Parameters
        ----------
        fetchSchemaParam
            See FetchSchemaParam, by default None

        Notes
        -----
        The page cache is enabled and restored by the calling fetch_schema(), not
        here. This method is called once per schema title and recursively per $ref,
        so a snapshot taken here would read the state a previous call has set.
        """
        if fetchSchemaParam is None:
            fetchSchemaParam = OSW._FetchSchemaParam()
        schema_title = fetchSchemaParam.schema_title
        fetchSchemaParam.fetched_schema_titles.append(schema_title)
        root = fetchSchemaParam.root
        schema_name = schema_title.split(":")[-1]
        if (
            fetchSchemaParam.offline_pages is not None
            and schema_title in fetchSchemaParam.offline_pages
        ):
            _logger.info(f"Fetch {schema_title} from offline pages")
            page = fetchSchemaParam.offline_pages[schema_title]
        else:
            _logger.info(f"Fetch {schema_title} from online pages")
            page = self.site.get_page(WtSite.GetPageParam(titles=[schema_title])).pages[
                0
            ]
            if not page.exists:
                _logger.error(f"Page {schema_title} does not exist")
                # the $ref that led here was already rewritten to this file name
                write_schema_stub(get_model_dir_path(), schema_name)
                return OSW.FetchSchemaResult(
                    fetched_schema_titles=fetchSchemaParam.fetched_schema_titles,
                    warning_messages=fetchSchemaParam.warning_messages,
                    error_messages=[f"Page {schema_title} does not exist"],
                )
        # not only in the JsonSchema namespace the schema is located in the main slot
        # in all other namespaces, the json_schema slot is used
        if schema_title.startswith("JsonSchema:"):
            schema_str = ""
            if page.get_slot_content("main"):
                schema_str = json.dumps(page.get_slot_content("main"))
        else:
            schema_str = ""
            if page.get_slot_content("jsonschema"):
                schema = deepcopy(page.get_slot_content("jsonschema"))
                generated = (schema.get("$defs") or {}).get("generated")
                if isinstance(generated, dict):
                    # resolve pointers of the generated section first, since
                    # merge_generated_definitions drops its '$ref' when the
                    # root holds '$ref': '#/$defs/generated'
                    schema["$defs"]["generated"] = _resolve_local_root_pointers(
                        generated, document=schema
                    )
                schema = _resolve_local_root_pointers(
                    merge_generated_definitions(schema)
                )
                schema_str = json.dumps(schema)
        if (schema_str is None) or (schema_str == ""):
            _logger.warning(f"Schema slot of {schema_title} is empty")
            schema_str = "{}"  # empty schema to make reference work
            if fetchSchemaParam.warning_messages is None:
                fetchSchemaParam.warning_messages = []
            fetchSchemaParam.warning_messages.append(
                f"Schema slot of {schema_title} is empty"
            )

        generator = Generator()
        schemas_for_preprocessing = [json.loads(schema_str)]
        generator.preprocess(
            Generator.GenerateParams(json_schemas=schemas_for_preprocessing)
        )
        schema_str = json.dumps(schemas_for_preprocessing[0])

        schema = json.loads(schema_str.replace("$ref", "dollarref"))

        jsonpath_expr = parse("$..dollarref")
        ref_error_messages = None
        for match in jsonpath_expr.find(schema):
            # value = "https://" + self.mw_site.host + match.value
            if match.value.startswith("#"):
                continue  # skip self references
            ref_schema_title = match.value.replace("/wiki/", "").split("?")[0]
            ref_schema_name = ref_schema_title.split(":")[-1] + ".json"
            value = ""
            for _i in range(0, schema_name.count("/")):
                value += "../"  # created relative path to top-level schema dir
            value += ref_schema_name  # create a reference to a local file
            # keep document-relative jsonpointer if present
            if "#/" in match.value:
                value += "#/" + match.value.split("#/")[-1]
            match.full_path.update_or_create(schema, value)
            # print(f"replace {match.value} with {value}")
            if (
                ref_schema_title != schema_title
                and ref_schema_title not in fetchSchemaParam.fetched_schema_titles
            ):  # prevent recursion in case of self references
                _param = fetchSchemaParam.copy()
                _param.root = False
                _param.schema_title = ref_schema_title
                ref_result = self._fetch_schema(_param)  # resolve refs recursive
                # the recursive call is the only place that knows why a
                # referenced schema could not be fetched, so its messages have
                # to be carried up rather than dropped
                ref_error_messages = collect_messages(
                    ref_error_messages, ref_result.error_messages
                )
                fetchSchemaParam.warning_messages = collect_messages(
                    fetchSchemaParam.warning_messages, ref_result.warning_messages
                )

        model_dir_path = get_model_dir_path()  # src/model
        schema_path = os.path.join(model_dir_path, schema_name + ".json")
        os.makedirs(os.path.dirname(schema_path), exist_ok=True)
        with open(schema_path, "w", encoding="utf-8") as f:
            schema_str = json.dumps(schema, ensure_ascii=False, indent=4).replace(
                "dollarref", "$ref"
            )
            # print(schema_str)
            f.write(schema_str)

        # result_model_path = schema_path.replace(".json", ".py")
        result_model_path = os.path.join(model_dir_path, "entity.py")
        if fetchSchemaParam.result_model_path:
            result_model_path = fetchSchemaParam.result_model_path
            if not isinstance(result_model_path, str):
                result_model_path = str(result_model_path)
        temp_model_path = os.path.join(model_dir_path, "temp.py")
        data_model_type = "pydantic.BaseModel"
        if fetchSchemaParam.generator_options is not None:
            data_model_type = fetchSchemaParam.generator_options.get(
                "output_model_type", "pydantic.BaseModel"
            )
        if root:
            # suppress deprecation warnings from pydantic
            # see https://github.com/koxudaxi/datamodel-code-generator/issues/2213
            warnings.filterwarnings("ignore", category=PydanticDeprecatedSince20)

            if fetchSchemaParam.generate_annotations:
                # monkey patch class
                datamodel_code_generator.parser.jsonschema.JsonSchemaParser = (
                    OOLDJsonSchemaParser
                )
            datamodel_code_generator.generate(
                input_=pathlib.Path(schema_path),
                input_file_type="jsonschema",
                output=pathlib.Path(temp_model_path),
                base_class=(
                    "opensemantic.v1.OswBaseModel"
                    if data_model_type == "pydantic.BaseModel"
                    else "opensemantic.OswBaseModel"
                ),
                # use_default=True,
                apply_default_values_for_required_fields=True,
                use_unique_items_as_set=True,
                enum_field_as_literal=datamodel_code_generator.LiteralType.Off,
                # will create MyEnum(str, Enum) instead of MyEnum(Enum)
                use_subclass_enum=True,
                set_default_enum_member=True,
                use_title_as_name=True,
                use_schema_description=True,
                use_field_description=True,
                # https://github.com/koxudaxi/datamodel-code-generator/issues/2447
                # use_standard_collections=data_model_type != "pydantic.BaseModel",
                encoding="utf-8",
                use_double_quotes=True,
                collapse_root_models=True,
                reuse_model=True,
                field_include_all_keys=True,
                allof_class_hierarchy=datamodel_code_generator.AllOfClassHierarchy.Always,
                additional_imports=(
                    ["uuid.uuid4", "pydantic.ConfigDict"]
                    if data_model_type != "pydantic.BaseModel"
                    else ["uuid.uuid4"]
                ),
                **(fetchSchemaParam.generator_options or {}),
            )

            # note: we could use OOLDJsonSchemaParser directly (see below),
            # but datamodel_code_generator.generate
            # does some pre- and postprocessing we do not want to duplicate

            # data_model_type = datamodel_code_generator.DataModelType.PydanticBaseModel
            # #data_model_type = DataModelType.PydanticV2BaseModel
            # target_python_version = datamodel_code_generator.PythonVersion.PY_38
            # data_model_types = datamodel_code_generator.model.get_data_model_types(
            #   data_model_type, target_python_version
            # )
            # parser = OOLDJsonSchemaParserFixedRefs(
            #     source=pathlib.Path(schema_path),

            #     base_class="opensemantic.OswBaseModel",
            #     data_model_type=data_model_types.data_model,
            #     data_model_root_type=data_model_types.root_model,
            #     data_model_field_type=data_model_types.field_model,
            #     data_type_manager_type=data_model_types.data_type_manager,
            #     target_python_version=target_python_version,

            #     #use_default=True,
            #     apply_default_values_for_required_fields=True,
            #     use_unique_items_as_set=True,
            #     enum_field_as_literal=datamodel_code_generator.LiteralType.All,
            #     use_title_as_name=True,
            #     use_schema_description=True,
            #     use_field_description=True,
            #     encoding="utf-8",
            #     use_double_quotes=True,
            #     collapse_root_models=True,
            #     reuse_model=True,
            #     #field_include_all_keys=True
            # )
            # result = parser.parse()
            # with open(temp_model_path, "w", encoding="utf-8") as f:
            #     f.write(result)

            # see https://koxudaxi.github.io/datamodel-code-generator/
            # --base-class OswBaseModel: use a custom base class
            # --custom-template-dir src/model/template_data/
            # --extra-template-data src/model/template_data/extra.json
            # --use-default: Use default value even if a field is required
            # --use-unique-items-as-set: define field type as `set` when the field
            #  attribute has`uniqueItems`
            # --enum-field-as-literal all: prevent 'value is not a valid enumeration
            #  member' errors after schema reloading
            # --use-schema-description: Use schema description to populate class
            #  docstring
            # --use-field-description: Use schema description to populate field
            #  docstring
            # --use-title-as-name: use titles as class names of models, e.g. for the
            #  footer templates
            # --collapse-root-models: Models generated with a root-type field will be
            #  merged
            # into the models using that root-type model, e.g. for Entity.statements
            # --reuse-model: Re-use models on the field when a module has the model
            #  with the same content

            content = ""
            with open(temp_model_path, encoding="utf-8") as f:
                content = f.read()
            os.remove(temp_model_path)

            content = re.sub(
                r"(UUID = Field\(...)",
                r"UUID = Field(default_factory=uuid4",
                content,
            )  # enable default value for uuid

            # we are now using pydantic.v1
            # pydantic imports lead to uninitialized fields (FieldInfo still present)
            # only if generator_options["data_model_type"] is not set or "pydantic.BaseModel"
            if data_model_type == "pydantic.BaseModel":
                content = re.sub(
                    r"(from pydantic import)", "from pydantic.v1 import", content
                )

            # remove field param unique_items
            # --use-unique-items-as-set still keeps unique_items=True as Field param
            # which was removed, see https://github.com/pydantic/pydantic-core/issues/296
            # --output-model-type pydantic_v2.BaseModel fixes that but generated models
            # are not v1 compatible mainly by using update_model()
            content = re.sub(r"(,?\s*unique_items=True\s*)", "", content)

            # fix unserializable defaults from datamodel-code-generator (#125)
            content = remove_unserializable_default_sentinels(content)

            # Detect empty subclasses, replaces their occurrences with base classes,
            # and removes the empty class definitions.
            # Only processes subclasses that follow naming patterns:
            # - BaseclassModel (e.g., DescriptionModel extends Description)
            # - Baseclass<number> (e.g., Label1, Label2 extend Label)

            # Pattern to match empty subclasses
            # Matches: class SubClass(BaseClass):
            # followed by optional whitespace/docstring and pass
            pattern = "".join((
                r"class\s+",  # 'class' keyword
                r"(\w+)",  # capture subclass name
                r"\s*\(\s*",  # opening parenthesis
                r"(\w+)",  # capture base class name
                r"\s*\)\s*:",  # closing parenthesis and colon
                r"\s*",  # optional whitespace
                r'(?:\n\s*(?:""".*?"""|\'\'\'.*?\'\'\')'
                # optional docstring (triple quotes)
                r"\s*)?",  # end optional docstring
                r"\n\s*pass\s*",  # pass statement
                r"(?:\n|$)",  # newline or end of string
            ))

            # Find all empty subclasses
            matches = list(re.finditer(pattern, content, re.MULTILINE | re.DOTALL))

            # Filter matches based on naming patterns
            valid_matches = []
            for match in matches:
                subclass_name = match.group(1)
                base_class_name = match.group(2)

                # Check if subclass follows the naming patterns
                if (
                    subclass_name == base_class_name + "Model"  # BaseclassModel pattern
                    or re.match(
                        rf"^{re.escape(base_class_name)}\d+$", subclass_name
                    )  # Baseclass<number> pattern
                ):
                    valid_matches.append(match)

            content = content
            replacements = []

            # Process matches in reverse order to avoid offset issues when removing
            for match in reversed(valid_matches):
                subclass_name = match.group(1)
                base_class_name = match.group(2)
                replacements.append((subclass_name, base_class_name))

                # Remove the entire class definition
                start, end = match.span()
                # Also remove any trailing newlines to avoid extra blank lines
                while end < len(content) and content[end] == "\n":
                    end += 1

                content = content[:start] + content[end:]

            # Replace all occurrences of subclass names with base class names
            for subclass_name, base_class_name in reversed(replacements):
                pattern_replace = r"\b" + re.escape(subclass_name) + r"\b"
                content = re.sub(pattern_replace, base_class_name, content)

            if fetchSchemaParam.mode == "replace":
                header = "from uuid import uuid4\n"

                # if target path is default model/entity.py, we need to add imports
                if fetchSchemaParam.result_model_path is None:
                    if data_model_type == "pydantic.BaseModel":
                        header += "from opensemantic.core.v1 import (\n"
                    else:
                        header += "from opensemantic.core import (\n"
                    header += (
                        "    Label,\n"
                        "    Entity,\n"
                        "    Item,\n"
                        "    DefinedTerm,\n"
                        "    Keyword,\n"
                        "    IntangibleItem,\n"
                        "    Meta,\n"
                        "    WikiPage,\n"
                        "    LangCode,\n"
                        "    Description,\n"
                        "    ObjectStatement,\n"
                        "    DataStatement,\n"
                        "    QuantityStatement,\n"
                        "    File,\n"
                        "    LocalFile,\n"
                        "    RemoteFile,\n"
                        "    WikiFile,\n"
                        "    PagePackage,\n"
                        ")  # noqa: F401, E402\n"
                        "\n"
                    )

                    # import Software, PrefectWorkflow from base
                    if data_model_type == "pydantic.BaseModel":
                        header += (
                            "from opensemantic.base.v1 import Software, PrefectFlow\n"
                        )
                    else:
                        header += (
                            "from opensemantic.base import Software, PrefectFlow\n"
                        )

                content = re.sub(
                    pattern=r"(^class\s*\S*\s*\(\s*[\S\s]*?\s*\)\s*:.*\n)",
                    repl=header + r"\n\n\n\1",
                    string=content,
                    count=1,
                    flags=re.MULTILINE,
                )  # add header before first class declaration

            if fetchSchemaParam.mode == "append":
                org_content = ""
                with open(result_model_path, encoding="utf-8") as f:
                    org_content = f.read()

                pattern = re.compile(
                    r"^class\s*([\S]*)\s*\(\s*[\S\s]*?\s*\)\s*:.*\n", re.MULTILINE
                )  # match class definition [\s\S]*(?:[^\S\n]*\n){2,}
                for cls in re.findall(pattern, org_content):
                    content = re.sub(
                        r"^(class\s*"
                        + cls
                        + r"\s*\(\s*[\S\s]*?\s*\)\s*:.*\n[\s\S]*?(?:[^\S\n]*\n){3,})",
                        "",
                        content,
                        count=1,
                        flags=re.MULTILINE,
                    )  # replace duplicated classes

                # combine original and new content
                all_content = org_content + "\n\n\n" + content
                content = all_content

            if fetchSchemaParam.final:
                # Resolve bare OSW ID type hints (e.g. OSW3886...)
                # with actual class names (e.g. RiskAssessmentProcess)
                # using UUID annotations from generated class definitions
                content = resolve_osw_id_type_hints(content)

                # Cleanup the combined content
                # find all "<cls>.update_forward_refs()" lines,
                # remove duplicates and put them to EOF
                # do the same for "<cls>.model_rebuild()"
                func_list = []
                if data_model_type == "pydantic.BaseModel":
                    func_list.append("update_forward_refs")
                if data_model_type == "pydantic_v2.BaseModel":
                    func_list.append("model_rebuild")
                for func in func_list:
                    pattern_forward_ref = re.compile(r"(\w+)\." + func + r"\(\s*\)\s*")
                    forward_refs = pattern_forward_ref.findall(content)
                    if forward_refs:
                        # remove all occurrences
                        content = pattern_forward_ref.sub("", content)
                    # add unique occurrences to the end of the file
                    unique_forward_refs = list()
                    for cls in forward_refs:
                        if f"{cls}.{func}()\n" not in unique_forward_refs:
                            unique_forward_refs.append(f"{cls}.{func}()\n")
                    content += "\n" + "".join(sorted(unique_forward_refs))

                # Moves all single-line import statements to the beginning of the file.
                import_pattern = (
                    r"^(?:\s*#\s*[^\n]*\n)?"
                    r"(?:from\s+(\w+(?:\.\w+)*)\s+)?import\s+(?:\w+(?:\s+as\s+\w+)?(?:\s*,\s*\w+(?:\s+as\s+\w+)?)*)"
                    r"|^(?:\s*#\s*[^\n]*\n)?(?:from\s+(\w+(?:\.\w+)*)\s+import\s+\((?:[^\n]*\n?)*?\))\s*(?:#\s*[^\n]*)?$"
                )

                # iterate over the matches
                # collect full import statements to move them to the top
                # replace the original location with an empty string
                imports = []
                for match in re.finditer(import_pattern, content, re.MULTILINE):
                    import_stmt = match.group(0)
                    # # if "from __future__ import annotations" insert at index 0
                    # if import_stmt.strip() == "from __future__ import annotations":
                    #     imports.insert(0, import_stmt)
                    # else:
                    imports.append(import_stmt)
                    # replace all occurrences with empty string
                    # make sure to use match line start and end since import pattern
                    # may overlap partially, e.g.
                    # from datetime import date
                    # from datetime import date, datetime
                    _logger.info(f"Replace import statement: {import_stmt}")
                    content = re.sub(
                        r"^" + re.escape(import_stmt) + r"$",
                        "",
                        content,
                        flags=re.MULTILINE,
                    )
                    # remove duplicate imports (done by isort later)
                    imports = list(set(imports))
                # add imports to the beginning of the file
                content = "\n".join(sorted(imports)) + "\n\n" + content

                # remove contrains from ForwardRefs
                content = remove_constraints_from_forward_refs(content)

                # run formatting tool black on the combined content
                # consolidate imports as well
                try:
                    content = black.format_str(content, mode=black.Mode())
                    # run isort to sort imports using Vertical Hanging Indent style
                    content = isort.code(content, profile="black")
                except Exception as e:
                    # black/isort are optional, continue without formatting, but
                    # do not hide a signal that the generated content is broken
                    _logger.warning(f"Failed to format generated model content: {e}")

            # validate before writing: a corrupt write poisons every later
            # import of this file, so leaving the previous valid content in
            # place is strictly better than writing invalid syntax (#125)
            ensure_valid_python_source(content, result_model_path)

            # keep the current file so that a model that parses but does not
            # import can be rolled back below (#125)
            previous_content = read_file_if_exists(result_model_path)

            with open(result_model_path, "w", encoding="utf-8") as f:
                f.write(content)

            if fetchSchemaParam.final:
                # reload the updated module, restoring the previous content if
                # the generated model turns out not to be importable
                reload_module_or_restore(model, result_model_path, previous_content)

        return OSW.FetchSchemaResult(
            fetched_schema_titles=fetchSchemaParam.fetched_schema_titles,
            warning_messages=fetchSchemaParam.warning_messages,
            error_messages=ref_error_messages,
        )

    def install_dependencies(
        self,
        dependencies: Dict[str, str] = None,
        mode: str = "append",
        policy: str = "force",
    ):
        """Installs data models, listed in the dependencies, in the osw.model.entity
        module.

        Parameters
        ----------
        dependencies
            A dictionary with the keys being the names of the dependencies and the
            values being the full page name (IRI) of the dependencies.
        mode
            The mode to use when loading the dependencies. Default is 'append',
            which will keep existing data models and only load the missing ones. The
            mode 'replace' will replace all existing data models with the new ones.
        policy
            The policy to use when loading the dependencies. Default is 'force',
            which will always load the dependencies. If policy is 'if-missing',
            dependencies will only be loaded if they are not already installed.
            This may lead to outdated dependencies, if the dependencies have been
            updated on the server. If policy is 'if-outdated', dependencies will only
            be loaded if they were updated on the server. (not implemented yet)
        """
        if dependencies is None:
            if default_params.dependencies is None:
                raise ValueError(
                    "No 'dependencies' parameter was passed to "
                    "install_dependencies() and "
                    "osw.defaults.params.dependencies was not set!"
                )
            dependencies = default_params.dependencies
        schema_fpts = []
        for k, v in dependencies.items():
            if policy != "if-missing" or not hasattr(model, k):
                schema_fpts.append(v)
            if policy == "if-outdated":
                raise NotImplementedError(
                    "The policy 'if-outdated' is not implemented yet."
                )
        schema_fpts = list(set(schema_fpts))
        for schema_fpt in schema_fpts:
            if not schema_fpt.count(":") == 1:
                raise ValueError(
                    f"Full page title '{schema_fpt}' does not have the correct format. "
                    "It should be 'Namespace:Name'."
                )
        self.fetch_schema(OSW.FetchSchemaParam(schema_title=schema_fpts, mode=mode))

    @staticmethod
    def check_dependencies(dependencies: Dict[str, str]) -> List[str]:
        """Check if the dependencies are installed in the osw.model.entity module.

        Parameters
        ----------
        dependencies
            A dictionary with the keys being the names of the dependencies and the
            values being the full page name (IRI) of the dependencies.
        """
        return [dep for dep in dependencies if not hasattr(model, dep)]

    def ensure_dependencies(self, dependencies: Dict[str, str]):
        """Ensure that the dependencies are installed in the osw.model.entity module.

        Parameters
        ----------
        dependencies
            A dictionary with the keys being the names of the dependencies and the
            values being the full page name (IRI) of the dependencies.
        """
        if self.check_dependencies(dependencies):
            self.install_dependencies(dependencies)

    class LoadEntityParam(BaseModel):
        """Param for load_entity()"""

        titles: Union[str, List[str]]
        """The pages titles to load - one or multiple titles (wiki page name) of
        entities"""
        autofetch_schema: Optional[bool] = True
        """If true, load the corresponding schemas /
        categories ad-hoc if not already present"""
        model_to_use: Optional[Type[OswBaseModel]] = None
        """If provided this model will be used to create an entity (instance of the
        model), instead of instantiating the autofetched schema."""
        remove_empty: Optional[bool] = True
        """If true, remove key with an empty string, list, dict or set as value
        from the jsondata."""
        disable_cache: bool = False
        """If true, disable the cache for the loading process"""
        offline_pages: Optional[Dict[str, WtPage]] = None
        """pages to be used offline instead of fetching them from the OSW instance"""

        class Config:
            arbitrary_types_allowed = True  # allow any class as type

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.titles, list):
                self.titles = [self.titles]

    class LoadEntityResult(BaseModel):
        """Result of load_entity()"""

        entities: List[model.OswBaseModel]
        """The list of dataclass instances"""

    # fmt: off
    @overload
    def load_entity(self, entity_title: str) -> model.Entity:
        ...

    @overload
    def load_entity(self, entity_title: List[str]) -> List[model.Entity]:
        ...

    @overload
    def load_entity(self, entity_title: LoadEntityParam) -> LoadEntityResult:
        ...

    # fmt: on

    def load_entity(
        self, entity_title: Union[str, List[str], LoadEntityParam]
    ) -> Union[model.Entity, List[model.Entity], LoadEntityResult]:
        """Loads the entity with the given wiki page name from the OSW instance.
        Creates an instance of the class specified by the "type" attribute, default
        model.Entity. An instance of model.Entity can be cast to any subclass with
        .cast(model.<class>) .

        Parameters
        ----------
        entity_title
            the wiki page name

        Returns
        -------
            the dataclass instance if only a single title is given
            a list of dataclass instances if a list of titles is given
            a LoadEntityResult instance if a LoadEntityParam is given
        """
        if isinstance(entity_title, str):
            param = OSW.LoadEntityParam(titles=[entity_title])
        elif isinstance(entity_title, list):
            param = OSW.LoadEntityParam(titles=entity_title)
        else:
            param = entity_title

        if param.model_to_use:
            _logger.info(f"Using schema {param.model_to_use.__name__} to create entity")

        # store original cache state
        cache_state = self.site.get_cache_enabled()
        if param.disable_cache:
            self.site.disable_cache()
        if not cache_state and param.disable_cache:
            # enable cache to speed up loading
            self.site.enable_cache()

        # the restore runs in a finally block so that an exception from any of the
        # calls below cannot leave the cache enabled for the rest of the process
        try:
            entities = []
            pages = self.site.get_page(
                WtSite.GetPageParam(
                    titles=param.titles, offline_pages=param.offline_pages
                )
            ).pages
            for page in pages:
                entity = None
                schemas = []
                schemas_fetched = True
                # maps a category (page title, e.g. "Category:OSW...") to the
                # class to use for it, either an already registered class (e.g. a
                # packaged model class) or a freshly compiled one
                category_to_cls: Dict[str, Type[model.Entity]] = {}
                jsondata = page.get_slot_content("jsondata")
                if param.remove_empty:
                    remove_empty(jsondata)
                if jsondata:
                    for category in jsondata["type"]:
                        # one unusable category must not end the whole call
                        try:
                            schema = (
                                self.site
                                .get_page(
                                    WtSite.GetPageParam(
                                        titles=[category],
                                        offline_pages=param.offline_pages,
                                    )
                                )
                                .pages[0]
                                .get_slot_content("jsonschema")
                            )
                            schemas.append(schema)
                            # generate model if not already exists
                            cls_name: str = schema["title"]
                            # If a schema_to_use is provided, we do not need to check if
                            #  the model exists
                            if not param.model_to_use:
                                # Prefer a class already registered for this category
                                # IRI (e.g. a packaged model class) over compiling a
                                # new one. Compiling one anyway would take over the
                                # oold type registry entry for this category and hide
                                # the packaged class' typed fields/helpers.
                                registered_cls = oold_type_registry.get(category)
                                # Controllers and result wrappers (e.g.
                                #  WikiFileController, UploadFileResult) inherit
                                #  their category IRI from the model class they
                                #  extend, and the registry keeps whichever class
                                #  was defined last. Such a specialization asks for
                                #  fields a plain page's jsondata does not carry, so
                                #  prefer the canonical class from osw.model.entity
                                #  over a subclass of it.
                                canonical_cls = getattr(model, cls_name, None)
                                if (
                                    registered_cls is not None
                                    # the schema title can also name a module
                                    #  attribute that is not a class
                                    and isinstance(canonical_cls, type)
                                    and registered_cls is not canonical_cls
                                    and issubclass(registered_cls, canonical_cls)
                                ):
                                    _logger.debug(
                                        f"Ignoring '{registered_cls}' registered for "
                                        f"category '{category}': it specializes "
                                        f"'{canonical_cls}', which is used instead."
                                    )
                                    registered_cls = None
                                if registered_cls is not None:
                                    category_to_cls[category] = registered_cls
                                else:
                                    if not hasattr(model, cls_name):
                                        if param.autofetch_schema:
                                            self.fetch_schema(
                                                OSW.FetchSchemaParam(
                                                    schema_title=category,
                                                    mode="append",
                                                    offline_pages=param.offline_pages,
                                                )
                                            )
                                    if not hasattr(model, cls_name):
                                        schemas_fetched = False
                                        _logger.error(
                                            f"Model {cls_name} not found. Schema "
                                            f"{category} needs to be fetched first."
                                        )
                                    else:
                                        generated_cls = getattr(model, cls_name)
                                        # The class we are about to use may have just
                                        # claimed (or may already hold) the registry
                                        # slot for this category. If a different class
                                        # is registered for it, someone's registration
                                        # was silently overwritten - do not raise, but
                                        # make sure this does not pass silently.
                                        conflicting_cls = oold_type_registry.get(
                                            category
                                        )
                                        if (
                                            conflicting_cls is not None
                                            and conflicting_cls is not generated_cls
                                            # the slot holder specializes
                                            #  generated_cls, e.g. a controller
                                            #  that inherits the category IRI:
                                            #  the case the guard above expects,
                                            #  not a conflict. A fetch can leave
                                            #  a non-class under the schema title.
                                            and not (
                                                isinstance(generated_cls, type)
                                                and issubclass(
                                                    conflicting_cls, generated_cls
                                                )
                                            )
                                        ):
                                            _logger.warning(
                                                f"Class '{generated_cls}' generated for "
                                                f"category '{category}' claims the oold "
                                                f"type registry slot already held by a "
                                                f"different class '{conflicting_cls}'."
                                            )
                                        category_to_cls[category] = generated_cls
                        except Exception as e:
                            schemas_fetched = False
                            _logger.error(
                                f"Error reading the schema of category "
                                f"{category} for page {page.title}: {e}"
                            )
                            continue
                if not schemas_fetched:
                    continue
                # fetch_schema() reloads osw.model.entity, which replaces every
                #  class defined there, so a class picked before a later fetch in
                #  the loop above may be out of date: take the current object
                for category, chosen_cls in category_to_cls.items():
                    # a non-class is left for the construction below to reject
                    if (
                        isinstance(chosen_cls, type)
                        and chosen_cls.__module__ == model.__name__
                    ):
                        category_to_cls[category] = getattr(
                            model, chosen_cls.__name__, chosen_cls
                        )

                try:
                    if param.model_to_use:
                        entity: model.OswBaseModel = param.model_to_use(**jsondata)

                    elif len(schemas) == 0:
                        _logger.error("no schema defined")

                    elif len(schemas) == 1:
                        # category_to_cls is fully populated for every category
                        # that reached this point (see the loop above)
                        cls: Type[model.Entity] = category_to_cls[jsondata["type"][0]]
                        entity: model.Entity = cls(**jsondata)

                    else:
                        bases = []
                        for category in jsondata["type"]:
                            bases.append(category_to_cls[category])
                        cls = create_model("Test", __base__=tuple(bases))
                        entity: model.Entity = cls(**jsondata)
                except Exception as e:
                    _logger.error(f"Error creating entity from page {page.title}: {e}")
                    # legacy: `entity` is annotated as OswBaseModel and Entity above
                    entity = None  # ty: ignore[conflicting-declarations]

                if entity is not None:
                    # make sure we do not override existing metadata
                    if not hasattr(entity, "meta") or entity.meta is None:
                        entity.meta = model.Meta()
                    if (
                        not hasattr(entity.meta, "wiki_page")
                        or entity.meta.wiki_page is None
                    ):
                        entity.meta.wiki_page = model.WikiPage()
                    entity.meta.wiki_page.namespace = namespace_from_full_title(
                        page.title
                    )
                    entity.meta.wiki_page.title = title_from_full_title(page.title)

                    entities.append(entity)
        finally:
            # restore original cache state
            if cache_state:
                self.site.enable_cache()
            else:
                self.site.disable_cache()

        if isinstance(entity_title, str):  # single title
            if len(entities) >= 1:
                return entities[0]
            else:
                return None
        if isinstance(entity_title, list):  # list of titles
            return entities
        if isinstance(entity_title, OSW.LoadEntityParam):  # LoadEntityParam
            return OSW.LoadEntityResult(entities=entities)

    class OverwriteClassParam(OswBaseModel):
        model: Type[OswBaseModel]  # ModelMetaclass
        """The model class for which this is the overwrite params object."""
        overwrite: Optional[OVERWRITE_CLASS_OPTIONS] = False
        """Defines the overall overwriting behavior. Used for any property if the
        property specific setting is not set."""
        per_property: Optional[Dict[str, OverwriteOptions]] = None
        """A key (property name) - value (overwrite setting) pair."""
        _per_property: Dict[str, OVERWRITE_CLASS_OPTIONS] = PrivateAttr()
        """Private property, for internal use only. Use 'per_property' instead"""

        @validator("per_property")
        def validate_per_property(cls, per_property, values):
            if per_property is None:  # nothing to check, the fallback applies
                return per_property
            model_ = values.get("model")
            if model_ is None:
                # 'model' itself did not validate; without it the property names
                # below cannot be checked at all
                raise ValueError("'model' is required to validate 'per_property'")
            field_names = list(model_.__fields__.keys())
            keys = per_property.keys()
            if not all(key in field_names for key in keys):
                missing_keys = [key for key in keys if key not in field_names]
                raise ValueError(
                    f"Property not found in model: {', '.join(missing_keys)}"
                )

            return per_property

        @classmethod
        def _normalize_overwrite(cls, value):
            """Replace the two non-policy values by the default setting.

            Neither ``None`` nor the ``none`` sentinel is a policy:
            ``get_overwrite_setting()`` would hand them to the merge, where they
            match no branch and silently behave like 'false'.
            """
            if value is None or value is AddOverwriteClassOptions.none:
                return cls.__fields__["overwrite"].get_default()
            return value

        def __setattr__(self, key, value):
            """Called when setting an attribute"""
            if key == "overwrite":
                value = self._normalize_overwrite(value)
            # the effective settings are derived from these three, so any of them
            # changing has to rebuild them
            if key not in ("model", "overwrite", "per_property"):
                super().__setattr__(key, value)
                return
            previous = getattr(self, key)
            super().__setattr__(key, value)
            try:
                self._sync_per_property()
            except ValueError:
                # _sync_per_property() rejects before it touches _per_property,
                # so restoring the field is enough to undo the assignment. Leaving
                # a rejected value in place would let it take effect later, on the
                # next assignment that happens to be accepted.
                super().__setattr__(key, previous)
                raise

        def __init__(self, **data):
            """Called after validation. Sets the fallback for every property that
            has not been specified in per_property."""
            super().__init__(**data)
            # routed through __setattr__, which normalizes and rebuilds
            self.overwrite = self.overwrite
            # todo: from class definition get properties with hidden /
            #  read_only option  #  those can be safely overwritten - set the to True

        def _sync_per_property(self) -> None:
            """Rebuild the effective overwrite setting of every model field."""
            if self.per_property and isinstance(
                self.overwrite, AddOverwriteClassOptions
            ):
                # _apply_overwrite_policy() short-circuits on 'replace remote'
                # and 'keep existing' before it looks at a single property, so
                # this combination would discard 'per_property' silently. Check
                # it here rather than in a validator so that it also holds when
                # either field is reassigned after construction.
                raise ValueError(
                    f"'per_property' cannot be combined with overwrite="
                    f"'{self.overwrite.value}', which acts on the entity as a "
                    f"whole. Use an OverwriteOptions value for 'overwrite'."
                )
            if self.per_property:
                unknown = [
                    key for key in self.per_property if key not in self.model.__fields__
                ]
                if unknown:
                    # validate_per_property() only runs at construction and when
                    # 'per_property' itself is assigned. Reassigning 'model' would
                    # otherwise just drop the now-unknown keys from the rebuilt
                    # mapping, leaving a setting that silently never applies.
                    raise ValueError(
                        f"Property not found in model '{self.model.__name__}': "
                        f"{', '.join(unknown)}"
                    )
            per_property_ = self.per_property or {}
            self._per_property = {
                field_name: per_property_.get(field_name, self.overwrite)
                for field_name in self.model.__fields__.keys()
            }

        def get_overwrite_setting(self, property_name: str) -> OverwriteOptions:
            """Returns the fallback overwrite option for the given field name"""
            return self._per_property.get(property_name, self.overwrite)

    class _ApplyOverwriteParam(OswBaseModel):
        page: WtPage
        entity: OswBaseModel  # actually model.Entity but this causes the "type" error
        policy: Union[OSW.OverwriteClassParam, OVERWRITE_CLASS_OPTIONS]
        namespace: Optional[str]
        remove_empty: Optional[bool] = True
        inplace: Optional[bool] = False
        debug: Optional[bool] = False
        offline: Optional[bool] = False

        class Config:
            arbitrary_types_allowed = True

        @validator("entity")
        def validate_entity(cls, entity, values):
            """Make sure that the passed entity has the same uuid as the page"""
            page: WtPage = values.get("page")
            if not page.exists:  # Guard clause
                return entity
            jsondata = page.get_slot_content("jsondata")
            if jsondata is None:  # Guard clause
                title = title_from_full_title(page.title)
                try:
                    uuid_from_title = get_uuid_from_osw_id(title)
                except ValueError:
                    _logger.error(
                        f"UUID could not be determined from title: '{title}', "
                        f"nor fromjsondata: {jsondata}"
                    )
                    return entity
                if str(uuid_from_title) != str(entity.uuid):
                    raise ValueError(
                        f"UUID mismatch: Page UUID: {uuid_from_title}, "
                        f"Entity UUID: {entity.uuid}"
                    )
                return entity
            page_uuid = str(jsondata.get("uuid"))
            entity_uuid = str(getattr(entity, "uuid", None))
            if page_uuid != entity_uuid or page_uuid == str(None):
                # Comparing string type UUIDs
                raise ValueError(
                    f"UUID mismatch: Page UUID: {page_uuid}, Entity UUID: {entity_uuid}"
                )
            return entity

        def __init__(self, **data):
            super().__init__(**data)
            if self.namespace is None:
                self.namespace = get_namespace(self.entity)
            if self.namespace is None:
                raise ValueError("Namespace could not be determined.")
            if not isinstance(self.policy, OSW.OverwriteClassParam):
                self.policy = OSW.OverwriteClassParam(
                    model=self.entity.__class__,
                    overwrite=self.policy,
                )

    def _check_property_title_unchanged(
        self, entity: model.Entity, entity_title: str
    ) -> None:
        """Raises if a property page with the uuid of 'entity' exists under another
        title, since writing would create a second property page with that uuid.

        Parameters
        ----------
        entity
            The property entity about to be stored
        entity_title
            The full target page title, e.g. 'Property:HasName'

        Raises
        ------
        ValueError
            If the wiki holds the uuid on a differing 'Property:' page
        """
        uuid = getattr(entity, "uuid", None)
        if not uuid:
            return

        def normalize(full_title: str) -> str:
            # MediaWiki: '_' equals ' ' and the first character is case-insensitive
            namespace, _sep, name = full_title.replace("_", " ").partition(":")
            return f"{namespace}:{name[:1].upper()}{name[1:]}"

        # the base Entity @context maps uuid to the SMW property HasUuid
        existing = self.site.semantic_search(f"[[HasUuid::{uuid!s}]]")
        existing = [t for t in existing if t.startswith("Property:")]
        differing = [t for t in existing if normalize(t) != normalize(entity_title)]
        if not differing:
            return
        existing_str = ", ".join(f"'{t}'" for t in differing)
        raise ValueError(
            f"Cannot store property with uuid {uuid}: the wiki already holds it "
            f"as {existing_str}, but the target title is '{entity_title}'. "
            "Writing would create a second property page with the same uuid, "
            "which happens when 'name' (or 'meta.wiki_page.title') changed. "
            "If a replacement/rename of the property is intended, move the page "
            f"'{differing[0]}' to '{entity_title}' in the wiki first, then repeat "
            "the update. Otherwise keep the original 'name', or pass the existing "
            "title in 'meta.wiki_page.title'."
        )

    @staticmethod
    def _apply_overwrite_policy(param: OSW._ApplyOverwriteParam) -> WtPage:
        if param.inplace:
            page = param.page
        else:
            page = deepcopy(param.page)
        entity_title = f"{param.namespace}:{get_title(param.entity)}"

        def set_content(content_to_set: dict) -> None:
            if param.debug:
                _logger.debug(f"content_to_set: {content_to_set!s}")
            for slot_ in content_to_set.keys():
                page.set_slot_content(slot_, content_to_set[slot_])

        # Create a variable to hold the new content
        new_content = {
            # required for json parsing and header rendering
            "header": "{{#invoke:Entity|header}}",
            # required for footer rendering
            "footer": "{{#invoke:Entity|footer}}",
        }
        # Take the shortcut if
        # 1. page does not exist AND any setting of overwrite
        # 2. overwrite is "replace remote"
        if (
            not page.exists
            or param.policy.overwrite == AddOverwriteClassOptions.replace_remote
            or param.offline is True
        ):
            # Use pydantic serialization, skip none values:
            new_content["jsondata"] = json.loads(param.entity.json(exclude_none=True))
            if param.remove_empty:
                remove_empty(new_content["jsondata"])
            set_content(new_content)
            page.changed = True
            return page  # Guard clause --> exit function
        # 3. pages does exist AND overwrite is "keep existing"
        if (
            page.exists
            and param.policy.overwrite == AddOverwriteClassOptions.keep_existing
        ):
            _logger.warning(
                f"Entity '{entity_title}' already exists and won't be stored "
                f"with overwrite set to 'keep existing'!"
            )
            return page  # Guard clause --> exit function
        # Apply the overwrite logic in any other case
        # 4. If per_property was None  -> overwrite will be used as a fallback
        # 4.1 If overwrite is True ---> overwrite existing properties
        # 4.2 If overwrite is False --> don't overwrite existing properties
        # 4.3 If overwrite is "only empty" --> overwrite existing properties if
        #     they are empty
        # * Download page
        # * Merge slots selectively based on per_property

        # Create variables to hold local and remote content prior to merging
        local_content = {}
        remote_content = {}
        # Get the remote content
        for slot in ["jsondata", "header", "footer"]:  # SLOTS:
            remote_content[slot] = page.get_slot_content(slot)
            # Todo: remote content does not contain properties that are not set
        if param.remove_empty:
            remove_empty(remote_content["jsondata"])
        if remote_content["header"]:  # not None or {} or ""
            new_content["header"] = remote_content["header"]
        if remote_content["footer"]:
            new_content["footer"] = remote_content["footer"]
        if param.debug:
            _logger.debug(f"'remote_content': {remote_content!s}")
        # Get the local content
        # Properties that are not set in the local content will be set to None
        # We want those not to be listed as keys
        local_content["jsondata"] = json.loads(param.entity.json(exclude_none=True))
        if param.remove_empty:
            # an empty value the caller assigned on purpose is how a property gets
            # cleared, so it has to survive remove_empty() and reach the merge
            # below, where step c) can let it win over the remote value
            explicitly_set_empty = _explicitly_set_empty(
                param.entity, local_content["jsondata"]
            )
            remove_empty(local_content["jsondata"])
            local_content["jsondata"].update(explicitly_set_empty)
        if param.debug:
            _logger.debug(f"'local_content': {local_content!s}")
        # Apply the overwrite logic
        # a) If there is a key in the remote content that is not in the local
        #    content, we have to keep it
        if remote_content["jsondata"] is None:
            remote_content["jsondata"] = {}
        new_content["jsondata"] = remote_content["jsondata"]
        # new_content["jsondata"] = {
        #     key: value
        #     for (key, value) in remote_content["jsondata"].items()
        #     if key not in local_content["jsondata"].keys()
        # }
        if param.debug:
            _logger.debug(f"'New content' after 'remote' update: {new_content!s}")
        # b) If there is a key in the local content that is not in the remote
        #    content, we have to keep it
        new_content["jsondata"].update({
            key: value
            for (key, value) in local_content["jsondata"].items()
            if key not in remote_content["jsondata"].keys()
        })
        if param.debug:
            _logger.debug(f"'New content' after 'local' update: {new_content!s}")
        # c) If there is a key in both contents, we have to apply the overwrite
        #    logic
        # todo: include logic for hidden and read_only properties!
        new_content["jsondata"].update({
            key: value
            for (key, value) in local_content["jsondata"].items()
            if param.policy.get_overwrite_setting(key) == OverwriteOptions.true
        })
        if param.debug:
            _logger.debug(f"'New content' after 'True' update: {new_content!s}")
        new_content["jsondata"].update({
            key: value
            for (key, value) in remote_content["jsondata"].items()
            if param.policy.get_overwrite_setting(key) == OverwriteOptions.false
        })
        if param.debug:
            _logger.debug(f"'New content' after 'False' update: {new_content!s}")
        new_content["jsondata"].update({
            key: value
            for (key, value) in local_content["jsondata"].items()
            if (
                param.policy.get_overwrite_setting(key) == OverwriteOptions.only_empty
                and is_empty(remote_content["jsondata"].get(key))
            )
        })
        if param.debug:
            _logger.debug(f"'New content' after 'only empty' update: {new_content!s}")
            _logger.debug(f"'New content' to be stored: {new_content!s}")
        set_content(new_content)
        return page  # Guard clause --> exit function

    class StoreEntityParam(OswBaseModel):
        entities: Union[OswBaseModel, List[OswBaseModel]]  # actually model.Entity
        """The entities to store. Can be a single entity or a list of entities."""
        namespace: Optional[str]
        """The namespace of the entities. If not set, the namespace is derived from the
        entity."""
        parallel: Optional[bool] = None
        """If set to True, the entities are stored in parallel."""
        overwrite: Optional[OVERWRITE_CLASS_OPTIONS] = "keep existing"
        """If no class specific overwrite setting is set, this setting is used."""
        overwrite_per_class: Optional[List[OSW.OverwriteClassParam]] = None
        """A list of OverwriteClassParam objects. If a class specific overwrite setting
        is set, this setting is used.

        Each object is copied when it is validated into this parameter, so it is a
        snapshot taken here: configure a policy fully before passing it, since
        mutating it afterwards no longer affects this StoreEntityParam.

        A class is identified by its OSW type. A subclass that does not redefine
        'type' therefore shares its parent's policy and cannot be given one of its
        own. Generated model classes always redefine it; hand-written subclasses
        such as the file controllers do not.
        """
        remove_empty: Optional[bool] = True
        """If true, remove key with an empty string value from the jsondata.

        A top-level property that was explicitly assigned an empty value is kept
        rather than stripped, so that '', [] or {} reaches the merge. Whether it
        then clears the stored value still depends on the overwrite setting for
        that property: 'true' clears it, 'only empty' clears it only if the stored
        value is empty too, and 'false' (or 'keep existing', the default) leaves
        the stored value in place.

        Assign None instead of an empty value for 'not known', otherwise the
        property is cleared on the wiki."""
        change_id: Optional[str] = None
        """ID to document the change. Entities within the same store_entity() call will
        share the same change_id. This parameter can also be used to link multiple
        store_entity() calls."""
        bot_edit: Optional[bool] = True
        """Mark the edit as bot edit,
        which hides the edit from the recent changes in the default filer"""
        edit_comment: Optional[str] = None
        """Additional comment to explain the edit."""
        meta_category_title: Optional[Union[str, List[str]]] = "Category:Category"
        debug: Optional[bool] = False
        offline: Optional[bool] = False
        """If set to True, the processed entities are not upload but only returned as WtPages.
        Can be used to create WtPage objects from entities without uploading them."""
        verify_write: Optional[bool] = True
        """If set to True, the existence of every edited page is queried after the
        upload. A page that does not exist afterwards is reported in
        StoreEntityResult.failed instead of StoreEntityResult.pages. This costs one
        additional API request per 50 edited pages, and one further request some
        seconds later if a page is reported as missing. If the query itself fails,
        the pages are reported as stored and an error is logged. Has no effect if
        'offline' is True."""
        _overwrite_per_class: Dict[str, OSW.OverwriteClassParam] = PrivateAttr()
        """Private attribute, for internal use only. Maps the OSW type of a model
        class to its policy. Use 'overwrite_per_class' instead."""

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.entities, list):
                self.entities = [self.entities]
            if self.change_id is None:
                self.change_id = str(uuid4())
            for entity in self.entities:
                try:
                    if getattr(entity, "meta", None) is None:
                        entity.meta = model.Meta()
                    if entity.meta.change_id is None:
                        entity.meta.change_id = []
                    if self.change_id not in entity.meta.change_id:
                        entity.meta.change_id.append(self.change_id)
                except (ValueError, AttributeError):
                    pass  # entity model doesn't have meta field
            if len(self.entities) > 5 and self.parallel is None:
                self.parallel = True
            if self.parallel is None:
                self.parallel = (
                    True  # Set to True after implementation of asynchronous upload
                )
            if self.overwrite is None:
                self.overwrite = self.__fields__["overwrite"].get_default()
            self._overwrite_per_class = {}
            if self.overwrite_per_class is not None:
                for param in self.overwrite_per_class:
                    model_type = param.model.__fields__["type"].get_default()[0]
                    declared = self._overwrite_per_class.get(model_type)
                    if declared is not None:
                        other = declared.model
                        detail = ""
                        # issubclass(X, X) is True, so the same class declared
                        # twice would otherwise be blamed on inheritance
                        if param.model is not other and (
                            issubclass(param.model, other)
                            or issubclass(other, param.model)
                        ):
                            detail = (
                                " A subclass that does not redefine 'type' inherits "
                                "it, so store_entity() cannot tell the two apart. "
                                "Declare a single OverwriteClassParam for both."
                            )
                        raise ValueError(
                            f"More than one OverwriteClassParam for the type "
                            f"'{model_type}' has been passed in the list to "
                            f"'overwrite_per_class': '{other.__name__}' and "
                            f"'{param.model.__name__}'.{detail}"
                        )
                    self._overwrite_per_class[model_type] = param

    class StoreEntityResult(OswBaseModel):
        """Result of store_entity()"""

        change_id: str
        """The ID of the change"""
        pages: Dict[str, WtPage]
        """The pages that have been successfully processed, keyed by full page title.
        On partial failure this contains only the successfully-processed pages.
        Includes the pages listed in 'skipped', which were left untouched."""
        skipped: Dict[str, WtPage] = {}
        """Existing pages that were not written because the applicable overwrite
        setting was 'keep existing', keyed by full page title. These also appear in
        'pages'; subtract them to get the pages that were actually written."""
        failed: Dict[str, Exception] = {}
        """Entities that could not be stored, mapped to the exception that caused the
        failure. Empty on full success. The key is the full page title where one could
        be determined. For an entity whose title or namespace could not be resolved it
        falls back to the entity name, then to its uuid, then to 'unknown', so do not
        parse this key as 'namespace:title'."""

        class Config:
            arbitrary_types_allowed = True

    class StoreEntityPartialError(Exception):
        """Raised by store_entity() when one or more entities could not be stored.

        Carries the partial ``StoreEntityResult`` so callers can learn exactly which
        entities were written (``stored``), which existed already and were left
        untouched by 'keep existing' (``skipped``), and which failed (``failed`` /
        ``result.failed``) without a separate existence query.
        """

        def __init__(self, result: OSW.StoreEntityResult):
            self.result = result
            # a page kept by 'keep existing' was not written, so it does not
            # belong in 'stored'. 'result.pages' still lists it, for callers
            # that only care about which entities are on the wiki afterwards.
            self.skipped = list(result.skipped.keys())
            self.stored = [
                title for title in result.pages if title not in result.skipped
            ]
            self.failed = result.failed
            total = len(result.pages) + len(result.failed)
            failed_titles = ", ".join(result.failed.keys())
            super().__init__(
                f"store_entity failed for {len(result.failed)} of {total} "
                f"entities: {failed_titles}"
            )

    class PageNotCreatedError(Exception):
        """Raised for a page that does not exist after store_entity() edited it.

        The edit was sent and no exception was raised, but the page is absent when
        the wiki is asked afterwards. A form or template driven creation step on
        the category can reject the content server-side without reporting an error
        to the API client.
        """

        def __init__(self, title: str):
            self.title = title
            super().__init__(
                f"Page '{title}' does not exist after the edit. The write was "
                f"rejected by the wiki without an error response."
            )

    def _get_missing_page_titles(
        self, titles: List[str], confirm_delay_s: int = 5
    ) -> List[str]:
        """Returns those of the given page titles that do not exist on the wiki.

        A title the wiki reports as missing is queried a second time after
        confirm_delay_s seconds. A read can be answered by a database replica that
        does not have the write yet, and a title that is still absent seconds later
        is not explained by that lag.

        Parameters
        ----------
        titles:
            Full page titles to check.
        confirm_delay_s:
            Seconds to wait before the second query. Set to 0 to query only once.
        """
        missing = self._query_missing_page_titles(titles)
        if missing and confirm_delay_s:
            sleep(confirm_delay_s)
            missing = self._query_missing_page_titles(missing)
        return missing

    def _query_missing_page_titles(self, titles: List[str]) -> List[str]:
        """Asks the wiki once which of the given page titles do not exist.

        The query goes to the MediaWiki API directly and not through
        WtSite.get_page(), because the page cache would answer with the state from
        before the write.

        Parameters
        ----------
        titles:
            Full page titles to check.
        """
        missing = []
        batch_size = 50  # maximum number of titles per API query
        for start in range(0, len(titles), batch_size):
            batch = titles[start : start + batch_size]
            result = self.mw_site.api(
                "query", titles="|".join(batch), prop="info", format="json"
            )
            query = result.get("query", {})
            # the API normalizes titles, map them back to what was requested
            normalized = {n["to"]: n["from"] for n in query.get("normalized", [])}
            for page_info in query.get("pages", {}).values():
                if "missing" in page_info:
                    title = page_info.get("title")
                    missing.append(normalized.get(title, title))
        return missing

    def store_entity(
        self, param: Union[StoreEntityParam, OswBaseModel, List[OswBaseModel]]
    ) -> StoreEntityResult:
        """stores the given dataclass instance as OSW page by calling BaseModel.json()

        Parameters
        ----------
        param:
            StoreEntityParam, the dataclass instance or a list of instances
        """
        if isinstance(param, list):
            param = OSW.StoreEntityParam(entities=param)
        elif not isinstance(param, OSW.StoreEntityParam):
            # Accept any OswBaseModel / Entity / Controller instance
            param = OSW.StoreEntityParam(entities=[param])
        if not isinstance(param.entities, list):
            param.entities = [param.entities]

        param: OSW.StoreEntityParam = param

        max_index = len(param.entities)
        created_pages = {}
        skipped_pages = {}
        edited_titles = set()
        """Titles of the pages an edit was sent for, to be verified below."""

        meta_category_templates = {}
        definitions_section = False
        if param.namespace == "Category":
            meta_category_titles = param.meta_category_title
            if not isinstance(meta_category_titles, list):
                meta_category_titles = [meta_category_titles]

            def get_pages(titles):
                return self.site.get_page(WtSite.GetPageParam(titles=titles)).pages

            # The templates follow the allOf chain of the schema of the meta
            # categories, like the form editor does. subclass_of is not used:
            # Category:Category has no subclass_of but an allOf to CharacteristicType
            template_titles = collect_category_template_titles(
                get_pages, meta_category_titles
            )
            for page in get_pages(template_titles):
                template_str = page.get_slot_content("schema_template")
                if template_str:
                    meta_category_templates[page.title] = compile_handlebars_template(
                        template_str
                    )
            definitions_section = CHARACTERISTIC_TYPE_TITLE in template_titles
            # keep the order of the list, the most generic template first
            meta_category_templates = {
                t: meta_category_templates[t]
                for t in template_titles
                if t in meta_category_templates
            }

        def store_entity_(
            entity_: model.Entity,
            namespace_: str = None,
            index: int = None,
            overwrite_class_param: OSW.OverwriteClassParam = None,
        ) -> None:
            try:
                title_ = get_title(entity_)
            except Exception as e:
                entity_name = getattr(entity_, "name", None) or getattr(
                    entity_, "uuid", "unknown"
                )
                # raise instead of returning: a plain return is not an exception,
                # so the collector loop below would record the entity in neither
                # created_pages nor failed and store_entity would report success
                raise ValueError(
                    f"Error getting title for entity '{entity_name}': {e}"
                ) from e
            if namespace_ is None:
                namespace_ = get_namespace(entity_)
            if namespace_ is None or title_ is None:
                entity_name = getattr(entity_, "name", None) or getattr(
                    entity_, "uuid", "unknown"
                )
                raise TypeError(
                    f"Unsupported entity type: namespace={namespace_}, "
                    f"title={title_}, entity name='{entity_name}', "
                    f"type={type(entity_).__name__}"
                )
            if overwrite_class_param is None:
                raise TypeError("'overwrite_class_param' must not be None!")
            entity_title = namespace_ + ":" + title_
            if namespace_ == "Property" and param.offline is not True:
                self._check_property_title_unchanged(entity_, entity_title)
            page = self._apply_overwrite_policy(
                OSW._ApplyOverwriteParam(
                    page=WtPage(
                        wtSite=self.site, title=entity_title, do_init=not param.offline
                    ),
                    entity=entity_,
                    namespace=namespace_,
                    policy=overwrite_class_param,
                    remove_empty=param.remove_empty,
                    debug=param.debug,
                    offline=param.offline,
                )
            )
            # _apply_overwrite_policy() returned the remote page untouched. The
            # schema regeneration below writes the jsonschema slot regardless of
            # the policy, which would edit a page the caller asked to keep.
            kept_existing = (
                page.exists
                # mirrors the branch order of _apply_overwrite_policy(), which
                # tests 'offline is True' before it tests 'keep existing'
                and param.offline is not True
                and overwrite_class_param.overwrite
                == AddOverwriteClassOptions.keep_existing
            )
            # _apply_overwrite_policy() replaces jsondata, header and footer for
            # this policy but returns the page with its remote jsonschema slot,
            # so the regeneration below has to start from an empty schema to
            # keep the promise that nothing of the remote page survives.
            replaced_remote = (
                overwrite_class_param.overwrite
                == AddOverwriteClassOptions.replace_remote
            )
            if not kept_existing and len(meta_category_templates.keys()) > 0:
                generated_schemas = {}
                generation_failed = False
                try:
                    jsondata = page.get_slot_content("jsondata")
                    if param.remove_empty:
                        remove_empty(jsondata)

                    for key in meta_category_templates:
                        meta_category_template = meta_category_templates[key]
                        schema_str = eval_compiled_handlebars_template(
                            meta_category_template,
                            escape_json_strings(jsondata),
                            {
                                "_page_title": entity_title,  # Legacy
                                "_current_subject_": entity_title,
                            },
                        )
                        generated_schemas[key] = json.loads(schema_str)
                except Exception as e:
                    # the loop stops at the first template that fails, so what
                    # it collected so far is an incomplete generation
                    generation_failed = True
                    _logger.error(
                        f"Schema generation from template failed for {entity_}: {e}"
                    )

                mode = AggregateGeneratedSchemasParamMode.ROOT_LEVEL
                # Put the generated schema in the definitions section when the
                # templates include CharacteristicType, like the form editor does.
                if definitions_section:
                    mode = AggregateGeneratedSchemasParamMode.DEFINITIONS_SECTION
                definitions = (
                    mode == AggregateGeneratedSchemasParamMode.DEFINITIONS_SECTION
                )

                # Leave the stored slot alone unless every template rendered.
                # The form editor aborts the save in the same case: writing only
                # the part that did render would replace the stored section with
                # a fragment and drop what the failing templates contribute.
                if generated_schemas and not generation_failed:
                    stored_schema = page.get_slot_content("jsonschema")
                    if not isinstance(stored_schema, dict):
                        if stored_schema:
                            _logger.warning(
                                f"The jsonschema slot of '{entity_title}' does "
                                "not hold an object and is replaced."
                            )
                        stored_schema = {}
                    if replaced_remote:
                        stored_schema = {}
                    had_generated_section = (
                        isinstance(stored_schema.get(SCHEMA_DEF_KEY), dict)
                        and SCHEMA_GEN_DEF_KEY in stored_schema[SCHEMA_DEF_KEY]
                    )
                    # Regenerate the generated section from scratch.
                    # in both modes, like the form editor: a page that switched
                    # mode keeps a pointer to a section that no longer exists
                    remove_generated_schema_section(
                        stored_schema, SCHEMA_DEF_KEY, SCHEMA_GEN_DEF_KEY
                    )
                    if definitions:
                        # @context belongs at the root, so it cannot be dropped
                        # together with the generated section and is rebuilt on
                        # its own, also when no template emits one, so stale
                        # mappings go. ROOT_LEVEL is left out on purpose: its
                        # templates emit parent references only.
                        generated_contexts = [
                            generated_schema.pop("@context")
                            for generated_schema in generated_schemas.values()
                            if "@context" in generated_schema
                        ]
                        apply_generated_jsonld_context(
                            stored_schema, generated_contexts, had_generated_section
                        )
                    new_schema = aggregate_generated_schemas(
                        AggregateGeneratedSchemasParam(
                            target_schema=stored_schema,
                            generated_schemas=generated_schemas,
                            mode=mode,
                            def_key=SCHEMA_DEF_KEY,
                            gen_def_key=SCHEMA_GEN_DEF_KEY,
                        )
                    ).aggregated_schema
                    generated_section = (new_schema.get(SCHEMA_DEF_KEY) or {}).get(
                        SCHEMA_GEN_DEF_KEY
                    )
                    if definitions and isinstance(generated_section, dict):
                        strip_root_identity_members(new_schema, generated_section)
                        if not had_generated_section:
                            # the save that moves the schema into the definitions
                            # section layout: the root still holds a copy of the
                            # template output, which would override it from now on
                            strip_root_members_equal_to_generated(
                                new_schema, generated_section
                            )
                    page.set_slot_content("jsonschema", new_schema)
            if param.offline is False and not kept_existing:
                page.edit(
                    param.edit_comment, bot_edit=param.bot_edit
                )  # will set page.changed if the content of the page has changed
                edited_titles.add(page.title)
            if not param.offline and page.changed:
                if index is None:
                    _logger.info(f"Entity stored at '{page.get_url()}'.")
                else:
                    _logger.info(
                        f"({index + 1}/{max_index}) Entity stored at "
                        f"'{page.get_url()}'."
                    )
            created_pages[page.title] = page
            if kept_existing:
                skipped_pages[page.title] = page

        sorted_entities = OSW.sort_list_of_entities_by_class(param.entities)
        _logger.info(
            "Entities to be uploaded have been sorted according to their type.\n"
            "If you would like to overwrite existing entities or properties, "
            "pass a StoreEntityParam to store_entity() with "
            "attribute 'overwrite' or 'overwrite_per_class' set to, e.g., "
            "True."
        )

        class UploadObject(BaseModel):
            entity: OswBaseModel
            # Actually model.Entity but this causes the "type" error
            namespace: Optional[str]
            index: int
            overwrite_class_param: OSW.OverwriteClassParam

        upload_object_list: List[UploadObject] = []

        upload_index = 0
        for class_type, entities in sorted_entities.by_type.items():
            # Try to get a class specific overwrite setting
            class_param = param._overwrite_per_class.get(class_type, None)
            if class_param is None:
                entity_model = entities[0].__class__
                class_param = OSW.OverwriteClassParam(
                    model=entity_model,
                    overwrite=param.overwrite,
                )
                if param.debug:
                    _logger.debug(
                        f"Now adding entities of class type '{class_type}' "
                        f"({entity_model.__name__}) to upload list. No class specific"
                        f" overwrite setting found. Using fallback option '"
                        f"{param.overwrite}' for all entities of this class."
                    )
            for entity in entities:
                upload_object_list.append(
                    UploadObject(
                        entity=entity,
                        namespace=param.namespace,
                        index=upload_index,
                        overwrite_class_param=class_param,
                    )
                )
                upload_index += 1

        def handle_upload_object_(upload_object: UploadObject) -> None:
            # Let exceptions propagate: the caller collects them per entity below,
            # so a single failure neither aborts the batch nor is silently
            # swallowed. store_entity_ records a page in created_pages whenever it
            # reaches its last statement, which only means that nothing raised.
            # Whether the page exists afterwards is checked by the verification
            # step below.
            store_entity_(
                upload_object.entity,
                upload_object.namespace,
                upload_object.index,
                upload_object.overwrite_class_param,
            )

        def failure_title_(upload_object: UploadObject) -> str:
            """Best-effort full page title of a failed entity, for error reporting."""
            try:
                namespace = upload_object.namespace or get_namespace(
                    upload_object.entity
                )
                return f"{namespace}:{get_title(upload_object.entity)}"
            except Exception:
                return (
                    getattr(upload_object.entity, "name", None)
                    or getattr(upload_object.entity, "uuid", None)
                    or "unknown"
                )

        if param.parallel:
            # return_exceptions=True keeps results aligned with upload_object_list
            # and lets every entity be attempted even if some fail.
            results = parallelize(
                handle_upload_object_,
                upload_object_list,
                flush_at_end=param.debug,
                return_exceptions=True,
            )
        else:
            results = []
            for upload_object in upload_object_list:
                try:
                    handle_upload_object_(upload_object)
                    results.append(None)
                except Exception as e:
                    results.append(e)

        failed: Dict[str, Exception] = {}
        for upload_object, result in zip(upload_object_list, results):
            if isinstance(result, Exception):
                title = failure_title_(upload_object)
                _logger.error(f"Error storing entity '{title}': {result}")
                failed[title] = result

        if param.verify_write and not param.offline and edited_titles:
            # An edit that raised no exception is not proof that the page exists:
            # a form or template driven creation step can reject the content
            # server-side. page.changed is no help either, it is True in that case.
            titles_to_verify = [
                title for title in edited_titles if title in created_pages
            ]
            try:
                missing_titles = self._get_missing_page_titles(titles_to_verify)
            except Exception as e:
                # A failed query is no evidence that the writes failed. Report it
                # and keep the pages, instead of discarding everything this call
                # has collected so far.
                missing_titles = []
                _logger.error(
                    f"Could not verify {len(titles_to_verify)} stored pages, they "
                    f"are reported as stored without being checked: {e}"
                )
            for title in missing_titles:
                error = OSW.PageNotCreatedError(title)
                _logger.error(f"Error storing entity '{title}': {error}")
                failed[title] = error
                del created_pages[title]

        store_result = OSW.StoreEntityResult(
            change_id=param.change_id,
            pages=created_pages,
            skipped=skipped_pages,
            failed=failed,
        )
        if failed:
            # Surface partial/total failure so callers cannot mistake a dropped
            # page for a success. The result (successes + failures) rides along.
            raise OSW.StoreEntityPartialError(store_result)
        return store_result

    class DeleteEntityParam(OswBaseModel):
        entities: Union[OswBaseModel, List[OswBaseModel]]
        comment: Optional[str] = None
        parallel: Optional[bool] = None
        debug: Optional[bool] = False

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.entities, list):
                self.entities = [self.entities]
            if len(self.entities) > 5 and self.parallel is None:
                self.parallel = True
            if self.parallel is None:
                self.parallel = False

    def delete_entity(
        self,
        entity: Union[OswBaseModel, List[OswBaseModel], DeleteEntityParam],
        comment: str = None,
    ):
        """Deletes the given entity/entities from the OSW instance."""
        if not isinstance(entity, OSW.DeleteEntityParam):
            entity = OSW.DeleteEntityParam(entities=entity)
        if comment is not None:
            entity.comment = comment

        def delete_entity_(entity_, comment_: str = None):
            """Deletes the given entity from the OSW instance.

            Parameters
            ----------
            entity_:
                The dataclass instance to delete
            comment_:
                Command for the change log, by default None
            """
            namespace_ = None
            if hasattr(entity_, "meta"):
                if entity_.meta and entity_.meta.wiki_page:
                    if entity_.meta.wiki_page.namespace:
                        namespace_ = entity_.meta.wiki_page.namespace
            if namespace_ is None:
                namespace_ = get_namespace(entity_)
            title_ = get_title(entity_)
            if namespace_ is None or title_ is None:
                _logger.error("Unsupported entity type")
                return
            entity_title = namespace_ + ":" + title_
            page = self.site.get_page(WtSite.GetPageParam(titles=[entity_title])).pages[
                0
            ]

            if page.exists:
                page.delete(comment_)
                _logger.info("Entity deleted: " + page.get_url())
            else:
                _logger.warning(f"Entity '{entity_title}' does not exist!")

        if entity.parallel:
            _ = parallelize(
                delete_entity_,
                entity.entities,
                flush_at_end=entity.debug,
                comment_=entity.comment,
            )
        else:
            _ = [delete_entity_(e, entity.comment) for e in entity.entities]

    class QueryInstancesParam(OswBaseModel):
        categories: Union[
            Union[str, Type[OswBaseModel]], List[Union[str, Type[OswBaseModel]]]
        ]
        parallel: Optional[bool] = None
        debug: Optional[bool] = False
        limit: Optional[int] = 1000
        _category_string_parts: List[Dict[str, str]] = PrivateAttr()
        _titles: List[str] = PrivateAttr()

        @staticmethod
        def get_full_page_name_parts(
            category_: Union[str, Type[OswBaseModel]],
        ) -> Dict[str, str]:
            error_msg = (
                f"Category must be a string like 'Category:<category name>' or a "
                f"dataclass subclass with a 'type' attribute. This error occurred on "
                f"'{category_!s}'"
            )
            if isinstance(category_, str):
                string_to_split = category_
            elif issubclass(category_, OswBaseModel):
                type_ = category_.__fields__.get("type")
                if getattr(type_, "default", None) is None:
                    raise TypeError(error_msg)
                string_to_split = type_.default[0]
            else:
                raise TypeError(error_msg)
            if "Category:" not in string_to_split:
                raise TypeError(error_msg)
            return {
                "namespace": string_to_split.split(":")[0],
                "title": string_to_split.split(":")[-1],
            }

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.categories, list):
                self.categories = [self.categories]
            if len(self.categories) > 5 and self.parallel is None:
                self.parallel = True
            if self.parallel is None:
                self.parallel = False
            self._category_string_parts = [
                OSW.QueryInstancesParam.get_full_page_name_parts(cat)
                for cat in self.categories
            ]
            self._titles = [parts["title"] for parts in self._category_string_parts]

    def query_instances(
        self, category: Union[str, Type[OswBaseModel], OSW.QueryInstancesParam]
    ) -> List[str]:
        if not isinstance(category, OSW.QueryInstancesParam):
            category = OSW.QueryInstancesParam(categories=category)
        page_titles = category._titles
        search_param = SearchParam(
            query=[f"[[HasType::Category:{page_title}]]" for page_title in page_titles],
            **category.dict(
                exclude={"categories", "_category_string_parts", "_titles"}
            ),
        )
        full_page_titles = self.site.semantic_search(search_param)
        return full_page_titles

    class JsonLdMode(str, Enum):
        """enum for jsonld processing mode"""

        expand = "expand"
        flatten = "flatten"
        compact = "compact"
        frame = "frame"

    class ExportJsonLdParams(OswBaseModel):
        context_loader_config: Optional[WtSite.JsonLdContextLoaderParams] = None
        """The configuration for the JSON-LD context loader."""
        entities: Union[OswBaseModel, List[OswBaseModel]]
        """The entities to convert to JSON-LD. Can be a single entity or a list of
        entities."""
        id_keys: Optional[List[str]] = Field(default=["osw_id"])
        """The keys to use as @id in the JSON-LD output. If not found in the entity at root
        level, the full page title is used."""
        resolve_context: Optional[bool] = True
        """If True, remote context URLs are resolved."""
        mode: Optional[OSW.JsonLdMode] = "expand"
        """The JSON-LD processing mode to apply if resolve_context is True."""
        context: Optional[Union[str, list, Dict[str, Any]]] = None
        """The JSON-LD context to apply. Replaces any existing context."""
        additional_context: Optional[Union[str, list, Dict[str, Any]]] = None
        """The JSON-LD context to apply on top of the existing context."""
        frame: Optional[Dict[str, Any]] = None
        """The JSON-LD frame to use for framed mode. If not set, the existing context is used"""
        build_rdf_graph: Optional[bool] = False
        """If True, the output is a graph."""
        debug: Optional[bool] = False
        """If True, debug information is printed."""

        class Config:
            arbitrary_types_allowed = True

        def __init__(self, **data):
            super().__init__(**data)
            if not isinstance(self.entities, list):
                self.entities = [self.entities]

    class ExportJsonLdResult(OswBaseModel):
        documents: List[Union[Dict[str, Any]]]
        """A single JSON-LD document per entity"""
        graph_document: Dict[str, Any] = None
        """A single JSON-LD document with a @graph element containing all entities"""
        graph: rdflib.Graph = None
        """RDF graph containing all entities. Build only if build_rdf_graph is True"""

        class Config:
            arbitrary_types_allowed = True

    def export_jsonld(self, params: ExportJsonLdParams) -> ExportJsonLdResult:
        """Exports the given entity/entities as JSON-LD."""

        if params.resolve_context:
            jsonld.set_document_loader(
                self.site.get_jsonld_context_loader(params.context_loader_config)
            )

        documents = []
        graph_document = {"@graph": []}
        graph = None
        if params.build_rdf_graph:
            graph = rdflib.Graph()
            prefixes = self.site.get_prefix_dict()
            for prefix in prefixes:
                graph.bind(prefix, prefixes[prefix])

        for e in params.entities:
            data = json.loads(e.json(exclude_none=True, indent=4, ensure_ascii=False))

            data["@context"] = []
            if params.id_keys is not None:
                # append "@id" mappings to the context in an additional object
                id_mapping = {}
                for k in params.id_keys:
                    id_mapping[k] = "@id"
                data["@context"].append(id_mapping)
            if params.context is None:
                for t in e.type:
                    data["@context"].append("/wiki/" + t)
                if params.context is not None:
                    data["@context"].append(params.context)
            else:
                data["@context"].append(self.site.get_jsonld_context_prefixes())
                if isinstance(params.context, list):
                    data["@context"].extend(params.context)
                else:
                    data["@context"].append(params.context)
            if params.additional_context is not None:
                if data["@context"] is None:
                    data["@context"] = []
                elif not isinstance(data["@context"], list):
                    data["@context"] = [data["@context"]]
                data["@context"].append(params.additional_context)

            # if none of the id_keys is found, use the full title
            if not any(k in data for k in params.id_keys):
                data["@id"] = get_full_title(e)

            if params.resolve_context:
                graph_document["@graph"].append(jsonld.expand(data))
                if params.mode == "expand":
                    data = jsonld.expand(data)
                    if isinstance(data, list) and len(data) > 0:
                        data = data[0]
                elif params.mode == "flatten":
                    data = jsonld.flatten(data)
                elif params.mode == "compact":
                    # data = jsonld.expand(data)
                    # if isinstance(data, list): data = data[0]
                    data = jsonld.compact(
                        data,
                        data["@context"] if params.context is None else params.context,
                    )
                elif params.mode == "frame":
                    data = jsonld.frame(
                        data,
                        (
                            {"@context": data["@context"]}
                            if params.frame is None
                            else params.frame
                        ),
                    )

                if params.build_rdf_graph:
                    graph.parse(data=json.dumps(data), format="json-ld")

            documents.append(data)

        result = OSW.ExportJsonLdResult(
            documents=documents, graph_document=graph_document, graph=graph
        )
        return result


OSW._ApplyOverwriteParam.update_forward_refs()
OSW.StoreEntityParam.update_forward_refs()
OSW.ExportJsonLdParams.update_forward_refs()
