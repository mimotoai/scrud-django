"""Every link a version emits points into that version
(`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/`` under the outer
namespace ``x``): item ``href``s, ``Location``, ``Link`` headers (schema,
context, the HTTP Schema Resource), pagination, the service catalog, the
HTTP Schema Resource documents (built without a request), workflow-policy
URLs in errors and scoped-rbac's role hrefs. A name a version does not
route is an error (logged on ``scrud_django.urls``), never a link into a
neighbour; an unversioned API keeps its fallbacks, the bare-name one now
logged at DEBUG. A versioned namespace routed twice is
``scrud_django.E010``."""

import json
import logging
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.test import RequestFactory, override_settings
from django.urls import NoReverseMatch, resolve, set_urlconf
from django.utils.timezone import now
from scoped_rbac.models import Role, RoleAssignment

from scrud_django.checks import check_api_namespaces, check_api_versions
from scrud_django.core import urls as core_urls
from scrud_django.core.urls import absolute_reverse, first_absolute_reverse
from scrud_django.exceptions import StoredPolicyReference
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .front_ends import HSR_REL, split_links
from .models import Post
from .versioned import FOLDER

VERSIONED = pytest.mark.urls("tests.versioned_urls")

#: Each version's base URL, and the slug it serves the to-do lists under.
BASES = {
    "v1": ("http://testserver/v1/", "todo-lists"),
    "v2": ("http://testserver/x/v2/", "todo-items"),
}
#: Every mount of `tests.versioned_urls` a link could point into.
MOUNTS = ("/v0/", "/v1/", "/x/v2/")


@pytest.fixture
def admin(client):
    client.force_login(
        User.objects.create(username="admin", is_staff=True, is_superuser=True)
    )
    return client


@pytest.fixture
def served(db):
    """`tests.versioned_urls` loaded, and the types its versions serve
    registered in the test's transaction, each for its version, in its
    order (`tests.test_versioned_api.served`)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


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


def _targets(document):
    """Every link target in the HTTP Schema Resource `document` (each
    ``href`` and ``$ref`` value), however nested."""
    if isinstance(document, dict):
        for key, value in document.items():
            if key in ("href", "$ref") and isinstance(value, str):
                yield value
            else:
                yield from _targets(value)
    elif isinstance(document, list):
        for value in document:
            yield from _targets(value)


def _walk_hsr(client, base, response):
    """The HTTP Schema Resource `response` links to, fetched, and every
    link target in it: this server's in `base`, each answering 200."""
    target = _link_targets(response)[HSR_REL]
    _assert_in(base, [target])
    document = client.get(target)
    assert document.status_code == 200, (target, document.content)
    targets = list(_targets(json.loads(document.content)))
    # Every target is absolute: this server's are the version's; another's
    # (the problem details' schema and context) is no route of this server.
    assert all(urlsplit(url).scheme for url in targets), targets
    local = [url for url in targets if url.startswith("http://testserver/")]
    if local:
        _assert_in(base, local)
    for url in set(local):
        assert client.get(url).status_code == 200, url
    return local


