"""The family router (ninja): a type defined through the API is served by
every API that serves its family, at once, and answers as a code-declared
type does; every other path falls through to what the URLconf mounts after
the API."""

import json
import logging
import re

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, Resolver404, resolve, reverse

from scrud_django import collection_type_uri_for
from scrud_django import families as public
from scrud_django.models import ResourceType
from scrud_django.registration import store_type, type_db

from .factories import user_with
from .fixtures import (  # noqa: F401
    isolate_code_families,
    isolate_representations,
    store_defined_type,
)
from .steps import PlainClient

# As `tests.family_urls` declares its code type (not imported here: its
# import builds the API, which reads the database).
PARITY_URI = "tests://FamilyT6Parity"
PARITY_SLUG = "family-t6-parity"
SCHEMA = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
    },
}
CONTEXT = {"@context": {"name": "https://family-t6.test/terms/name"}}

PREFIX = "https://family-t6.test/types/"
THING = PREFIX + "Thing"
SLUG = "family-t6-thing"
FAMILY_URLS = pytest.mark.urls("tests.family_urls")
VERSIONED_URLS = pytest.mark.urls("tests.family_versioned_urls")
OFF_URLS = pytest.mark.urls("tests.family_off_urls")

#: The operation ids of the family router (Global Constraints).
FAMILY_OPERATIONS = {
    "family_list",
    "family_create",
    "family_retrieve",
    "family_replace",
    "family_destroy",
}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)


@pytest.fixture
def parity():
    """`tests.family_urls`' code-declared type, its row stored: the first
    test to import the URLconf stored it, and that test's rollback removed
    it."""
    from .family_urls import PARITY

    PARITY.register()


def user(*type_uris):
    """A user who may read and write `type_uris` (their lists too),
    definitions and families."""
    granted = [
        public.TYPE_DEFINITION_TYPE_URI,
        public.TYPE_FAMILY_TYPE_URI,
        *type_uris,
        *(collection_type_uri_for(type_uri) for type_uri in type_uris),
    ]
    grants = {
        method: granted
        for method in ("http.GET", "http.POST", "http.PUT", "http.DELETE")
    }
    return user_with((grants, ""))


def logged_in(*type_uris):
    client = PlainClient()
    client.force_login(user(*type_uris))
    return client


def define(client, base="/api/", type_uri=THING, slug=SLUG, **extra):
    body = dict(type_uri=type_uri, slug=slug, schema=SCHEMA, context=CONTEXT)
    body.update(extra)
    response = client.post(f"{base}type-definitions/", body, format="json")
    assert response.status_code == 201, response.content
    return response


def store(type_uri, slug):
    """A type stored under `type_uri` with its definition (served everywhere
    its family is)."""
    return store_defined_type(type_uri, slug, SCHEMA, CONTEXT)


def store_bare(type_uri, slug):
    """A type row stored under `type_uri` with no definition (served
    nowhere, R10)."""
    return store_type(type_uri, slug, 1, SCHEMA, CONTEXT, using=type_db())


def family(client, prefix, base="/api/", **extra):
    response = client.post(
        f"{base}type-families/", dict(prefix=prefix, **extra), format="json"
    )
    assert response.status_code == 201, response.content
    return response


# --- answers as a code-declared type's -------------------------------------


def exchanges(client, list_url):
    """The answers to one run of every method on the type at `list_url`."""
    answers = []
    created = client.post(list_url, {"name": "first"}, format="json")
    assert created.status_code == 201, created.content
    item = created["Location"]
    answers.append(("create", created))
    answers.append(("list", client.get(list_url)))
    answers.append(("list head", client.head(list_url)))
    answers.append(("list options", client.options(list_url)))
    read = client.get(item)
    answers.append(("read", read))
    answers.append(("read head", client.head(item)))
    answers.append(("item options", client.options(item)))
    answers.append(("patch", client.patch(item, {"name": "x"}, format="json")))
    replaced = client.put(
        item, {"name": "second"}, format="json", HTTP_IF_MATCH=read["ETag"]
    )
    answers.append(("replace", replaced))
    answers.append(("destroy", client.delete(item, HTTP_IF_MATCH=replaced["ETag"])))
    answers.append(("gone", client.get(item)))
    answers.append(("no such page", client.get(f"{list_url}?page=9")))
    return answers


