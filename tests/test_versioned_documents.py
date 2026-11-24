"""Each version serves the schema and JSON-LD context documents generated
from its own code (`tests.versioned_urls`: v1 at ``/v1/``, v2 at
``/x/v2/``): a computed type's (its spec's schema and context functions)
and an own-model router's (``ctx.register_documents``), at
``type-documents/<slug>/json-schema/`` and ``.../json-ld/`` under the
version's mount, which their ``Link``s name. A stored type keeps its one
stored schema and context, served under each version's mount; scoped-rbac's
role routes keep the global ``semantic/`` documents; an unversioned API
keeps the stored rows and scoped-rbac's ``semantic/``. No storage, no
migration."""

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.urls import NoReverseMatch, reverse
from django.utils.timezone import now
from scoped_rbac import semantic
from scoped_rbac.models import Role

from scrud_django.core import documents
from scrud_django.ninja.api import RESERVED_SLUGS
from scrud_django.ninja.versions import ApiContext, building_router

from .models import Post
from .test_versioned_links import _assert_in, _link_targets, _walk_hsr
from .versioned import POST, PostOutV1, PostOutV2

VERSIONED = pytest.mark.urls("tests.versioned_urls")

#: Each version's base URL.
BASES = {"v1": "http://testserver/v1/", "v2": "http://testserver/x/v2/"}
SCHEMA = "describedby"
CONTEXT = "http://www.w3.org/ns/json-ld#context"


@pytest.fixture
def admin(client):
    client.force_login(
        User.objects.create(username="admin", is_staff=True, is_superuser=True)
    )
    return client


