import pytest
from django.test import override_settings
from safetydance import test_context
from safetydance_django.test import *  # noqa: F403, F401

import scrud_django.ninja
from scrud_django import registration
from scrud_django.core import urls as core_urls
from scrud_django.models import Resource, ResourceType
from scrud_django.registration import (
    code_claimed,
    delete_stored_type,
    get_resource_type_for,
    store_type,
)
from scrud_django.workflow import WORKFLOW_POLICY_TYPE_URI

from .fixtures import isolate_representations  # noqa: F401
from .steps import *  # noqa: F403

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}
CONTEXT = {"@context": {"a": "https://ex.test/a"}}
IRI = "https://ex.test/t/a"


@pytest.mark.django_db
@test_context
def test_store_type_creates_a_row_and_documents():
    store_type(IRI, "t-a", 1, SCHEMA, CONTEXT, using="default")
    stored = get_resource_type_for("t-a")
    assert stored.type_uri == IRI
    assert stored.revision == "1"
    assert stored.schema.content == SCHEMA
    assert stored.context.content == CONTEXT


@pytest.mark.django_db
@test_context
@override_settings(DEBUG=False)
def test_store_type_updates_in_place_outside_debug():
    first = store_type(IRI, "t-a", 1, SCHEMA, CONTEXT, using="default")
    new = {"type": "object"}
    second = store_type(IRI, "t-a", 2, new, CONTEXT, using="default")
    assert second.pk == first.pk
    assert second.schema.pk == first.schema.pk
    assert second.revision == "2"
    assert second.etag != first.etag
    assert ResourceType.objects.filter(type_uri=IRI).count() == 1
    assert get_resource_type_for("t-a").schema.content == new


@pytest.mark.django_db
@test_context
def test_delete_stored_type_removes_row_and_documents():
    stored = store_type(IRI, "t-a", 1, SCHEMA, CONTEXT, using="default")
    ids = [stored.schema.pk, stored.context.pk]
    delete_stored_type(stored, using="default")
    assert not ResourceType.objects.filter(type_uri=IRI).exists()
    assert not Resource.objects.filter(pk__in=ids).exists()


@pytest.mark.django_db
@test_context
def test_code_claimed(monkeypatch):
    isolate_representations(monkeypatch)
    assert code_claimed(WORKFLOW_POLICY_TYPE_URI)
    assert not code_claimed("https://ex.test/t/unknown")
    spec = registration.json_resource_type_spec(
        "https://ex.test/t/claimed", "claimed", schema_func=lambda: SCHEMA
    )
    scrud_django.ninja.api(types=[spec], urls_namespace="claim-test", ui_types=False)
    assert code_claimed("https://ex.test/t/claimed")


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
@test_context
def test_fixed_slugs_include_own_model_prefixes_of_unversioned_apis(monkeypatch):
    from django.urls import get_resolver

    get_resolver().url_patterns  # noqa: B018
    slugs = core_urls.fixed_slugs()
    assert "articles" in slugs
    assert "services" in slugs
    # R1: a router mounted at "" (a family router's) is never noted, or
    # every definition's slug would be refused.
    assert "" not in slugs
    monkeypatch.setattr(
        core_urls,
        "_fixed_slugs",
        {key: set(noted) for key, noted in core_urls._fixed_slugs.items()},
    )
    core_urls.note_fixed_slugs("store-type-r1", ["", "store-type-r1"])
    assert "" not in core_urls.fixed_slugs()
    assert "store-type-r1" in core_urls.fixed_slugs()


@pytest.mark.django_db
@test_context
def test_store_type_refuses_a_database_other_than_the_write_database():
    with pytest.raises(ValueError):
        store_type(IRI, "t-a", 1, SCHEMA, CONTEXT, using="elsewhere")
    assert not ResourceType.objects.filter(type_uri=IRI).exists()