# An item's ETag (a uuid's hex) or a list's (a SHA-256), quoted or not.
ETAG = re.compile(r"\b[0-9a-f]{32}(?:[0-9a-f]{32})?\b")
HTTP_DATE = re.compile(r"\w{3}, \d\d \w{3} \d{4} \d\d:\d\d:\d\d GMT")


def normalized(text, slug, type_uri):
    """`text` without what differs between two types answering alike:
    their slug and IRI, keys, ETags, dates and the HTTP Schema Resource
    route (a type router's, under its slug; the family router's, at the
    API's root)."""
    text = re.sub(r"/api/(?:[-\w]+/)?_hsr/[^>\"]*", "/api/_hsr/HSR", text)
    text = text.replace(type_uri, "TYPE").replace(slug, "SLUG")
    text = ETAG.sub("ETAG", text)
    text = HTTP_DATE.sub("DATE", text)
    return re.sub(r"/\d+/", "/N/", text)


def answer(response, slug, type_uri):
    headers = {
        name: normalized(value, slug, type_uri)
        for name, value in response.headers.items()
        if name != "Content-Length"
    }
    body = response.content.decode()
    if body and "json" in response.get("Content-Type", ""):
        body = json.dumps(json.loads(body), sort_keys=True)
    return response.status_code, headers, normalized(body, slug, type_uri)


@pytest.mark.django_db
@FAMILY_URLS
def test_a_family_type_is_listed_created_read_replaced_and_deleted(parity):
    client = logged_in(THING, PARITY_URI)
    define(client)
    family_answers = exchanges(client, f"/api/{SLUG}/")
    code_answers = exchanges(client, f"/api/{PARITY_SLUG}/")
    assert [name for name, _ in family_answers] == [name for name, _ in code_answers]
    for (name, ours), (_, theirs) in zip(family_answers, code_answers, strict=True):
        assert answer(ours, SLUG, THING) == answer(theirs, PARITY_SLUG, PARITY_URI), (
            name
        )
    statuses = [response.status_code for _, response in family_answers]
    assert statuses == [201, 200, 200, 204, 200, 200, 204, 405, 200, 204, 404, 404]
    # The links name the family type's own routes and documents.
    created = family_answers[0][1]
    assert created["Location"].startswith(f"http://testserver/api/{SLUG}/")
    assert "/api/json-schema/" in created["Link"], created["Link"]
    listed = family_answers[1][1].json()
    assert listed["count"] == 1
    assert listed["content"][0]["href"] == created["Location"]


@pytest.mark.django_db
@FAMILY_URLS
def test_conditional_requests_on_a_family_type():
    client = logged_in(THING)
    define(client)
    created = client.post(f"/api/{SLUG}/", {"name": "first"}, format="json")
    item = created["Location"]
    etag = created["ETag"]
    assert client.get(item, HTTP_IF_NONE_MATCH=etag).status_code == 304
    stale = client.put(
        item, {"name": "x"}, format="json", HTTP_IF_MATCH='"not-the-etag"'
    )
    assert stale.status_code == 412, stale.content
    listed = client.get(f"/api/{SLUG}/")
    again = client.get(f"/api/{SLUG}/", HTTP_IF_NONE_MATCH=listed["ETag"])
    assert again.status_code == 304
    assert client.get(item).json() == {"name": "first"}