@pytest.fixture
def served(db):
    """`tests.versioned_urls` loaded, and the types its versions serve
    registered in the test's transaction, each for its version
    (`tests.test_versioned_api.served`)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


def _path(url):
    return url.removeprefix("http://testserver")


def _documents(client, response, media_types=True):
    """The schema and context `response`'s ``Link`` names (their URLs), and
    the documents fetched from them."""
    links = _link_targets(response)
    schema, context = links[SCHEMA], links[CONTEXT]
    schema_answer = client.get(schema)
    context_answer = client.get(context)
    assert schema_answer.status_code == 200, (schema, schema_answer.content)
    assert context_answer.status_code == 200, (context, context_answer.content)
    if media_types:
        assert schema_answer["Content-Type"] == "application/schema+json"
        assert context_answer["Content-Type"] == "application/ld+json"
    return (schema, context), (schema_answer.json(), context_answer.json())


@pytest.mark.django_db
@VERSIONED
def test_a_computed_types_documents_are_its_versions(admin, served):
    urls = {}
    documents = {}
    for version, base in BASES.items():
        response = admin.get(f"{_path(base)}word-count/a-b/")
        assert response.status_code == 200, response.content
        urls[version], documents[version] = _documents(admin, response)
        assert urls[version] == (
            f"{base}type-documents/word-count/json-schema/",
            f"{base}type-documents/word-count/json-ld/",
        )
    # The URLs differ only by the version's prefix.
    assert [url.removeprefix(BASES["v1"]) for url in urls["v1"]] == [
        url.removeprefix(BASES["v2"]) for url in urls["v2"]
    ]
    v1_schema, v1_context = documents["v1"]
    v2_schema, v2_context = documents["v2"]
    assert set(v1_schema["properties"]) == {"key", "words"}
    assert set(v2_schema["properties"]) == {"key", "word_count", "characters"}
    assert set(v1_context) == {"ex", "key", "words"}
    assert set(v2_context) == {"ex", "key", "word_count", "characters"}


@pytest.mark.django_db
@VERSIONED
def test_an_own_models_documents_are_its_versions(admin, served):
    post = Post.objects.create(title="First", body="text", rbac_context="")
    urls = {}
    documents = {}
    for version, base in BASES.items():
        response = admin.get(f"{_path(base)}posts/{post.pk}/")
        assert response.status_code == 200, response.content
        urls[version], documents[version] = _documents(admin, response)
        assert urls[version] == (
            f"{base}type-documents/posts/json-schema/",
            f"{base}type-documents/posts/json-ld/",
        )
        # Its HTTP Schema Resource (built without a request) names them too,
        # within the version, each answering 200.
        described = _walk_hsr(admin, base, response)
        assert set(urls[version]) <= set(described), described
    assert [url.removeprefix(BASES["v1"]) for url in urls["v1"]] == [
        url.removeprefix(BASES["v2"]) for url in urls["v2"]
    ]
    v1_schema, v1_context = documents["v1"]
    v2_schema, v2_context = documents["v2"]
    assert v1_schema == PostOutV1.json_schema()
    assert v2_schema == PostOutV2.json_schema()
    assert set(v1_schema["properties"]) == {"id", "title", "body", "state"} | {
        "rbac_context"
    }
    assert set(v2_schema["properties"]) == {"id", "headline", "status"} | {
        "rbac_context"
    }
    assert set(v1_context) - {"ex"} == set(v1_schema["properties"])
    assert set(v2_context) - {"ex"} == set(v2_schema["properties"])


@pytest.mark.django_db
@VERSIONED
def test_the_role_routes_keep_the_global_semantic_documents(admin, served):
    # Spec §4: scoped-rbac's role routes are mounted in every version, and
    # their semantic documents stay global (scoped_rbac.semantic_urls,
    # included once): their data is the same in every version.
    role = Role(definition=True, etag="e", modified_at=now())
    role.save()
    for base in BASES.values():
        listed = admin.get(f"{_path(base)}roles/")
        assert listed.status_code == 200, listed.content
        links = _link_targets(listed)
        assert links[SCHEMA] == (
            "http://testserver/semantic/schemas/rbac.Role.list.json"
        )
        assert links[CONTEXT] == (
            "http://testserver/semantic/contexts/rbac.Role.list.jsonld"
        )
        item = admin.get(f"{_path(base)}roles/{role.pk}/")
        assert item.status_code == 200, item.content
        links = _link_targets(item)
        assert links[SCHEMA] == "http://testserver/semantic/schemas/rbac.Role.json"
        assert links[CONTEXT] == (
            "http://testserver/semantic/contexts/rbac.Role.jsonld"
        )
        for url in links.values():
            if url.startswith("http://testserver/semantic/"):
                assert admin.get(url).status_code == 200, url


@pytest.mark.django_db
@VERSIONED
def test_a_stored_types_documents_are_its_rows_at_each_versions_url(admin, served):
    # One stored schema and context, served under each version's mount
    # (json-schema-detail, json-ld-detail): the same document.
    urls = {}
    documents = {}
    for version, base in BASES.items():
        created = admin.post(
            f"{_path(base)}folders/", {"name": "Inbox"}, content_type="application/json"
        )
        assert created.status_code == 201, created.content
        urls[version], documents[version] = _documents(
            admin, created, media_types=False
        )
        _assert_in(base, urls[version])
        assert "/type-documents/" not in "".join(urls[version])
    assert [url.removeprefix(BASES["v1"]) for url in urls["v1"]] == [
        url.removeprefix(BASES["v2"]) for url in urls["v2"]
    ]
    assert documents["v1"] == documents["v2"]
    assert set(documents["v1"][0]["properties"]) == {"name"}


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "path",
    [
        # Not a slug the version serves.
        "/v1/type-documents/nothing/json-schema/",
        "/v1/type-documents/nothing/json-ld/",
        # v2's comments are not v1's.
        "/v1/type-documents/comments/json-schema/",
        # A stored type's documents are its rows, not served here.
        "/v1/type-documents/folders/json-schema/",
        "/x/v2/type-documents/tags/json-ld/",
    ],
)
def test_a_version_serves_only_its_own_generated_documents(admin, served, path):
    assert admin.get(path).status_code == 404


@pytest.mark.django_db
@VERSIONED
def test_the_type_documents_are_routed_in_versions_alone(served):
    assert reverse("scrud-v1:type-json-schema", args=["posts"]) == (
        "/v1/type-documents/posts/json-schema/"
    )
    assert reverse("x:scrud-v2:type-json-ld", args=["posts"]) == (
        "/x/v2/type-documents/posts/json-ld/"
    )


@pytest.mark.django_db
@pytest.mark.urls("tests.ninja_urls")
def test_an_unversioned_api_routes_no_type_documents():
    with pytest.raises(NoReverseMatch):
        reverse("scrud:type-json-schema", args=["posts"])


def test_type_documents_is_a_reserved_slug():
    assert "type-documents" in RESERVED_SLUGS


@pytest.fixture
def semantic_registry(monkeypatch):
    """scoped-rbac's semantic registries, emptied of anything a test adds."""
    monkeypatch.setattr(semantic, "_generated_schemas", {})
    monkeypatch.setattr(semantic, "_contexts", dict(semantic._contexts))
    monkeypatch.setattr(semantic, "served_by", {})


