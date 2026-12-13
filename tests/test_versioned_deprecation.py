"""A deprecated version answers every response with RFC 9745 ``Deprecation``
and RFC 8594 ``Sunset`` (and the links' relations, appended to any ``Link``
it already carries) and marks its OpenAPI operations ``deprecated``; a
version that is not deprecated does neither (`tests.deprecated_urls`:
"old" deprecated, "new" not; labels of their own, as a version label is
registered process-wide and importing the URLconf registers its types and
documents under them)."""

import re
from urllib.parse import urlsplit

import pytest
from django.contrib.auth.models import User
from django.http import Http404
from django.test import RequestFactory
from django.urls import resolve
from django.utils.http import http_date
from ninja.errors import ConfigError

from scrud_django.core.versions import versions
from scrud_django.outbox.policies import outbox_type_specs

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
            spec.register(label=api.scrud_version.label)
        # The types every api() serves (the outbox's ActionPolicy).
        for spec in outbox_type_specs():
            spec.register(label=api.scrud_version.label)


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


@pytest.mark.django_db
@DEPRECATED
def test_a_head_of_a_deprecated_versions_routes_carries_the_headers(admin, served):
    item_path = urlsplit(_created(admin, "/old/")["Location"]).path
    for path in (item_path, "/old/todo-lists/", "/old/posts/"):
        response = admin.head(path)
        assert response.status_code == 200, (path, response.content)
        _assert_deprecated(response)
    assert "Deprecation" not in admin.head("/new/todo-lists/")


@pytest.mark.django_db
@DEPRECATED
def test_a_deprecated_versions_docs_page_carries_the_headers(admin, served):
    docs = admin.get("/old/docs")
    assert docs.status_code == 200, docs.content
    _assert_deprecated(docs)
    plain = admin.get("/new/docs")
    assert plain.status_code == 200, plain.content
    assert "Deprecation" not in plain


@pytest.mark.django_db
@DEPRECATED
def test_a_server_error_a_route_answers_itself_carries_the_headers(admin, served):
    # A 5xx the view answers (not an exception escaping it) is the
    # version's answer too.
    response = admin.get("/old/unavailable/")
    assert response.status_code == 503, response.content
    _assert_deprecated(response)


@pytest.mark.django_db
@DEPRECATED
def test_a_404_for_a_path_matching_no_route_carries_no_headers(admin, served):
    # Documented as not covered (`serve_version`): Django's 404 for a path
    # no route of the version matches never reaches one of its views.
    for path in ("/old/nope/xyz/", "/old/unknown-slug/"):
        response = admin.get(path)
        assert response.status_code == 404, (path, response.content)
        assert "Deprecation" not in response, path


def _patterns(patterns):
    """Every URL pattern of `patterns`, included ones too, with its route."""
    for pattern in patterns:
        if hasattr(pattern, "url_patterns"):
            for route, inner in _patterns(pattern.url_patterns):
                yield str(pattern.pattern) + route, inner
        else:
            yield str(pattern.pattern), pattern


@pytest.mark.django_db
@DEPRECATED
def test_every_url_pattern_of_a_deprecated_version_carries_the_headers(
    admin, served, monkeypatch
):
    """Each pattern's view, called as Django calls it (a GET, each path
    parameter ``x``; whatever it answers, a 405 or a 404 included), even
    one another pattern of the same route shadows (reached by no URL). The
    family routes' ``type_slug`` matches only a type a family serves: a
    type ``x`` is defined under a family, so that ``x`` resolves there."""
    from scrud_django.families import type_family
    from tests.deprecated_urls import V1

    from .fixtures import isolate_code_families, store_defined_type

    isolate_code_families(monkeypatch)
    type_family("https://deprecated-family.test/types/")
    store_defined_type(
        "https://deprecated-family.test/types/X",
        "x",
        {"type": "object"},
        {"@context": {}},
    )
    user = User.objects.get(username="admin")
    patterns = list(_patterns(V1.urls[0]))
    assert len(patterns) > 100
    routes, unbuilt = set(), set()
    for route, pattern in patterns:
        path = "/old/" + re.sub(r"<(?:\w+:)?\w+>", "x", route)
        request = RequestFactory().get(path)
        request.user = user
        request.session = admin.session
        request.resolver_match = resolve(path)
        kwargs = dict.fromkeys(pattern.pattern.converters, "x")
        try:
            response = pattern.callback(request, **kwargs)
        except ConfigError as error:
            # Follow-up hsr-context-less-types: the JSON Schema type's
            # HTTP Schema Resources are a 500 (an escaping exception).
            assert "no RDF context link" in str(error), (route, error)
            unbuilt.add(route)
            continue
        except Http404:
            # ninja's home view at the version's root raises Django's 404
            # (an escaping exception, as a path matching no route is).
            assert route == "", route
            unbuilt.add(route)
            continue
        _assert_deprecated(response)
        routes.add(route)
    assert unbuilt == {"json-schema/_hsr/_root", "json-schema/_hsr/slug", ""}
    # The docs, the OpenAPI document, the types', the roles' and the
    # own-model routers' routes.
    for route in ("docs", "openapi.json", "todo-lists/<slug>/", "roles/", "posts/"):
        assert route in routes, sorted(routes)
    # The family router's routes too.
    family_routes = {
        re.sub(r"^<scrud_family_type_\d+:", "<family:", route)
        for route in routes
        if route.startswith("<scrud_family_type_")
    }
    assert family_routes == {
        "<family:type_slug>/",
        "<family:type_slug>/<slug>/",
    }, sorted(routes)