@pytest.mark.django_db
@FAMILY_URLS
def test_the_family_routes_http_schema_resources_name_no_type():
    """What scrudful's describe mode loses for family types: the family
    router's HTTP Schema Resources are built without a request, so they
    name no type's schema or context (a type router's name its own); each
    response's Links still name its type's documents."""
    client = logged_in(THING)
    define(client)
    for path, hsr in (
        (f"/api/{SLUG}/", "/api/_hsr/type_slug"),
        (f"/api/{SLUG}/1/", "/api/_hsr/type_slug.slug"),
    ):
        response = client.options(path)
        assert f"<http://testserver{hsr}>" in response["Link"], response["Link"]
    listed = client.get("/api/_hsr/type_slug")
    assert listed.status_code == 200
    document = listed.json()
    assert "content" not in document["get"]["responses"]["200"]
    assert "requestBody" not in document["post"]
    created = client.post(f"/api/{SLUG}/", {"name": "a"}, format="json")
    assert "/api/json-schema/" in created["Link"]
    assert (
        f"/api/collections-json-schema/{SLUG}/" in client.get(f"/api/{SLUG}/")["Link"]
    )
    for document in ("collections-json-schema", "collections-json-ld"):
        response = client.get(f"/api/{document}/{SLUG}/")
        assert response.status_code == 200, (document, response.content)


# --- every other path falls through ------------------------------------------


@pytest.mark.django_db
@FAMILY_URLS
def test_paths_that_are_not_family_types_fall_through(parity):
    client = logged_in(THING, PARITY_URI)
    define(client)
    # A family type is served, so the family router's patterns are tried.
    assert client.get(f"/api/{SLUG}/").status_code == 200
    # The own API and the plain view mounted after the scrud API answer.
    response = client.get("/api/family-t6-own/")
    assert (response.status_code, response.json()) == (200, {"own": "list"})
    response = client.get("/api/family-t6-own/k1/")
    assert (response.status_code, response.json()) == (200, {"own": "k1"})
    response = client.get("/api/family-t6-plain/k2/")
    assert (response.status_code, response.json()) == (200, {"plain": "k2"})
    # A slug that is no type is Django's 404: no pattern matches it.
    assert client.get("/api/no-such-t6/").status_code == 404
    assert client.get("/api/no-such-t6/1/").status_code == 404
    for path in ("/api/no-such-t6/", "/api/no-such-t6/1/"):
        with pytest.raises(Resolver404):
            resolve(path)
    # The UI's page of a code type still renders.
    page = client.get(f"/{PARITY_SLUG}/", HTTP_ACCEPT="text/html")
    assert page.status_code == 200, page.content
    assert resolve(f"/{PARITY_SLUG}/").url_name == "list"


@pytest.mark.django_db
@FAMILY_URLS
def test_a_type_outside_any_family_is_not_served():
    store("https://nofamily-t6.test/types/Thing", "nofamily-t6-thing")
    client = logged_in("https://nofamily-t6.test/types/Thing")
    assert client.get("/api/nofamily-t6-thing/").status_code == 404
    with pytest.raises(Resolver404):
        resolve("/api/nofamily-t6-thing/")
    # Under the family, a type stored alike is served.
    store(PREFIX + "Stored", "family-t6-stored")
    assert resolve("/api/family-t6-stored/").url_name == "family-list"


@pytest.mark.django_db
@FAMILY_URLS
def test_a_type_row_under_a_family_with_no_definition_is_not_served():
    """R10 (spec Goal 4): only definitions under a family are served; a
    type row a server stored under a family's prefix, with no
    ``TypeDefinition``, is not."""
    store_bare(PREFIX + "Bare", "family-t6-bare")
    client = logged_in(PREFIX + "Bare")
    assert client.get("/api/family-t6-bare/").status_code == 404
    for path in ("/api/family-t6-bare/", "/api/family-t6-bare/1/"):
        with pytest.raises(Resolver404):
            resolve(path)


@pytest.mark.django_db
@FAMILY_URLS
def test_a_code_claimed_iri_under_a_family_is_not_served_by_the_family_router(
    monkeypatch,
):
    """The code-declared type wins (spec section 2): once code claims the
    IRI of a type defined under a family (a DRF registration, say, which
    notes no fixed slug of the ninja API), the family router no longer
    serves it."""
    from scrud_django import registration

    isolate_representations(monkeypatch)
    claimed = PREFIX + "Claimed"
    store(claimed, "family-t6-claimed")
    assert resolve("/api/family-t6-claimed/").url_name == "family-list"
    registration.json_resource_type_spec(
        claimed, "family-t6-claimed", schema_func=lambda: SCHEMA
    ).register()
    for path in ("/api/family-t6-claimed/", "/api/family-t6-claimed/1/"):
        with pytest.raises(Resolver404):
            resolve(path)