@pytest.mark.django_db
@pytest.mark.urls("tests.versioned_urls")
def test_an_unversioned_context_keeps_scoped_rbacs_semantic_documents(
    semantic_registry,
):
    # Today's links: scoped-rbac's global semantic routes, its registry the
    # unversioned API's.
    ctx = ApiContext(version=None, urls_namespace="scrud")
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    context = {"a": {"@id": "http://example.org/a"}}
    ctx.register_documents("tests.Unversioned", schema=lambda: schema, context=context)
    assert semantic.schema_for("tests.Unversioned") == schema
    assert semantic.context_for("tests.Unversioned") == context
    assert ctx.schema_link("tests.Unversioned")(None) == (
        "/semantic/schemas/tests.Unversioned.json"
    )
    assert ctx.context_link("tests.Unversioned")(None) == (
        "/semantic/contexts/tests.Unversioned.jsonld"
    )
    assert semantic.served_by["tests.Unversioned"] == {"ninja"}


def test_a_versions_documents_are_registered_by_a_router_factory():
    # A version serves a router's documents under its prefix's slug, which
    # only api() building the router knows.
    ctx = ApiContext(version="v1", urls_namespace="scrud-v1")
    with pytest.raises(ImproperlyConfigured, match="router factory"):
        ctx.register_documents(POST, schema={"type": "object"})
    with (
        building_router("a/b/"),
        pytest.raises(ImproperlyConfigured, match="one URL segment"),
    ):
        ctx.register_documents(POST, schema={"type": "object"})


@pytest.fixture
def label():
    """A version label whose documents the test registers, forgotten
    after."""
    yield "documents-test"
    documents.clear_documents("documents-test")


def test_one_slug_serves_one_types_documents(label):
    documents.register_documents(label, "tests://A", slug="a", schema={})
    with pytest.raises(ImproperlyConfigured, match="tests://A and tests://B"):
        documents.register_documents(label, "tests://B", slug="a", schema={})
    with pytest.raises(ImproperlyConfigured, match="'a' and 'b'"):
        documents.register_documents(label, "tests://A", slug="b", schema={})
    # Registered again under its slug, it is replaced.
    documents.register_documents(label, "tests://A", slug="a", context={"x": 1})
    registered = documents.documents_for(label, "tests://A")
    assert registered == documents.TypeDocuments(slug="a", context={"x": 1})
    assert documents.documents_for_slug(label, "a") is registered
    documents.clear_documents(label)
    assert documents.documents_for(label, "tests://A") is None
    assert documents.documents_for_slug(label, "a") is None
    assert documents.documents_for(None, "tests://A") is None


def test_a_document_is_served_as_a_copy_of_its_json():
    served = {"a": {"b": 1}}
    copy = documents.resolved(lambda: served)
    assert copy == served
    copy["a"]["b"] = 2
    assert served == {"a": {"b": 1}}
    assert documents.resolved('{"c": [1]}') == {"c": [1]}
    assert documents.resolved(lambda: '{"c": [1]}') == {"c": [1]}
