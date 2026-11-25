"""A deprecated version answers every response with RFC 9745 ``Deprecation``
and RFC 8594 ``Sunset`` (and the links' relations, appended to any ``Link``
it already carries) and marks its OpenAPI operations ``deprecated``; a
version that is not deprecated does neither (`tests.deprecated_urls`:
"old" deprecated, "new" not; labels of their own, as a version label is
registered process-wide and importing the URLconf registers its types and
documents under them)."""

from urllib.parse import urlsplit

import pytest
from django.contrib.auth.models import User
from django.utils.http import http_date

from scrud_django.core.versions import versions

from .front_ends import HSR_REL, split_links
from .versioned import (
    DEPRECATED_AT,
    DEPRECATION_LINK,
    SUNSET_AT,
    SUNSET_LINK,
)

DEPRECATED = pytest.mark.urls("tests.deprecated_urls")

#: Each version's base path, and the slug of its to-do lists.
BASES = {"old": "/old/", "new": "/new/"}


@pytest.fixture
def admin(client):
    client.force_login(
        User.objects.create(username="admin", is_staff=True, is_superuser=True)
    )
    return client


@pytest.fixture
def served(db):
    """`tests.deprecated_urls` loaded, and the types its versions serve
    registered in the test's transaction, each for its version."""
    from tests.deprecated_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


def _rels(response):
    """The relations of `response`'s ``Link``, by relation, in order."""
    if "Link" not in response:
        return []
    return [
        link.split('rel="', 1)[1].split('"', 1)[0]
        for link in split_links(response["Link"])
    ]


def _assert_deprecated(response):
    assert response["Deprecation"] == f"@{int(DEPRECATED_AT.timestamp())}"
    assert response["Sunset"] == http_date(SUNSET_AT.timestamp())
    links = split_links(response["Link"])
    assert f'<{DEPRECATION_LINK}>; rel="deprecation"; type="text/html"' in links
    assert f'<{SUNSET_LINK}>; rel="sunset"; type="text/html"' in links


