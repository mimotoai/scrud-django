"""The built-in ``TypeDefinition`` type: resource types made, revised and
removed through the API, on both front ends."""

import json

import pytest
from django.urls import reverse
from reversion.models import Version

from scrud_django import families as public
from scrud_django import registration, ui
from scrud_django.core import families, type_definitions
from scrud_django.core import urls as core_urls
from scrud_django.models import Resource, ResourceType
from scrud_django.ninja import routers
from scrud_django.ninja.api import RESERVED_SLUGS
from scrud_django.registration import (
    ResourceRegistration,
    get_resource_type_for,
    store_type,
    type_db,
)

from .factories import user_with
from .fixtures import isolate_code_families  # noqa: F401
from .front_ends import api_url
from .steps import PlainClient

PREFIX = "https://def-t5.test/types/"
THING = PREFIX + "Thing"
SLUG = "def-t5-thing"
SCHEMA = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
    },
}
SCHEMA_2 = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
        "size": {"type": "integer"},
    },
}
CONTEXT = {"@context": {"name": "https://def-t5.test/terms/name"}}
CONTEXT_2 = {"@context": {"name": "https://def-t5.test/terms/title"}}
LIST = "type-definitions-list"
FAMILIES = "type-families-list"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)


def definition_user(*type_uris):
    grants = {
        method: [
            public.TYPE_DEFINITION_TYPE_URI,
            public.TYPE_FAMILY_TYPE_URI,
            *type_uris,
        ]
        for method in ("http.GET", "http.POST", "http.PUT", "http.DELETE")
    }
    return user_with((grants, ""))


def logged_in(*type_uris):
    client = PlainClient()
    client.force_login(definition_user(*type_uris))
    return client


def define(front_end, client, type_uri=THING, slug=SLUG, **extra):
    body = dict(type_uri=type_uri, slug=slug, schema=SCHEMA, context=CONTEXT)
    body.update(extra)
    return client.post(api_url(front_end, LIST), body, format="json")


def replace(client, created, **changes):
    read = client.get(created["Location"])
    assert read.status_code == 200, read.content
    body = {**read.json(), **changes}
    return client.put(
        created["Location"], body, format="json", HTTP_IF_MATCH=read["ETag"]
    )


def refused(response, problem="invalid", *names):
    assert response.status_code == (409 if problem == "in-use" else 400), (
        response.content
    )
    text = response.content.decode()
    expected = "type-in-use" if problem == "in-use" else "type-definition-invalid"
    assert expected in text, text
    for name in names:
        assert name in text, (name, text)


def stored_definition():
    return Resource.objects.get(
        resource_type__type_uri=public.TYPE_DEFINITION_TYPE_URI,
        content__type_uri=THING,
    )