@pytest.mark.django_db
@OFF_URLS
def test_families_false_serves_no_family_routes_and_no_family_types():
    from .family_off_urls import API

    store(PREFIX + "Off", "family-t6-off-thing")
    client = logged_in(PREFIX + "Off")
    assert client.get("/off/family-t6-off-thing/").status_code == 404
    for slug in (public.TYPE_DEFINITION_SLUG, public.TYPE_FAMILY_SLUG):
        assert client.get(f"/off/{slug}/").status_code == 404, slug
    for name in ("family-list", "family-detail"):
        with pytest.raises(NoReverseMatch):
            reverse(f"family-t6-off:{name}", kwargs={"type_slug": "x", "slug": 1})
    served = {spec.resource_type_uri for spec in API.scrud_specs}
    assert public.TYPE_DEFINITION_TYPE_URI not in served
    assert public.TYPE_FAMILY_TYPE_URI not in served


def family_reads(queries):
    """The SQL of the captured `queries` that names the ``TypeFamily`` or
    ``TypeDefinition`` type IRI: a lookup of the family types."""
    return [
        query["sql"]
        for query in queries
        if public.TYPE_FAMILY_TYPE_URI in query["sql"]
        or public.TYPE_DEFINITION_TYPE_URI in query["sql"]
    ]


def errors_logged(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "scrud_django.urls" and record.levelno >= logging.ERROR
    ]


#: `tests.family_off_urls` as the URLconf, beside `tests.family_urls`.
OFF = override_settings(ROOT_URLCONF="tests.family_off_urls")


@pytest.mark.django_db
@FAMILY_URLS
def test_the_catalog_of_an_api_without_families_lists_none_and_logs_nothing(caplog):
    """An API that mounts no family router (``families=False``) looks no
    family type up for its catalog: none listed, no ERROR logged for a link
    it cannot reverse, and no family read (as many queries with a family
    type stored as without)."""
    client = logged_in(THING)
    with OFF:
        assert client.get("/off/services/").status_code == 200
        with CaptureQueriesContext(connection) as before:
            assert client.get("/off/services/").status_code == 200
    define(client)
    assert THING in client.get("/api/services/").json()
    with OFF:
        with caplog.at_level(logging.ERROR, logger="scrud_django.urls"):
            with CaptureQueriesContext(connection) as after:
                response = client.get("/off/services/")
    assert response.status_code == 200, response.content
    assert THING not in response.json()
    assert errors_logged(caplog) == []
    assert family_reads(after.captured_queries) == []
    assert len(after.captured_queries) == len(before.captured_queries)


@pytest.mark.django_db
@FAMILY_URLS
def test_collection_documents_of_an_api_without_families_404_a_family_type():
    """A collection document of a family type answers only in an API that
    serves it: 200 in the family API, 404 in one built with
    ``families=False`` (whose code-declared types' documents still
    answer)."""
    client = logged_in(THING)
    define(client)
    documents = ("collections-json-schema", "collections-json-ld")
    for document in documents:
        response = client.get(f"/api/{document}/{SLUG}/")
        assert response.status_code == 200, (document, response.content)
    with OFF:
        for document in documents:
            response = client.get(f"/off/{document}/{SLUG}/")
            assert response.status_code == 404, (document, response.content)
            code = client.get(f"/off/{document}/json-schema/")
            assert code.status_code == 200, (document, code.content)


# --- versions --------------------------------------------------------------


