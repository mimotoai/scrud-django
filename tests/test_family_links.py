"""Every link a family type emits points into the API serving it, as a
code-declared type's do (`tests.test_versioned_links`): item ``href``s,
``Location``, the schema and context ``Link`` headers, a workflow policy's
URL in an error and the service catalog, unversioned (`tests.family_urls`,
at ``/api/``) and under the versions of `tests.family_versioned_urls`
(``fa1`` at ``/fa1/``, ``fa2`` at ``/fx/fa2/``, under the outer namespace
``fx``)."""

from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.utils.timezone import now
from scoped_rbac.models import Role, RoleAssignment

from scrud_django import families as public
from scrud_django import services
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .fixtures import isolate_code_families, store_defined_type  # noqa: F401
from .front_ends import split_links

PREFIX = "https://family-t7.test/types/"
THING = PREFIX + "Thing"
SLUG = "family-t7-thing"
SCHEMA = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
    },
}
CONTEXT = {"@context": {"name": "https://family-t7.test/terms/name"}}

UNVERSIONED = pytest.mark.urls("tests.family_urls")
VERSIONED = pytest.mark.urls("tests.family_versioned_urls")

#: Every mount of the two URLconfs a link could point into.
MOUNTS = ("/api/", "/fa1/", "/fx/fa2/")
#: Each serving API's base URL.
BASES = {
    "unversioned": "http://testserver/api/",
    "fa1": "http://testserver/fa1/",
    "fa2": "http://testserver/fx/fa2/",
}
VERSION_BASES = {label: BASES[label] for label in ("fa1", "fa2")}


def _assert_in(base, urls):
    """Every one of `urls` starts with `base` and names no other mount."""
    urls = list(urls)
    assert urls, base
    own = base.removeprefix("http://testserver")
    for url in urls:
        assert url.startswith(base), (base, url)
        rest = url.removeprefix(base)
        for mount in MOUNTS:
            if mount != own:
                assert mount not in rest, (base, url)


def _link_targets(response):
    """The targets of `response`'s ``Link``, by relation."""
    links = {}
    for link in split_links(response["Link"]):
        rel = link.split('rel="', 1)[1].split('"', 1)[0]
        links[rel] = link[1 : link.index(">")]
    return links


@pytest.fixture(autouse=True)
def isolated(monkeypatch, db):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    store_defined_type(THING, SLUG, SCHEMA, CONTEXT)


def _writer():
    """A user granted everything in "" who is no superuser (a superuser's
    write overrides a workflow refusal)."""
    role = Role(definition=True, etag=uuid4().hex, modified_at=now())
    role.save()
    user = User.objects.create(username="writer")
    RoleAssignment(
        user=user, role=role, rbac_context="", etag=uuid4().hex, modified_at=now()
    ).save()
    return user


@pytest.fixture
def writer(client):
    client.force_login(_writer())
    return client


def _path(base):
    return base.removeprefix("http://testserver")


def _create(client, base, body):
    response = client.post(
        f"{_path(base)}{SLUG}/", body, content_type="application/json"
    )
    assert response.status_code == 201, response.content
    return response


def _check_item_links(client, base):
    collection = f"{base}{SLUG}/"
    created = _create(client, base, {"name": "Chores"})
    _assert_in(collection, [created["Location"]])
    _assert_in(base, _link_targets(created).values())
    listed = client.get(_path(collection))
    assert listed.status_code == 200, listed.content
    _assert_in(base, _link_targets(listed).values())
    content = listed.json()["content"]
    _assert_in(collection, [entry["href"] for entry in content])
    for entry in content:
        _assert_in(
            base, [link[1 : link.index(">")] for link in split_links(entry["link"])]
        )
    item = client.get(created["Location"])
    assert item.status_code == 200, item.content
    links = _link_targets(item)
    _assert_in(base, links.values())
    for rel in ("describedby", "http://www.w3.org/ns/json-ld#context"):
        assert client.get(links[rel]).status_code == 200, links[rel]