def store_thing(row, content):
    return ResourceRegistration.register_instance(
        Resource(content=content, resource_type=row)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("front_end", ["ninja"], indirect=True)
def test_a_definition_creates_a_type_served_at_once(front_end):
    client = logged_in(THING)
    created = define(front_end, client)
    assert created.status_code == 201, created.content
    response = client.post(f"/{SLUG}/", {"name": "first"}, format="json")
    assert response.status_code == 201, response.content


@pytest.mark.django_db
def test_creating_a_definition_writes_the_type_row(front_end):
    client = logged_in()
    created = define(front_end, client)
    assert created.status_code == 201, created.content
    row = get_resource_type_for(SLUG, using=type_db())
    assert row.type_uri == THING
    assert row.revision == "1"
    assert row.schema.content == SCHEMA
    assert row.context.content == CONTEXT
    read = client.get(created["Location"]).json()
    assert read["revision"] == 1
    assert read["served"] == {"*": "latest"}


@pytest.mark.django_db
def test_changing_the_schema_is_a_new_revision_in_place(front_end):
    client = logged_in()
    created = define(front_end, client)
    first = get_resource_type_for(SLUG, using=type_db())
    response = replace(client, created, schema=SCHEMA_2)
    assert response.status_code == 200, response.content
    assert response.json()["revision"] == 2
    second = get_resource_type_for(SLUG, using=type_db())
    assert second.pk == first.pk
    assert second.revision == "2"
    assert second.schema.content == SCHEMA_2
    assert ResourceType.objects.filter(type_uri=THING).count() == 1
    # The definition's own history holds each revision with its schema.
    history = {
        version.field_dict["content"]["revision"]: version.field_dict["content"][
            "schema"
        ]
        for version in Version.objects.get_for_object(stored_definition())
    }
    assert history == {1: SCHEMA, 2: SCHEMA_2}


@pytest.mark.django_db
def test_changing_only_served_or_context_keeps_or_bumps_as_specified(front_end):
    client = logged_in()
    created = define(front_end, client)
    served = {"*": "latest", "v1": "latest"}
    response = replace(client, created, served=served)
    assert response.status_code == 200, response.content
    assert response.json()["revision"] == 1
    assert response.json()["served"] == served
    assert get_resource_type_for(SLUG, using=type_db()).revision == "1"
    response = replace(client, created, context=CONTEXT_2)
    assert response.status_code == 200, response.content
    assert response.json()["revision"] == 2
    row = get_resource_type_for(SLUG, using=type_db())
    assert row.revision == "2"
    assert row.context.content == CONTEXT_2


@pytest.mark.django_db
def test_an_echoed_old_revision_is_overwritten(front_end):
    client = logged_in()
    created = define(front_end, client, revision=7)
    assert created.status_code == 201, created.content
    assert client.get(created["Location"]).json()["revision"] == 1
    assert replace(client, created, schema=SCHEMA_2).json()["revision"] == 2
    # A client echoing an old revision with no change keeps the current one.
    response = replace(client, created, revision=1)
    assert response.status_code == 200, response.content
    assert response.json()["revision"] == 2
    assert get_resource_type_for(SLUG, using=type_db()).revision == "2"
    # And one claiming a later revision with a change gets the next one.
    response = replace(client, created, schema=SCHEMA, revision=9)
    assert response.status_code == 200, response.content
    assert response.json()["revision"] == 3
    assert get_resource_type_for(SLUG, using=type_db()).revision == "3"


@pytest.mark.django_db
def test_a_type_uri_over_200_characters_is_refused(front_end):
    client = logged_in()
    longest = PREFIX + "x" * (200 - len(PREFIX))
    refused(define(front_end, client, type_uri=longest + "x"), "invalid", "type_uri")
    assert not ResourceType.objects.filter(slug=SLUG).exists()
    assert define(front_end, client, type_uri=longest).status_code == 201


@pytest.mark.django_db
def test_a_slug_over_the_columns_length_is_refused(front_end):
    client = logged_in()
    length = ResourceType._meta.get_field("slug").max_length
    longest = "s" * length
    refused(define(front_end, client, slug=longest + "s"), "invalid", "slug")
    assert not ResourceType.objects.filter(type_uri=THING).exists()
    assert define(front_end, client, slug=longest).status_code == 201
    assert get_resource_type_for(longest, using=type_db()).type_uri == THING


@pytest.mark.django_db
def test_the_schema_limits_type_uri_and_slug_to_their_columns():
    schema = json.loads(registration._static_document("TypeDefinition-schema.json"))
    properties = schema["properties"]
    for name in ("type_uri", "slug"):
        column = ResourceType._meta.get_field(name).max_length
        assert properties[name]["maxLength"] == column, name


@pytest.mark.django_db
def test_slug_refusals(front_end):
    client = logged_in()
    store_type(
        PREFIX + "Other",
        "def-t5-other",
        1,
        {"type": "object"},
        {"@context": {}},
        using=type_db(),
    )
    assert ui.reserved_slugs()
    for slug in (
        "not/one-segment",
        "with space",
        "",
        "services",
        sorted(RESERVED_SLUGS)[0],
        sorted(ui.reserved_slugs())[0],
        "def-t5-other",
        "todos",
        public.TYPE_DEFINITION_SLUG,
    ):
        refused(define(front_end, client, slug=slug), "invalid", "slug")
    assert not Resource.objects.filter(
        resource_type__type_uri=public.TYPE_DEFINITION_TYPE_URI
    ).exists()


@pytest.mark.urls("tests.type_definition_urls")
@pytest.mark.django_db
def test_slug_refusals_of_routes_some_api_alone_serves():
    """A slug a fixed route serves in one API alone (an own-model router's
    prefix, a type's slug in a version only) is refused whichever API the
    definition is written through."""
    from django.urls import get_resolver

    get_resolver().url_patterns  # noqa: B018
    client = logged_in()
    url = reverse(f"scrud-ninja:{LIST}")
    for slug in ("def-t5-versioned", "def-t5-own", "articles"):
        assert slug in core_urls.fixed_slugs()
        response = client.post(
            url,
            dict(type_uri=THING, slug=slug, schema=SCHEMA, context=CONTEXT),
            format="json",
        )
        refused(response, "invalid", "slug")


@pytest.mark.django_db
def test_type_uri_refusals(front_end):
    client = logged_in()
    # Code claimed (under a family code declared, which nothing refuses).
    public.type_family("tests://")
    refused(define(front_end, client, type_uri="tests://ToDo"), "invalid", "type_uri")
    refused(
        define(front_end, client, type_uri=public.TYPE_DEFINITION_TYPE_URI),
        "invalid",
        "type_uri",
    )
    # Under no family.
    refused(
        define(front_end, client, type_uri="https://nowhere-t5.test/types/Thing"),
        "invalid",
        "type_uri",
        "family",
    )
    # Another definition's.
    assert define(front_end, client).status_code == 201
    refused(define(front_end, client, slug="def-t5-again"), "invalid", "type_uri")
    # A type stored with no definition.
    store_type(
        PREFIX + "Stored",
        "def-t5-stored",
        1,
        {"type": "object"},
        {"@context": {}},
        using=type_db(),
    )
    refused(
        define(front_end, client, type_uri=PREFIX + "Stored", slug="def-t5-new"),
        "invalid",
        "type_uri",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "type_uri",
    [PREFIX + "A Thing", PREFIX + "Thing\n", PREFIX + "\tThing", PREFIX + "Thing "],
)
def test_a_type_uri_with_whitespace_is_refused(front_end, type_uri):
    """A type's IRI is fixed once stored: one with whitespace in it is
    refused."""
    client = logged_in()
    response = define(front_end, client, type_uri=type_uri)
    refused(response, "invalid", "type_uri", "whitespace")
    assert not ResourceType.objects.filter(slug=SLUG).exists()


@pytest.mark.django_db
def test_a_type_uri_equal_to_its_familys_prefix_is_refused(front_end):
    client = logged_in()
    response = define(front_end, client, type_uri=PREFIX)
    refused(response, "invalid", "type_uri", "prefix")
    assert not ResourceType.objects.filter(slug=SLUG).exists()


@pytest.mark.django_db
def test_type_uri_and_slug_are_fixed(front_end):
    client = logged_in()
    created = define(front_end, client)
    refused(replace(client, created, type_uri=PREFIX + "Moved"), "invalid", "type_uri")
    refused(replace(client, created, slug="def-t5-moved"), "invalid", "slug")
    row = get_resource_type_for(SLUG, using=type_db())
    assert row.type_uri == THING
    assert not ResourceType.objects.filter(type_uri=PREFIX + "Moved").exists()


@pytest.mark.django_db
def test_served_other_than_latest_is_refused_until_s9(front_end):
    client = logged_in()
    refused(
        define(front_end, client, served={"*": "latest", "v1": "1"}),
        "invalid",
        "served",
        "#65",
    )
    created = define(front_end, client)
    refused(replace(client, created, served={"*": 1}), "invalid", "served", "#65")
    assert client.get(created["Location"]).json()["served"] == {"*": "latest"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"$ref": "https://ex.test/s"}}},
        {"type": "object", "properties": {"a": {"$ref": "#/definitions/none"}}},
        {"type": 5},
        {
            "type": "object",
            "properties": {
                "inner": {
                    "type": "object",
                    "properties": {"rbac_context": {"type": "string"}},
                }
            },
        },
        {"type": "object", "properties": {"rbac_context": {"type": "integer"}}},
    ],
    ids=["remote-ref", "dangling-ref", "not-compiling", "nested-rbac", "rbac-type"],
)
def test_a_schema_must_compile_with_refs_inside_and_rbac_context_on_top(
    front_end, schema
):
    refused(define(front_end, logged_in(), schema=schema), "invalid", "schema")
    assert not ResourceType.objects.filter(slug=SLUG).exists()