def _create(client, path, body):
    response = client.post(path, body, content_type="application/json")
    assert response.status_code == 201, (path, response.content)
    return response


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_item_and_list_links_stay_in_the_version(admin, served, version):
    base, slug = BASES[version]
    collection = f"{base}{slug}/"
    path = collection.removeprefix("http://testserver")
    created = _create(admin, path, {"title": "Chores", "items": []})
    _assert_in(collection, [created["Location"]])
    _assert_in(base, _link_targets(created).values())
    listed = admin.get(path)
    assert listed.status_code == 200, listed.content
    _assert_in(base, _link_targets(listed).values())
    body = listed.json()
    _assert_in(collection, [entry["href"] for entry in body["content"]])
    for entry in body["content"]:
        _assert_in(
            base,
            [link[1 : link.index(">")] for link in split_links(entry["link"])],
        )
    item = admin.get(created["Location"])
    assert item.status_code == 200, item.content
    links = _link_targets(item)
    _assert_in(base, links.values())
    # The stored type's schema and context, served in the version.
    for rel in ("describedby", "http://www.w3.org/ns/json-ld#context"):
        assert admin.get(links[rel]).status_code == 200, links[rel]


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_api_urls")
@pytest.mark.parametrize("version", sorted(BASES))
def test_links_stay_in_the_version_under_a_per_request_urlconf(admin, served, version):
    # ROOT_URLCONF routes no version; a middleware routes each request by
    # tests.versioned_urls (request.urlconf). Django reverses in the
    # request's URLconf (get_urlconf()), and so does full_namespace.
    base, slug = BASES[version]
    collection = f"{base}{slug}/"
    path = collection.removeprefix("http://testserver")
    middleware = [*settings.MIDDLEWARE, "tests.middleware.VersionedUrlconfMiddleware"]
    with override_settings(MIDDLEWARE=middleware):
        created = _create(admin, path, {"title": "Chores", "items": []})
        _assert_in(collection, [created["Location"]])
        _assert_in(base, _link_targets(created).values())
        listed = admin.get(path)
        assert listed.status_code == 200, listed.content
        _assert_in(collection, [entry["href"] for entry in listed.json()["content"]])
        # An own-model router's hrefs (ApiContext.reverse, given the
        # request) too.
        post = Post.objects.create(title="t", state="draft", rbac_context="a")
        posts = admin.get(f"{base}posts/".removeprefix("http://testserver"))
        assert posts.status_code == 200, posts.content
        assert [entry["href"] for entry in posts.json()["content"]] == [
            f"{base}posts/{post.pk}/"
        ]


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_api_urls")
def test_full_namespace_walks_the_urlconf_in_use(served):
    # Outside a request, ROOT_URLCONF; inside one routed by another URLconf
    # (set_urlconf, as the handler sets request.urlconf), that one, each
    # answer cached for its own resolver.
    from tests.versioned_urls import V2

    assert core_urls.full_namespace("inner") == "a:b:inner"
    set_urlconf("tests.versioned_urls")
    try:
        assert core_urls.full_namespace("scrud-v2") == "x:scrud-v2"
        assert core_urls.known_full_namespace("scrud-v2") == "x:scrud-v2"
        assert V2.scrud_context.reverse("services") == "/x/v2/services/"
    finally:
        set_urlconf(None)
    assert core_urls.full_namespace("inner") == "a:b:inner"
    assert core_urls.known_full_namespace("scrud-v2") == "scrud-v2"


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_computed_links_stay_in_the_version(admin, served, version):
    base, _ = BASES[version]
    response = admin.get(f"{base.removeprefix('http://testserver')}word-count/a-b/")
    assert response.status_code == 200, response.content
    links = _link_targets(response)
    assert {"describedby", "http://www.w3.org/ns/json-ld#context"} <= set(links)
    _assert_in(base, links.values())


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_pagination_links_stay_in_the_version(admin, served, version):
    base, slug = BASES[version]
    path = f"{base}{slug}/".removeprefix("http://testserver")
    for title in ("a", "b", "c"):
        _create(admin, path, {"title": title, "items": []})
    first = admin.get(path, {"page_size": 1})
    assert first.status_code == 200, first.content
    second = admin.get(first.json()["next"])
    assert second.status_code == 200, second.content
    _assert_in(
        f"{base}{slug}/",
        [first.json()["next"], second.json()["next"], second.json()["previous"]],
    )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_the_service_catalog_stays_in_the_version(admin, served, version):
    base, _ = BASES[version]
    response = admin.get(f"{base.removeprefix('http://testserver')}services/")
    assert response.status_code == 200, response.content
    _assert_in(base, response.json().values())


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_hsr_documents_stay_in_the_version(admin, served, version):
    # Built by scrudful without a request (its link functions called with
    # (None, None)): the nested v2's under x:scrud-v2, the stored type
    # under its v2 slug.
    base, slug = BASES[version]
    collection = f"{base}{slug}/".removeprefix("http://testserver")
    created = _create(admin, collection, {"title": "Chores", "items": []})
    listed = admin.get(collection)
    assert listed.status_code == 200, listed.content
    list_targets = _walk_hsr(admin, base, listed)
    assert f"{base}collections-json-schema/{slug}/" in list_targets, list_targets
    assert f"{base}collections-json-ld/{slug}/" in list_targets, list_targets
    item = admin.get(created["Location"])
    assert item.status_code == 200, item.content
    item_targets = _walk_hsr(admin, base, item)
    assert any("/json-schema/" in url for url in item_targets), item_targets
    assert any("/json-ld/" in url for url in item_targets), item_targets
    own_model = admin.get(f"{base.removeprefix('http://testserver')}posts/")
    assert own_model.status_code == 200, own_model.content
    _walk_hsr(admin, base, own_model)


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


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_a_refused_transitions_policy_url_stays_in_the_version(client, served, version):
    base, _ = BASES[version]
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {
            "resource_type": FOLDER,
            "initial_states": {"open": 'name == "open"'},
            "states": {"closed": 'name == "closed"'},
            "transitions": {},
        },
        "workflow-policies",
    )
    client.force_login(_writer())
    folders = f"{base}folders/".removeprefix("http://testserver")
    created = _create(client, folders, {"name": "open"})
    refused = client.put(
        created["Location"],
        {"name": "closed"},
        content_type="application/json",
        HTTP_IF_MATCH=created["ETag"],
    )
    assert refused.status_code == 400, refused.content
    url = refused.json()["policy"]
    assert url == f"{base}workflow-policies/{policy.pk}/", url
    assert client.get(url).status_code == 200