@pytest.mark.django_db
@VERSIONED_URLS
def test_versions():
    limited = "https://family-t6-fa1.test/types/"
    client = logged_in(limited + "A", PREFIX + "B")
    # A family listing ["fa1"] is served by fa1 and not fa2.
    family(client, limited, base="/fa1/", versions=["fa1"])
    store(limited + "A", "family-t6-fa1-a")
    assert client.get("/fa1/family-t6-fa1-a/").status_code == 200
    assert client.get("/fx/fa2/family-t6-fa1-a/").status_code == 404
    # A definition served {"fa2": "latest"} only by fa2.
    define(
        client,
        base="/fa1/",
        type_uri=PREFIX + "B",
        slug="family-t6-fa2-b",
        served={"fa2": "latest"},
    )
    assert client.get("/fx/fa2/family-t6-fa2-b/").status_code == 200
    assert client.get("/fa1/family-t6-fa2-b/").status_code == 404
    created = client.post("/fx/fa2/family-t6-fa2-b/", {"name": "b"}, format="json")
    assert created.status_code == 201, created.content
    # Its links stay in the serving version, under its outer namespace.
    assert created["Location"].startswith(
        "http://testserver/fx/fa2/family-t6-fa2-b/"
    ), created["Location"]
    listed = client.get("/fx/fa2/family-t6-fa2-b/").json()
    assert listed["content"][0]["href"] == created["Location"]


@pytest.mark.django_db
@VERSIONED_URLS
def test_a_versions_catalog_without_families_lists_none(caplog):
    """A version built with ``families=False`` (``fa3``) lists, links and
    describes no family type, even one whose stored family names no
    versions; a version with families (``fa1``) lists it."""
    everywhere = "https://family-t6-fa3.test/types/"
    client = logged_in(everywhere + "A")
    family(client, everywhere, base="/fa1/")
    store(everywhere + "A", "family-t6-fa3-a")
    assert everywhere + "A" in client.get("/fa1/services/").json()
    assert (
        client.get("/fa1/collections-json-schema/family-t6-fa3-a/").status_code == 200
    )
    with caplog.at_level(logging.ERROR, logger="scrud_django.urls"):
        response = client.get("/fa3/services/")
        documents = [
            client.get(f"/fa3/{document}/family-t6-fa3-a/").status_code
            for document in ("collections-json-schema", "collections-json-ld")
        ]
    assert response.status_code == 200, response.content
    assert everywhere + "A" not in response.json()
    assert documents == [404, 404]
    assert errors_logged(caplog) == []


@pytest.mark.django_db
@FAMILY_URLS
def test_a_family_listing_versions_is_not_served_by_an_unversioned_api():
    limited = "https://family-t6-unv.test/types/"
    client = logged_in(limited + "A")
    family(client, limited, versions=["fa1"])
    store(limited + "A", "family-t6-unv-a")
    assert client.get("/api/family-t6-unv-a/").status_code == 404
    with pytest.raises(Resolver404):
        resolve("/api/family-t6-unv-a/")


COLLECTION_DOCUMENTS = ("collections-json-schema", "collections-json-ld")


@pytest.mark.django_db
@FAMILY_URLS
def test_collection_documents_of_a_family_type_the_api_does_not_serve_are_404():
    """In an API that mounts a family router, a collection document answers
    only for a family type that API serves: not for one whose family names
    versions only (an unversioned API serves it not), nor for one whose
    definition's ``served`` names another version alone."""
    limited = "https://family-t6-unv-docs.test/types/"
    client = logged_in(limited + "A", PREFIX + "Elsewhere")
    family(client, limited, versions=["fa1"])
    store(limited + "A", "family-t6-unv-docs-a")
    define(
        client,
        type_uri=PREFIX + "Elsewhere",
        slug="family-t6-elsewhere",
        served={"fa1": "latest"},
    )
    for slug in ("family-t6-unv-docs-a", "family-t6-elsewhere"):
        for document in COLLECTION_DOCUMENTS:
            response = client.get(f"/api/{document}/{slug}/")
            assert response.status_code == 404, (slug, document, response.content)