@pytest.mark.django_db
def test_a_schema_with_internal_refs_is_accepted(front_end):
    schema = {
        "type": "object",
        "definitions": {"name": {"type": "string"}},
        "properties": {
            "rbac_context": {"type": "string"},
            "name": {"$ref": "#/definitions/name"},
        },
    }
    created = define(front_end, logged_in(), schema=schema)
    assert created.status_code == 201, created.content


@pytest.mark.django_db
def test_a_schema_that_rejects_a_stored_resource_is_refused(front_end):
    client = logged_in()
    created = define(front_end, client)
    row = get_resource_type_for(SLUG, using=type_db())
    kept = store_thing(row, {"name": "kept", "size": 1})
    bad = sorted(store_thing(row, {"name": f"bad-{n}"}).pk for n in range(6))
    strict = {**SCHEMA_2, "required": ["size"]}
    response = replace(client, created, schema=strict)
    # The five lowest keys are named, and how many more there are.
    named = ", ".join(str(pk) for pk in bad[:5])
    refused(response, "invalid", "schema", f"{named} and 1 more")
    assert kept.pk not in bad
    row = get_resource_type_for(SLUG, using=type_db())
    assert row.revision == "1"
    assert row.schema.content == SCHEMA
    # A schema every stored resource meets is a new revision.
    response = replace(client, created, schema=SCHEMA_2)
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_without_grants_a_definition_cannot_be_written(front_end):
    client = PlainClient()
    client.force_login(user_with())
    assert define(front_end, client).status_code == 403
    assert not ResourceType.objects.filter(slug=SLUG).exists()