@pytest.mark.django_db
@VERSIONED
def test_a_stored_policys_url_is_reversed_within_the_version(served):
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {
            "resource_type": FOLDER,
            "initial_states": {"any": "true"},
            "states": {},
            "transitions": {},
        },
        "workflow-policies",
    )
    reference = StoredPolicyReference(policy)
    for base, _ in BASES.values():
        request = RequestFactory().get(
            f"{base.removeprefix('http://testserver')}workflow-policies/"
        )
        request.resolver_match = resolve(request.path)
        assert reference.url(request) == f"{base}workflow-policies/{policy.pk}/"


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_role_hrefs_stay_in_the_version(admin, served, version):
    # scoped-rbac's detail_iri reverses within the request's full
    # namespace: pinned here for the nested v2.
    base, _ = BASES[version]
    Role(definition=True, etag=uuid4().hex, modified_at=now()).save()
    response = admin.get(f"{base.removeprefix('http://testserver')}roles/")
    assert response.status_code == 200, response.content
    hrefs = [entry["href"] for entry in response.json()["content"]]
    _assert_in(f"{base}roles/", hrefs)
    for href in hrefs:
        assert admin.get(href).status_code == 200, href
    # The role routes' semantic documents stay global (scoped_rbac.semantic_urls,
    # included once); every other Link is the version's.
    links = _link_targets(response).values()
    _assert_in(
        base,
        [url for url in links if not url.startswith("http://testserver/semantic/")],
    )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("version", sorted(BASES))
def test_own_model_hrefs_stay_in_the_version(admin, served, version):
    base, _ = BASES[version]
    Post.objects.create(title="First", body="text", rbac_context="")
    response = admin.get(f"{base.removeprefix('http://testserver')}posts/")
    assert response.status_code == 200, response.content
    hrefs = [entry["href"] for entry in response.json()["content"]]
    _assert_in(f"{base}posts/", hrefs)
    for href in hrefs:
        assert admin.get(href).status_code == 200, href


def _request_in(path):
    request = RequestFactory().get(path)
    request.resolver_match = resolve(path)
    return request


@pytest.mark.django_db
@VERSIONED
def test_a_route_missing_from_a_version_is_an_error_not_a_neighbour(served, caplog):
    # v1 routes the to-do lists as todo-lists and notes; v2 serves the
    # lists as todo-items and dropped the notes. Within v2 neither v1 name
    # reverses, by request or by namespace: an error, logged, never v1's.
    v1 = _request_in("/v1/todo-lists/")
    assert absolute_reverse("todo-lists-detail", args=[1], request=v1) == (
        "http://testserver/v1/todo-lists/1/"
    )
    v2 = _request_in("/x/v2/todo-items/")
    calls = (
        lambda name: absolute_reverse(name, args=[1], request=v2),
        lambda name: absolute_reverse(name, args=[1], namespace="scrud-v2"),
        lambda name: absolute_reverse(name, args=[1], namespace="x:scrud-v2"),
        lambda name: first_absolute_reverse([name], args=[1], request=v2),
    )
    for name in ("todo-lists-detail", "note-detail"):
        for call in calls:
            caplog.clear()
            with caplog.at_level(logging.ERROR, logger="scrud_django.urls"):
                with pytest.raises(NoReverseMatch):
                    call(name)
            errors = [
                record
                for record in caplog.records
                if record.name == "scrud_django.urls"
                and record.levelno == logging.ERROR
            ]
            assert len(errors) == 1, caplog.records
            assert "'v2'" in errors[0].getMessage(), errors[0].getMessage()
            assert name in errors[0].getMessage(), errors[0].getMessage()