@pytest.mark.django_db
@FAMILY_URLS
def test_collection_documents_of_a_type_row_with_no_definition_are_404():
    """A type row stored under a family's prefix with no ``TypeDefinition``
    is served by no family router (R10, `served_family_type`), so the family
    API describes no collection of it either."""
    store_bare(PREFIX + "BareDocs", "family-t6-bare-docs")
    client = logged_in(PREFIX + "BareDocs")
    for document in COLLECTION_DOCUMENTS:
        response = client.get(f"/api/{document}/family-t6-bare-docs/")
        assert response.status_code == 404, (document, response.content)


# --- OpenAPI ---------------------------------------------------------------


@pytest.mark.django_db
@FAMILY_URLS
def test_the_openapi_document_names_the_family_operations_once():
    client = logged_in()
    document = client.get("/api/openapi.json").json()
    paths_of = {}
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if method != "head" and isinstance(operation, dict):
                paths_of.setdefault(operation["operationId"], []).append(path)
    assert FAMILY_OPERATIONS <= set(paths_of), sorted(paths_of)
    assert {op: paths_of[op] for op in FAMILY_OPERATIONS} == {
        "family_list": ["/api/{type_slug}/"],
        "family_create": ["/api/{type_slug}/"],
        "family_retrieve": ["/api/{type_slug}/{slug}/"],
        "family_replace": ["/api/{type_slug}/{slug}/"],
        "family_destroy": ["/api/{type_slug}/{slug}/"],
    }
    parameters = document["paths"]["/api/{type_slug}/{slug}/"]["get"]["parameters"]
    assert {p["name"] for p in parameters if p["in"] == "path"} == {
        "type_slug",
        "slug",
    }


# --- links -----------------------------------------------------------------


@pytest.mark.django_db
@FAMILY_URLS
def test_type_reverse_gives_a_code_type_its_own_route_and_a_family_type_the_familys(
    parity,
):
    from django.urls import get_resolver

    from scrud_django.core.urls import absolute_reverse, type_reverse
    from scrud_django.registration import get_resource_type_for

    get_resolver().url_patterns  # noqa: B018
    code = get_resource_type_for(PARITY_SLUG)
    for kind, args in (("list", []), ("detail", [5])):
        assert type_reverse(
            code, kind, key=5, namespace="family-t6"
        ) == absolute_reverse(f"{PARITY_SLUG}-{kind}", args=args, namespace="family-t6")
    assert type_reverse(code, "detail", key=5, namespace="family-t6") == (
        f"/api/{PARITY_SLUG}/5/"
    )
    family_type = store(THING, SLUG)
    assert type_reverse(family_type, "list", namespace="family-t6") == f"/api/{SLUG}/"
    assert (
        type_reverse(family_type, "detail", key=5, namespace="family-t6")
        == f"/api/{SLUG}/5/"
    )
    # Neither a route of its own nor a family's: as its own route's reverse.
    stray = store("https://nofamily-t6.test/types/Stray", "nofamily-t6-stray")
    with pytest.raises(NoReverseMatch):
        type_reverse(stray, "detail", key=5, namespace="family-t6")
    with pytest.raises(ValueError):
        type_reverse(family_type, "item", namespace="family-t6")


@pytest.mark.django_db
@FAMILY_URLS
def test_type_routed_answers_whether_type_reverse_finds_a_route(parity, caplog):
    """`type_routed` (#63) asks as `type_reverse` reverses, logging nothing
    at ERROR where there is no route: a code type's own route and a family
    type's family route are routed; a type neither has, and a family type
    in an API that mounts no family router, are not."""
    from django.urls import get_resolver

    from scrud_django.core.urls import type_routed
    from scrud_django.registration import get_resource_type_for

    get_resolver().url_patterns  # noqa: B018
    code = get_resource_type_for(PARITY_SLUG)
    family_type = store(THING, SLUG)
    stray = store("https://nofamily-t6.test/types/Stray", "nofamily-t6-stray")
    for kind in ("list", "detail"):
        assert type_routed(code, kind, key=5, namespace="family-t6")
        assert type_routed(family_type, kind, key=5, namespace="family-t6")
        assert not type_routed(stray, kind, key=5, namespace="family-t6")
    with OFF, caplog.at_level(logging.ERROR, logger="scrud_django.urls"):
        get_resolver().url_patterns  # noqa: B018
        assert not type_routed(family_type, "detail", key=5)
    assert errors_logged(caplog) == []
    with pytest.raises(ValueError):
        type_routed(family_type, "item", namespace="family-t6")