@pytest.mark.django_db
def test_a_definition_with_resources_cannot_be_deleted(front_end):
    client = logged_in()
    created = define(front_end, client)
    store_thing(get_resource_type_for(SLUG, using=type_db()), {"name": "one"})
    read = client.get(created["Location"])
    refused(client.delete(created["Location"], HTTP_IF_MATCH=read["ETag"]), "in-use")
    assert client.get(created["Location"]).status_code == 200
    assert ResourceType.objects.filter(type_uri=THING).exists()


@pytest.mark.django_db
def test_deleting_an_unused_definition_removes_the_type(front_end):
    client = logged_in()
    created = define(front_end, client)
    row = get_resource_type_for(SLUG, using=type_db())
    documents = [row.schema.pk, row.context.pk]
    read = client.get(created["Location"])
    response = client.delete(created["Location"], HTTP_IF_MATCH=read["ETag"])
    assert response.status_code == 204, response.content
    assert not ResourceType.objects.filter(type_uri=THING).exists()
    assert not Resource.objects.filter(pk__in=documents).exists()
    # The type IRI and slug are free again.
    assert define(front_end, client).status_code == 201


@pytest.mark.django_db
def test_a_stored_family_with_a_definition_under_it_cannot_be_deleted(front_end):
    client = logged_in()
    prefix = "https://def-t5-stored.test/types/"
    family = client.post(
        api_url(front_end, FAMILIES), {"prefix": prefix}, format="json"
    )
    assert family.status_code == 201, family.content
    created = define(front_end, client, type_uri=prefix + "Thing")
    assert created.status_code == 201, created.content
    read = client.get(family["Location"])
    response = client.delete(family["Location"], HTTP_IF_MATCH=read["ETag"])
    assert response.status_code == 409, response.content
    assert "type-family-in-use" in response.content.decode()


@pytest.mark.django_db
def test_a_definitions_served_map_decides_where_its_type_is_served(front_end):
    client = logged_in()
    assert define(front_end, client, served={"v1": "latest"}).status_code == 201
    assert families.served_family_type(SLUG, label=None) is None
    assert families.served_family_type(SLUG, label="v1").type_uri == THING


@pytest.mark.django_db
def test_the_type_definition_type_is_code_claimed():
    assert registration.code_claimed(public.TYPE_DEFINITION_TYPE_URI)
    assert public.TYPE_DEFINITION_SLUG == "type-definitions"


def test_the_reserved_slugs_are_the_cores():
    """The core refuses a definition the slugs ninja reserves: one
    constant, covering the collection and type documents' routes."""
    assert RESERVED_SLUGS is core_urls.RESERVED_SLUGS
    assert set(routers.COLLECTION_ROUTES) | {routers.TYPE_DOCUMENTS} <= RESERVED_SLUGS


@pytest.mark.urls("tests.family_bare_urls")
@pytest.mark.django_db
def test_shadowed_route_checks_an_un_namespaced_family_api(monkeypatch):
    monkeypatch.setattr(core_urls, "_family_apis", dict(core_urls._family_apis))
    core_urls.note_family_api(None, None)
    family = families.Family("https://bare.test/types/")
    served = {"*": "latest"}
    shadowed = type_definitions.shadowed_route("x", family, served)
    assert shadowed is not None
    assert "bare-plain" in shadowed
    assert type_definitions.shadowed_route("y", family, served) is None


@pytest.mark.drf
def test_drf_registration_notes_its_slug_as_fixed(monkeypatch):
    from scrud_django.drf.views import ResourceViewSet

    monkeypatch.setattr(
        core_urls,
        "_fixed_slugs",
        {key: set(slugs) for key, slugs in core_urls._fixed_slugs.items()},
    )
    assert "some-slug" not in core_urls.fixed_slugs()
    registration.resource_type_urls("some-slug", viewset_class=ResourceViewSet)
    assert "some-slug" in core_urls.fixed_slugs()
