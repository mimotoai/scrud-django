"""The operation's fact names are reserved (#60, spec 2026-12-06 Part 2 §1):
``scrud_django.W013`` for a type registered by code that declares one as a
top-level property, a 400 for a ``TypeDefinition`` that does."""

import json

import pytest

import scrud_django.ninja
from scrud_django import checks as scrud_checks
from scrud_django import families as public
from scrud_django import registration
from scrud_django.core.facts import RESERVED_NAMES
from scrud_django.models import ResourceType

from .fixtures import isolate_code_families, isolate_representations  # noqa: F401
from .test_type_definitions import (
    PREFIX,
    SLUG,
    THING,
    define,
    logged_in,
    refused,
)

BASE = "https://reserved-t6.test/types/"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)
    isolate_representations(monkeypatch)
    public.type_family(PREFIX)


def claim(iri, schema, label):
    spec = registration.json_resource_type_spec(iri, label, schema_func=lambda: schema)
    scrud_django.ninja.api(types=[spec], urls_namespace=f"t6-{label}", ui_types=False)


def w013():
    """The W013 warnings about this module's own types (IRIs under `BASE`):
    a type another module registered is none of these tests' business."""
    found = scrud_checks.check_reserved_fact_names(None)
    assert {warning.id for warning in found} <= {"scrud_django.W013"}, found
    return [w for w in found if isinstance(w.obj, str) and w.obj.startswith(BASE)]


@pytest.mark.django_db
def test_w013_names_a_code_type_declaring_a_reserved_property():
    reserved = BASE + "Reserved"
    claim(
        reserved,
        {"type": "object", "properties": {"requester": {"type": "string"}}},
        "reserved",
    )
    claim(
        BASE + "Fine",
        {"type": "object", "properties": {"owner": {"type": "string"}}},
        "fine",
    )
    (warning,) = w013()
    assert warning.id == "scrud_django.W013"
    assert reserved in warning.msg
    assert "'requester'" in warning.msg
    assert warning.obj == reserved


@pytest.mark.django_db
def test_w013_covers_every_reserved_name_and_the_other_registrations():
    from scrud_django.registration import ResourceTypeRegistration

    schema = {"type": "object", "properties": {n: {} for n in RESERVED_NAMES}}
    direct = BASE + "Direct"
    ResourceTypeRegistration(
        direct,
        slug="t6-direct",
        schema_func=lambda: json.dumps(schema),
        build_urls=False,
    )
    named = {w.msg.split("property ")[1].split(",")[0] for w in w013()}
    assert named == {repr(n) for n in RESERVED_NAMES}
    assert all(direct in w.msg for w in w013())


@pytest.mark.django_db
def test_w013_ignores_nested_properties():
    claim(
        BASE + "Nested",
        {
            "type": "object",
            "properties": {"meta": {"properties": {"stored": {"type": "string"}}}},
        },
        "nested",
    )
    assert w013() == []


@pytest.mark.django_db
def test_type_definition_with_reserved_property_is_refused(front_end):
    client = logged_in()
    schema = {"type": "object", "properties": {"stored": {"type": "string"}}}
    response = define(front_end, client, schema=schema)
    refused(response, "invalid", "stored", "reserved for grant conditions")
    body = response.json()
    assert body["type"].endswith("type-definition-invalid"), body
    assert body["status"] == 400
    assert not ResourceType.objects.filter(type_uri=THING).exists()
    assert not ResourceType.objects.filter(slug=SLUG).exists()


@pytest.mark.django_db
def test_nested_reserved_names_are_fine(front_end):
    client = logged_in()
    schema = {
        "type": "object",
        "properties": {
            "meta": {"type": "object", "properties": {"stored": {"type": "string"}}}
        },
    }
    assert define(front_end, client, schema=schema).status_code == 201