@pytest.mark.django_db
@pytest.mark.urls("tests.versioned_neighbour_urls")
def test_a_version_never_falls_back_to_a_bare_name(served, caplog):
    # A global route of the same name (an app's, DRF's) is no link of v2.
    assert absolute_reverse("todo-lists-detail", args=[1]) == ("/bare/todo-lists/1/")
    v2 = _request_in("/x/v2/todo-items/")
    with caplog.at_level(logging.ERROR, logger="scrud_django.urls"):
        with pytest.raises(NoReverseMatch):
            absolute_reverse("todo-lists-detail", args=[1], request=v2)
        with pytest.raises(NoReverseMatch):
            absolute_reverse("todo-lists-detail", args=[1], namespace="scrud-v2")
        with pytest.raises(NoReverseMatch):
            first_absolute_reverse(["todo-lists-detail"], args=[1], request=v2)


@pytest.mark.django_db
@pytest.mark.urls("tests.ninja_only_urls")
def test_an_unversioned_bare_name_fallback_is_logged_at_debug(caplog):
    # The unversioned order is unchanged: the request's namespace first,
    # then the bare name, now logged.
    request = _request_in("/api/partner-profiles/")
    with caplog.at_level(logging.DEBUG, logger="scrud_django.urls"):
        with pytest.raises(NoReverseMatch):
            absolute_reverse("no-such-route", request=request)
    debug = [
        record
        for record in caplog.records
        if record.name == "scrud_django.urls" and record.levelno == logging.DEBUG
    ]
    assert len(debug) == 1, caplog.records
    assert "no-such-route" in debug[0].getMessage()


@pytest.mark.django_db
@pytest.mark.urls("tests.version_included_twice_urls")
def test_a_versioned_namespace_included_twice_is_e010_not_e014():
    # One full namespace included twice is E010 (Django reverses within the
    # first include only), naming the version; E014 is a version under
    # several distinct namespaces, which this is not.
    errors = check_api_namespaces(None)
    assert [error.id for error in errors] == ["scrud_django.E010"], errors
    assert errors[0].obj == "scrud-dup"
    assert "API version 'dup'" in errors[0].msg, errors[0].msg
    assert check_api_versions(None) == []


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_api_urls")
def test_an_unversioned_api_under_outer_namespaces_describes_its_links_there(admin):
    # An unversioned api() nested at a:b:inner (/a/b/api/): its HTTP Schema
    # Resources, built without a request, name its own routes under that
    # mount (they were a 500 before: follow-up ninja-hsr-link-targets).
    from tests.nested_api_urls import API

    for spec in API.scrud_specs:
        spec.register()
    base = "http://testserver/a/b/api/"
    created = _create(admin, "/a/b/api/todos/", {"title": "Chores"})
    _assert_in(f"{base}todos/", [created["Location"]])
    listed = admin.get("/a/b/api/todos/")
    assert listed.status_code == 200, listed.content
    list_targets = _walk_hsr(admin, base, listed)
    assert f"{base}collections-json-schema/todos/" in list_targets, list_targets
    assert f"{base}collections-json-ld/todos/" in list_targets, list_targets
    item = admin.get(created["Location"])
    assert item.status_code == 200, item.content
    _assert_in(base, _link_targets(item).values())
    item_targets = _walk_hsr(admin, base, item)
    assert any("/json-schema/" in url for url in item_targets), item_targets
    assert any("/json-ld/" in url for url in item_targets), item_targets
