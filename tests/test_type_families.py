"""The built-in ``TypeFamily`` type: families made, changed and removed
through the API, on both front ends."""

import pytest
from rest_framework.test import APIClient

from scrud_django import families as public
from scrud_django import registration
from scrud_django.core import families
from scrud_django.core.types import TypeOptions

from .factories import user_with
from .fixtures import isolate_code_families  # noqa: F401
from .front_ends import api_url

PREFIX = "https://fam-t4.test/types/"
CODE_PREFIX = "https://fam-t4-code.test/ns#"
LIST = "type-families-list"
DETAIL = "type-families-detail"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)


def family_user():
    grants = {
        method: [public.TYPE_FAMILY_TYPE_URI]
        for method in ("http.GET", "http.POST", "http.PUT", "http.DELETE")
    }
    return user_with((grants, ""))


def logged_in():
    client = APIClient()
    client.force_login(family_user())
    return client


def make(front_end, client, prefix, **extra):
    return client.post(
        api_url(front_end, LIST), dict(prefix=prefix, **extra), format="json"
    )


def refused(response, problem):
    assert response.status_code == (409 if problem == "in-use" else 400), (
        response.content
    )
    assert f"type-family-{problem}" in response.content.decode()


@pytest.mark.django_db
def test_a_family_is_created_and_read(front_end):
    client = logged_in()
    created = make(front_end, client, PREFIX, versions=["v1"])
    assert created.status_code == 201, created.content
    read = client.get(created["Location"])
    assert read.status_code == 200
    assert read.json() == {"prefix": PREFIX, "versions": ["v1"]}


@pytest.mark.django_db
def test_the_type_family_type_is_a_built_in_served_under_its_slug():
    assert registration.built_in_slug(public.TYPE_FAMILY_TYPE_URI) is None
    assert registration.code_claimed(public.TYPE_FAMILY_TYPE_URI)
    assert public.TYPE_FAMILY_SLUG == "type-families"


@pytest.mark.django_db
def test_a_stored_and_a_code_family_with_one_prefix_are_one(front_end):
    options = TypeOptions(content_filter=True)
    public.type_family(CODE_PREFIX, options=options)
    created = make(front_end, logged_in(), CODE_PREFIX, versions=["v1", "v2"])
    assert created.status_code == 201, created.content
    found = [f for f in families.all_families() if f.prefix == CODE_PREFIX]
    assert found == [families.Family(CODE_PREFIX, ("v1", "v2"), options)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "prefix",
    ["relative/", "/types/", "https://fam-t4.test/types", "", "no-scheme/x/"],
)
def test_a_family_prefix_must_be_an_absolute_iri_ending_in_slash_or_hash(
    front_end, prefix
):
    refused(make(front_end, logged_in(), prefix), "invalid")


@pytest.mark.django_db
def test_a_family_may_not_nest_or_overlap_another(front_end):
    client = logged_in()
    created = make(front_end, client, PREFIX)
    assert created.status_code == 201
    refused(make(front_end, client, PREFIX + "sub/"), "invalid")
    refused(make(front_end, client, "https://fam-t4.test/"), "invalid")
    refused(make(front_end, client, PREFIX), "invalid")
    assert make(front_end, client, "https://fam-t4.test/other/").status_code == 201
    # A family's own prefix is no overlap with itself.
    read = client.get(created["Location"])
    updated = client.put(
        created["Location"],
        {"prefix": PREFIX, "versions": ["v1"]},
        format="json",
        HTTP_IF_MATCH=read["ETag"],
    )
    assert updated.status_code == 200, updated.content
    # Nor may a code family be nested in or contain one.
    public.type_family(CODE_PREFIX)
    refused(make(front_end, client, CODE_PREFIX + "sub#"), "invalid")
    refused(make(front_end, client, "https://fam-t4-code.test/"), "invalid")


@pytest.mark.django_db
def test_a_family_may_not_cover_an_iri_code_claimed(front_end):
    claimed = "tests://ToDo"
    assert registration.code_claimed(claimed)
    refused(make(front_end, logged_in(), "tests://"), "invalid")
    refused(
        make(front_end, logged_in(), "http://api.openteams.com/json-ld/"), "invalid"
    )


@pytest.mark.django_db
def test_a_family_with_a_definition_under_it_cannot_be_deleted(front_end):
    client = logged_in()
    created = make(front_end, client, PREFIX)
    registration.store_type(
        PREFIX + "Thing",
        "fam-t4-thing",
        1,
        {"type": "object"},
        {"@context": {}},
        using=registration.type_db(),
    )
    read = client.get(created["Location"])
    response = client.delete(created["Location"], HTTP_IF_MATCH=read["ETag"])
    refused(response, "in-use")
    assert client.get(created["Location"]).status_code == 200


@pytest.mark.django_db
def test_a_family_with_no_definition_under_it_can_be_deleted(front_end):
    client = logged_in()
    created = make(front_end, client, PREFIX)
    read = client.get(created["Location"])
    response = client.delete(created["Location"], HTTP_IF_MATCH=read["ETag"])
    assert response.status_code == 204, response.content
    assert not [f for f in families.all_families() if f.prefix == PREFIX]


@pytest.mark.django_db
def test_without_grants_a_family_cannot_be_written(front_end):
    client = APIClient()
    client.force_login(user_with())
    assert make(front_end, client, PREFIX).status_code == 403


def change_prefix(client, created, prefix):
    read = client.get(created["Location"])
    return client.put(
        created["Location"],
        {"prefix": prefix},
        format="json",
        HTTP_IF_MATCH=read["ETag"],
    )


@pytest.mark.django_db
def test_a_family_prefix_cannot_change_while_a_type_is_under_the_old_one(front_end):
    client = logged_in()
    created = make(front_end, client, PREFIX)
    registration.store_type(
        PREFIX + "Moved",
        "fam-t4-moved",
        1,
        {"type": "object"},
        {"@context": {}},
        using=registration.type_db(),
    )
    refused(change_prefix(client, created, "https://fam-t4.test/new/"), "in-use")
    assert client.get(created["Location"]).json()["prefix"] == PREFIX


@pytest.mark.django_db
def test_a_family_prefix_can_change_when_nothing_is_under_the_old_one(front_end):
    client = logged_in()
    created = make(front_end, client, PREFIX)
    response = change_prefix(client, created, "https://fam-t4.test/new/")
    assert response.status_code == 200, response.content
    assert (
        client.get(created["Location"]).json()["prefix"] == "https://fam-t4.test/new/"
    )