# --- fixed routes always win ------------------------------------------------


@pytest.mark.django_db
@FAMILY_URLS
def test_a_slug_whose_path_a_later_view_serves_is_refused():
    """A view the URLconf mounts after the API under its prefix (the plain
    view's item path, the own API's list path) keeps its paths: a
    definition whose slug the family route would shadow there is refused
    (400, naming the slug), and nothing is stored."""
    client = logged_in()
    for slug in ("family-t6-plain", "family-t6-own"):
        response = client.post(
            "/api/type-definitions/",
            dict(type_uri=THING, slug=slug, schema=SCHEMA, context=CONTEXT),
            format="json",
        )
        assert response.status_code == 400, response.content
        text = response.content.decode()
        assert "type-definition-invalid" in text, text
        assert slug in text and "slug" in text, text
    assert not ResourceType.objects.filter(type_uri=THING).exists()
    # The plain view and the own API still answer.
    assert client.get("/api/family-t6-plain/1/").json() == {"plain": "1"}
    assert client.get("/api/family-t6-own/").json() == {"own": "list"}
    # An API that would not serve the type does not refuse its slug: a
    # family limited to a version the unversioned API is not.
    limited = "https://family-t6-later.test/types/"
    family(client, limited, versions=["fa1"])
    created = client.post(
        "/api/type-definitions/",
        dict(
            type_uri=limited + "A",
            slug="family-t6-own",
            schema=SCHEMA,
            context=CONTEXT,
        ),
        format="json",
    )
    assert created.status_code == 201, created.content
    assert client.get("/api/family-t6-own/").json() == {"own": "list"}


# --- based_on carries families forward --------------------------------------


@pytest.mark.django_db
def test_based_on_carries_families_forward_unless_given():
    import scrud_django.ninja
    from scrud_django.ninja.api import _reset_version

    labels = ("fb1", "fb2", "fb3")
    try:
        base = scrud_django.ninja.api(label="fb1", families=False, ui_types=False)
        carried = scrud_django.ninja.api(label="fb2", based_on=base)
        given = scrud_django.ninja.api(label="fb3", based_on=base, families=True)
        assert (base.scrud_families, carried.scrud_families) == (False, False)
        assert given.scrud_families is True

        def serves_families(api):
            iris = {spec.resource_type_uri for spec in api.scrud_specs}
            names = {getattr(pattern, "name", None) for pattern in api.urls[0]}
            return (
                public.TYPE_DEFINITION_TYPE_URI in iris,
                public.TYPE_FAMILY_TYPE_URI in iris,
                "family-list" in names,
                "family-detail" in names,
            )

        assert serves_families(carried) == (False, False, False, False)
        assert serves_families(given) == (True, True, True, True)
    finally:
        for label in labels:
            _reset_version(label)


def put(client, location, **changes):
    read = client.get(location)
    assert read.status_code == 200, read.content
    return client.put(
        location,
        {**read.json(), **changes},
        format="json",
        HTTP_IF_MATCH=read["ETag"],
    )


@pytest.mark.django_db
@FAMILY_URLS
def test_widening_served_may_not_shadow_a_later_view():
    """A definition the unversioned API did not serve (``served`` names
    ``fa1`` alone) may take the own API's slug; widening its ``served`` to
    every API is refused (400, naming the slug), and the own API keeps its
    path."""
    client = logged_in()
    created = define(client, slug="family-t6-own", served={"fa1": "latest"})
    response = put(client, created["Location"], served={"*": "latest"})
    assert response.status_code == 400, response.content
    text = response.content.decode()
    assert "type-definition-invalid" in text and "family-t6-own" in text, text
    assert client.get(created["Location"]).json()["served"] == {"fa1": "latest"}
    assert client.get("/api/family-t6-own/").json() == {"own": "list"}
    # A change of served that shadows nothing is accepted.
    response = put(
        client, created["Location"], served={"fa1": "latest", "fa2": "latest"}
    )
    assert response.status_code == 200, response.content