def _check_policy_link(client, base):
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {
            "resource_type": THING,
            "initial_states": {"open": 'name == "open"'},
            "states": {"closed": 'name == "closed"'},
            "transitions": {},
        },
        "workflow-policies",
    )
    created = _create(client, base, {"name": "open"})
    refused = client.put(
        created["Location"],
        {"name": "closed"},
        content_type="application/json",
        HTTP_IF_MATCH=created["ETag"],
    )
    assert refused.status_code == 400, refused.content
    problem = refused.json()
    assert problem["type"].endswith("/workflow-transition-invalid"), problem
    assert problem["policy"] == f"{base}workflow-policies/{policy.pk}/", problem
    assert client.get(problem["policy"]).status_code == 200


def _check_catalog(client, base):
    response = client.get(f"{_path(base)}services/")
    assert response.status_code == 200, response.content
    catalog = response.json()
    assert catalog[THING] == f"{base}{SLUG}/", catalog
    _assert_in(base, catalog.values())
    assert client.get(_path(catalog[THING])).status_code == 200


@pytest.mark.django_db
@UNVERSIONED
def test_a_family_types_item_links_stay_in_the_api(writer):
    _check_item_links(writer, BASES["unversioned"])


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(VERSION_BASES))
def test_a_family_types_item_links_stay_in_the_version(writer, version):
    _check_item_links(writer, VERSION_BASES[version])


@pytest.mark.django_db
@UNVERSIONED
def test_a_family_types_policy_url_stays_in_the_api(writer):
    _check_policy_link(writer, BASES["unversioned"])


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(VERSION_BASES))
def test_a_family_types_policy_url_stays_in_the_version(writer, version):
    _check_policy_link(writer, VERSION_BASES[version])


@pytest.mark.django_db
@UNVERSIONED
def test_the_catalog_lists_a_family_type_in_the_api(writer):
    _check_catalog(writer, BASES["unversioned"])


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(VERSION_BASES))
def test_the_catalog_lists_a_family_type_in_the_version(writer, version):
    _check_catalog(writer, VERSION_BASES[version])


@pytest.mark.django_db
@VERSIONED
def test_the_catalog_lists_only_the_family_types_a_version_serves(writer):
    only_fa1 = "https://family-t7-fa1.test/types/"
    created = writer.post(
        "/fa1/type-families/",
        {"prefix": only_fa1, "versions": ["fa1"]},
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    store_defined_type(only_fa1 + "A", "family-t7-fa1-a", SCHEMA, CONTEXT)
    fa1 = writer.get("/fa1/services/").json()
    fa2 = writer.get("/fx/fa2/services/").json()
    assert fa1[only_fa1 + "A"] == "http://testserver/fa1/family-t7-fa1-a/"
    assert only_fa1 + "A" not in fa2
    assert THING in fa1 and THING in fa2


@pytest.mark.django_db
@UNVERSIONED
def test_the_catalog_keeps_its_registered_entries_and_its_etag_follows_the_family_types(
    writer,
):
    before = writer.get("/api/services/")
    assert before.status_code == 200
    assert "tests://FamilyT6Parity" in before.json()
    again = writer.get("/api/services/")
    assert again["ETag"] == before["ETag"]
    assert THING in before.json()
    assert before["ETag"].strip('"') == services.etag_of(before.json())


def _check_every_link_answers(client, base):
    """Every ``Link`` target of a family type's list and item answers (and
    of its created answer) answers 200 to a GET."""
    collection = f"{base}{SLUG}/"
    created = _create(client, base, {"name": "Chores"})
    answers = {
        "created": created,
        "list": client.get(_path(collection)),
        "item": client.get(created["Location"]),
    }
    followed = set()
    for name, response in answers.items():
        assert response.status_code in (200, 201), (name, response.content)
        targets = _link_targets(response)
        assert targets, name
        for rel, target in targets.items():
            followed.add(rel)
            got = client.get(target)
            assert got.status_code == 200, (name, rel, target, got.content)
    # The collection documents and the item documents were among them.
    assert {"describedby", "http://www.w3.org/ns/json-ld#context"} <= followed


@pytest.mark.django_db
@UNVERSIONED
def test_every_link_of_a_family_types_answers_answers_in_the_api(writer):
    _check_every_link_answers(writer, BASES["unversioned"])


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(VERSION_BASES))
def test_every_link_of_a_family_types_answers_answers_in_the_version(writer, version):
    _check_every_link_answers(writer, VERSION_BASES[version])