def _created(client, base):
    response = client.post(
        f"{base}todo-lists/",
        {"title": "Chores", "items": []},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    return response


def test_the_version_carries_its_headers(served):
    headers = versions()["old"].headers()
    assert [name for name, _ in headers] == [
        "Deprecation",
        "Sunset",
        "Link",
        "Link",
    ]
    assert versions()["new"].headers() == []


@pytest.mark.django_db
@DEPRECATED
def test_every_response_class_of_a_deprecated_version_carries_the_headers(
    admin, served
):
    base = BASES["old"]
    created = _created(admin, base)
    _assert_deprecated(created)
    item_url = created["Location"]
    item_path = urlsplit(item_url).path

    listed = admin.get(f"{base}todo-lists/")
    item = admin.get(item_path)
    not_modified = admin.get(item_path, HTTP_IF_NONE_MATCH=item["ETag"])
    refused = admin.put(
        item_path,
        {"title": "Chores", "items": []},
        content_type="application/json",
        HTTP_IF_MATCH='"stale"',
    )
    missing = admin.get(f"{base}todo-lists/{'0' * 8}-0000-0000-0000-{'0' * 12}/")
    not_allowed = admin.patch(f"{base}todo-lists/", {}, content_type="application/json")
    options = admin.options(item_path)
    services = admin.get(f"{base}services/")
    openapi = admin.get(f"{base}openapi.json")
    schema = admin.get(f"{base}type-documents/posts/json-schema/")
    hsr = admin.get(_link_target(listed, HSR_REL))
    own_model = admin.get(f"{base}posts/")

    expected = {
        listed: 200,
        item: 200,
        not_modified: 304,
        refused: 412,
        missing: 404,
        not_allowed: 405,
        options: 204,
        services: 200,
        openapi: 200,
        schema: 200,
        hsr: 200,
        own_model: 200,
    }
    for response, status in expected.items():
        assert response.status_code == status, (status, response.content)
        _assert_deprecated(response)


def _link_target(response, rel):
    for link in split_links(response["Link"]):
        if f'rel="{rel}"' in link:
            return urlsplit(link[1 : link.index(">")]).path
    raise AssertionError((rel, response["Link"]))


@pytest.mark.django_db
@DEPRECATED
def test_the_relations_a_response_already_had_survive(admin, served):
    created = _created(admin, "/old/")
    created_v2 = _created(admin, "/new/")
    item_path = urlsplit(created["Location"]).path
    item_v2 = urlsplit(created_v2["Location"]).path

    def not_modified(path):
        etag = admin.get(path)["ETag"]
        return admin.get(path, HTTP_IF_NONE_MATCH=etag)

    cases = [
        (admin.get("/old/todo-lists/"), admin.get("/new/todo-lists/")),
        (admin.get(item_path), admin.get(item_v2)),
        (admin.get("/old/posts/"), admin.get("/new/posts/")),
        (not_modified(item_path), not_modified(item_v2)),
    ]
    for deprecated, plain in cases:
        earlier = _rels(plain)
        assert earlier
        rels = _rels(deprecated)
        for rel in earlier:
            assert rel in rels, (earlier, rels)
        assert rels[-2:] == ["deprecation", "sunset"], rels
        assert "Deprecation" not in plain
    # The earlier relations are real ones: the HSR relation on a list, an
    # item and a 304, and more on a 200.
    assert cases[3][0].status_code == 304
    for deprecated, _ in cases:
        assert HSR_REL in _rels(deprecated)
    assert len(_rels(cases[1][0])) > 3


@pytest.mark.django_db
@DEPRECATED
def test_a_version_not_deprecated_carries_no_headers(admin, served):
    created = _created(admin, "/new/")
    item_path = urlsplit(created["Location"]).path
    for response in (
        created,
        admin.get("/new/todo-lists/"),
        admin.get(item_path),
        admin.options(item_path),
        admin.get("/new/services/"),
        admin.get("/new/openapi.json"),
    ):
        assert "Deprecation" not in response
        assert "Sunset" not in response
        assert "deprecation" not in _rels(response)
        assert "sunset" not in _rels(response)


def _operations(document):
    return [
        operation
        for item in document["paths"].values()
        for operation in item.values()
        if isinstance(operation, dict) and "responses" in operation
    ]


@pytest.mark.django_db
@DEPRECATED
def test_openapi_marks_a_deprecated_versions_operations(admin, served):
    old = _operations(admin.get("/old/openapi.json").json())
    assert old
    assert all(operation.get("deprecated") is True for operation in old)
    new = _operations(admin.get("/new/openapi.json").json())
    assert new
    assert not any(operation.get("deprecated") for operation in new)


@pytest.mark.django_db
@DEPRECATED
def test_every_refusal_of_a_deprecated_version_carries_the_headers(
    admin, served, client
):
    # The refusals a client meets first (unauthenticated, forbidden, a
    # malformed body, a body that is not JSON) are the version's answers
    # too, and say so.
    base = BASES["old"]
    item_path = urlsplit(_created(admin, base)["Location"]).path
    malformed = admin.post(
        f"{base}todo-lists/", "{not json", content_type="application/json"
    )
    not_json = admin.post(f"{base}todo-lists/", {"title": "Chores"})
    admin.logout()
    unauthenticated = client.get(f"{base}todo-lists/")
    client.force_login(User.objects.create(username="nobody"))
    forbidden = client.get(item_path)
    forbidden_post = client.post(f"{base}posts/", {}, content_type="application/json")

    expected = {
        malformed: 400,
        not_json: 415,
        unauthenticated: 401,
        forbidden: 403,
        forbidden_post: 403,
    }
    for response, status in expected.items():
        assert response.status_code == status, (status, response.content)
        _assert_deprecated(response)