@pytest.mark.django_db
@FAMILY_URLS
def test_widening_a_familys_versions_may_not_shadow_a_later_view():
    """A family limited to ``fa1`` may hold a type with the own API's slug;
    dropping its ``versions`` (every API serves it then) is refused (400
    ``type-family-invalid``, naming the slug), and the own API keeps its
    path."""
    limited = "https://family-t6-widen.test/types/"
    client = logged_in()
    created = family(client, limited, versions=["fa1"])
    define(client, type_uri=limited + "A", slug="family-t6-own")
    response = client.put(
        created["Location"],
        {"prefix": limited},
        format="json",
        HTTP_IF_MATCH=client.get(created["Location"])["ETag"],
    )
    assert response.status_code == 400, response.content
    text = response.content.decode()
    assert "type-family-invalid" in text and "family-t6-own" in text, text
    assert client.get(created["Location"]).json()["versions"] == ["fa1"]
    assert client.get("/api/family-t6-own/").json() == {"own": "list"}
    # A change of versions that shadows nothing is accepted.
    response = put(client, created["Location"], versions=["fa1", "fa2"])
    assert response.status_code == 200, response.content


@pytest.mark.django_db
@FAMILY_URLS
def test_a_family_types_links_never_name_a_foreign_route_of_its_slug():
    """An un-namespaced ``family-t6-legacy-detail`` route elsewhere in the
    project (``/legacy/``) is no route of the family type
    ``family-t6-legacy``: its Location and hrefs are the family route's."""
    from scrud_django.core.urls import type_reverse
    from scrud_django.registration import get_resource_type_for

    legacy = PREFIX + "Legacy"
    client = logged_in(legacy)
    define(client, type_uri=legacy, slug="family-t6-legacy")
    created = client.post("/api/family-t6-legacy/", {"name": "a"}, format="json")
    assert created.status_code == 201, created.content
    location = created["Location"]
    assert location.startswith("http://testserver/api/family-t6-legacy/"), location
    listed = client.get("/api/family-t6-legacy/").json()
    assert listed["content"][0]["href"] == location
    # Without a request, named by the API's namespace, alike.
    row = get_resource_type_for("family-t6-legacy", using=type_db())
    assert (
        type_reverse(row, "detail", key=7, namespace="family-t6")
        == "/api/family-t6-legacy/7/"
    )
    assert reverse("family-t6-legacy-detail", args=[7]) == "/legacy/family-t6-legacy/7/"


# --- ASGI ------------------------------------------------------------------


@pytest.mark.django_db
@FAMILY_URLS
def test_under_asgi_paths_answer_as_without_families(monkeypatch, caplog):
    """R11: Django resolves a path on the event loop under ASGI, where the
    family converter's database read raises ``SynchronousOnlyOperation``:
    the converter then matches nothing (family types are served only
    through the sync handler), so an unknown path is Django's 404 and a
    path a later view owns reaches it, as without families, and the
    converter logs a warning once per process."""
    import logging

    from asgiref.sync import async_to_sync
    from django.test import AsyncClient

    from scrud_django.core import families as core_families

    monkeypatch.setattr(core_families, "_event_loop_warned", False)
    client = AsyncClient(raise_request_exception=False)
    with caplog.at_level(logging.WARNING, logger="scrud_django.urls"):
        unknown = async_to_sync(client.get)("/api/no-such-t6-asgi/")
        later = async_to_sync(client.get)("/api/family-t6-plain/k2/")
        again = async_to_sync(client.get)("/api/no-such-t6-asgi/1/")
    assert unknown.status_code == 404, unknown.content
    assert (later.status_code, later.json()) == (200, {"plain": "k2"})
    assert again.status_code == 404, again.content
    warnings = [
        record
        for record in caplog.records
        if record.name == "scrud_django.urls" and "event loop" in record.getMessage()
    ]
    assert len(warnings) == 1, warnings
    assert warnings[0].levelno == logging.WARNING
