"""``scrud_django.ninja.api(label=...)`` declares a version
(`tests.versioned_urls`): its own resources, carried forward from the
version it is based on (``based_on``) with additions, replacements and
removals, every router built afresh for it; its routes answer serving its
label (`scrud_django.ninja.versions.serve_version`). A label routed under
two namespaces, or declared but not routed, is ``scrud_django.E014``; a
slug served twice within one version is ``scrud_django.E015``; a type
route the version does not reverse within its namespace is
``scrud_django.E019``."""

import dataclasses
import importlib

import pytest
from django.contrib.auth.models import User
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.urls import Resolver404, resolve
from django.utils import timezone
from ninja import Router

import scrud_django.ninja
from scrud_django.checks import (
    check_api_versions,
    check_version_routes,
    check_version_slugs,
)
from scrud_django.core import lists
from scrud_django.core.types import route_authorization
from scrud_django.core.versions import serving_label, versions
from scrud_django.ninja.versions import (
    ApiContext,
    ScrudNinjaAPI,
    VersionDeclaration,
    slug_conflicts,
)

from .models import Note, Post
from .versioned import (
    folders_spec,
    posts_v1,
    tags_spec,
    todo_lists_spec,
    word_count_v1,
    word_count_v2,
)

VERSIONED = pytest.mark.urls("tests.versioned_urls")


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
    order: an earlier test may have imported it, and its registrations been
    rolled back."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(label=api.scrud_version.label)


def _rows():
    Post.objects.create(title="First", body="text", rbac_context="")
    Note.objects.create(text="a note", etag="1", modified_at=timezone.now())


def _in_namespace(path, namespace):
    """Whether `path` resolves to a route of the namespace `namespace`."""
    try:
        match = resolve(path)
    except Resolver404:
        return False
    return match.namespace == namespace


@pytest.mark.django_db
@VERSIONED
def test_each_version_serves_its_own_resources(admin, served):
    _rows()
    serving = {
        "scrud-v1": ["/v1/notes/", "/v1/posts/", "/v1/folders/", "/v1/todo-lists/"],
        "x:scrud-v2": [
            "/x/v2/comments/",
            "/x/v2/tags/",
            "/x/v2/posts/",
            "/x/v2/folders/",
            "/x/v2/todo-items/",
        ],
    }
    for namespace, paths in serving.items():
        for path in paths:
            assert _in_namespace(path, namespace), path
            response = admin.get(path)
            assert response.status_code == 200, (path, response.content)
    unserved = {
        "scrud-v1": ["/v1/comments/", "/v1/tags/"],
        "x:scrud-v2": ["/x/v2/notes/", "/x/v2/todo-lists/"],
    }
    for namespace, paths in unserved.items():
        for path in paths:
            assert not _in_namespace(path, namespace), path
            assert admin.get(path).status_code == 404, path
    # Each version represents a post its own way.
    (v1_item,) = admin.get("/v1/posts/").json()["content"]
    (v2_item,) = admin.get("/x/v2/posts/").json()["content"]
    post = Post.objects.get()
    assert v1_item["href"] == f"http://testserver/v1/posts/{post.pk}/", v1_item
    assert v2_item["href"] == f"http://testserver/x/v2/posts/{post.pk}/", v2_item
    v1_post, v2_post = v1_item["content"], v2_item["content"]
    assert admin.get(f"/x/v2/posts/{post.pk}/").json() == v2_post
    assert set(v1_post) == {"id", "title", "body", "state", "rbac_context"}, v1_post
    assert set(v2_post) == {"id", "headline", "status", "rbac_context"}, v2_post
    assert v2_post["headline"] == v1_post["title"] == "First"
    assert v2_post["status"] == v1_post["state"] == "draft"


@pytest.mark.django_db
@VERSIONED
def test_a_carried_forward_resource_is_built_for_the_new_version():
    from tests.versioned_urls import V1, V2

    assert folders_spec in V2.scrud_declaration.types
    # Carried forward in place: folders as it is, the to-do lists and the
    # word count replaced where they were, tags added last.
    todo_items, folders, word_count, tags = V2.scrud_declaration.types
    assert todo_items == todo_lists_spec.with_slug("todo-items")
    assert todo_items.slug == "todo-items"
    assert folders is folders_spec
    assert word_count is word_count_v2
    assert tags is tags_spec
    assert V1.scrud_declaration.types == (todo_lists_spec, folders_spec, word_count_v1)
    assert list(V2.scrud_declaration.routers) == ["posts/", "comments/"]
    # One declaration, two routers: each version builds its own.
    assert V1.scrud_routers["folders/"] is not V2.scrud_routers["folders/"]
    assert V1.scrud_routers["posts/"] is not V2.scrud_routers["posts/"]
    assert isinstance(V1, ScrudNinjaAPI) and isinstance(V2, ScrudNinjaAPI)
    assert V1.scrud_version is versions()["v1"]
    assert V2.scrud_context == ApiContext(label="v2", urls_namespace="scrud-v2")


@pytest.mark.django_db
@VERSIONED
def test_the_route_marks_survive_the_version_wrapper(admin, served, monkeypatch):
    match = resolve("/v1/folders/")
    assert match.namespace == "scrud-v1"
    assert route_authorization(match.func) is None
    seen = []
    list_body = lists.list_body

    def recording(*args, **kwargs):
        seen.append(serving_label())
        return list_body(*args, **kwargs)

    monkeypatch.setattr(lists, "list_body", recording)
    assert admin.get("/v1/folders/").status_code == 200
    assert admin.get("/x/v2/folders/").status_code == 200
    assert seen == ["v1", "v2"]
    # Outside a request, no version serves.
    assert serving_label() is None


@pytest.mark.django_db
@VERSIONED
def test_the_namespace_is_the_full_one_once_routed():
    from tests.versioned_urls import V1, V2

    resolve("/v1/")
    assert V1.urls_namespace == "scrud-v1"
    assert V2.urls_namespace == "x:scrud-v2"
    assert V2.scrud_context.full_namespace() == "x:scrud-v2"
    # ninja's root reverses in the full namespace.
    assert V2.get_root_path({}) == "/x/v2/"


@pytest.mark.django_db
@VERSIONED
def test_declaring_against_a_missing_base_key_is_refused():
    from tests.versioned_urls import V1

    before = dict(versions())
    with pytest.raises(ImproperlyConfigured, match="nope/"):
        scrud_django.ninja.api(label="v3", based_on=V1, remove=["nope/"])
    with pytest.raises(ImproperlyConfigured, match="nope/"):
        scrud_django.ninja.api(label="v3", based_on=V1, replace={"nope/": posts_v1})
    with pytest.raises(ImproperlyConfigured, match="todo-lists"):
        scrud_django.ninja.api(label="v3", based_on=V1, add=[todo_lists_spec])
    with pytest.raises(ImproperlyConfigured, match="posts/"):
        scrud_django.ninja.api(
            label="v3", based_on=V1, add_routers={"posts/": posts_v1}
        )
    # Refused before anything was registered.
    assert dict(versions()) == before


@pytest.mark.django_db
def test_carrying_forward_needs_a_version():
    from tests.versioned_urls import V1

    with pytest.raises(TypeError, match="version"):
        scrud_django.ninja.api(based_on=V1, ui_types=False)
    with pytest.raises(TypeError, match="based_on"):
        scrud_django.ninja.api(label="v3", add=[todo_lists_spec], ui_types=False)
    with pytest.raises(TypeError, match="version"):
        scrud_django.ninja.api(
            deprecated=timezone.now(), ui_types=False, urls_namespace="nowhere"
        )
    # The keyword that names a version is `label` (`version` is ninja's).
    with pytest.raises(TypeError, match=r"api\(based_on=\.\.\.\) needs a label"):
        scrud_django.ninja.api(based_on=V1, ui_types=False)
    with pytest.raises(TypeError, match=r"api\(sunset_link=\.\.\.\) needs a label"):
        scrud_django.ninja.api(
            sunset_link="https://example.org/s",
            ui_types=False,
            urls_namespace="nowhere",
        )


@pytest.mark.django_db
def test_a_router_instance_needs_an_unversioned_api():
    with pytest.raises(TypeError, match="router factories"):
        scrud_django.ninja.api(label="v3", routers={"plain/": Router()}, ui_types=False)
    with pytest.raises(TypeError, match=r"api\(label=\.\.\.\) takes router"):
        scrud_django.ninja.api(label="v3", routers={"plain/": Router()}, ui_types=False)
    assert "v3" not in versions()
    # Unversioned, a router instance is mounted as it is, and a factory is
    # called with the API's context.
    built = []

    def factory(ctx):
        built.append(ctx)
        return Router()

    plain = Router()
    unversioned = scrud_django.ninja.api(
        routers={"plain/": plain, "made/": factory},
        urls_namespace="unversioned-routers",
        ui_types=False,
    )
    assert unversioned.scrud_routers["plain/"] is plain
    assert built == [ApiContext(label=None, urls_namespace="unversioned-routers")]
    assert unversioned.scrud_version is None


@pytest.mark.django_db
@VERSIONED
def test_reimporting_a_versioned_urlconf_rebuilds():
    import tests.versioned_urls

    resolve("/v1/")
    first = tests.versioned_urls.V1
    importlib.reload(tests.versioned_urls)
    assert tests.versioned_urls.V1 is not first
    assert versions()["v1"].urls_namespace == "scrud-v1"
    assert versions()["v2"].urls_namespace == "scrud-v2"


@pytest.mark.django_db
@VERSIONED
def test_a_second_namespace_for_a_label_is_refused():
    import tests.versioned_urls  # noqa: F401 (registers v1 in scrud-v1)

    with pytest.raises(ImproperlyConfigured, match="v1"):
        scrud_django.ninja.api(label="v1", urls_namespace="other", ui_types=False)
    assert versions()["v1"].urls_namespace == "scrud-v1"


@pytest.mark.django_db
@pytest.mark.parametrize("label", ["v1\n", "v1\x00", "V1"])
def test_a_label_no_version_could_have_is_refused_before_anything(label):
    # `types.md` I1: ``api(label="v1\n")`` built a version (in the
    # namespace "scrud-v1\n") beside ``api(label="v1")``.
    before = dict(versions())
    with pytest.raises(ImproperlyConfigured, match="label"):
        scrud_django.ninja.api(label=label, ui_types=False)
    assert dict(versions()) == before


@pytest.mark.django_db
@VERSIONED
def test_the_versioned_urls_are_not_a_version_error():
    assert check_api_versions(None) == []
    assert check_version_slugs(None) == []
    assert check_version_routes(None) == []


@pytest.mark.django_db
@pytest.mark.urls("tests.version_twice_urls")
def test_a_version_routed_under_two_namespaces_is_an_error():
    errors = check_api_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E014"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert "'twice'" in error.msg, error.msg
    assert "a:scrud-twice" in error.msg and "b:scrud-twice" in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E014" in {message.id for message in ran}, ran


@pytest.mark.django_db
@pytest.mark.urls("tests.version_unrouted_urls")
def test_a_version_not_routed_is_an_error():
    errors = check_api_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E014"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert "'unrouted'" in error.msg, error.msg
    assert "not routed" in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E014" in {message.id for message in ran}, ran


@pytest.mark.django_db
@pytest.mark.urls("tests.version_slug_clash_urls")
def test_a_slug_served_twice_in_a_version_is_an_error():
    errors = check_version_slugs(None)
    assert [e.id for e in errors] == ["scrud_django.E015"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert "'clash'" in error.msg, error.msg
    assert "'folders'" in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E015" in {message.id for message in ran}, ran


@pytest.mark.django_db
@pytest.mark.urls("tests.version_captured_prefix_urls")
def test_a_version_whose_type_routes_do_not_reverse_is_an_error():
    errors = check_version_routes(None)
    assert [e.id for e in errors] == ["scrud_django.E019"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert error.obj == "captured", error
    assert "'captured'" in error.msg, error.msg
    assert "scrud-captured:folders-list" in error.msg, error.msg
    assert "scrud-captured:folders-detail" in error.msg, error.msg
    # A computed type has an item route alone.
    assert "scrud-captured:word-count-detail" in error.msg, error.msg
    assert "word-count-list" not in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E019" in {message.id for message in ran}, ran


@pytest.mark.django_db
@VERSIONED
def test_a_slug_clash_in_a_version_the_urlconf_does_not_route_is_not_reported():
    # Built (process-wide) by importing its URLconf, but not routed by the
    # one in use: E015 asks only of the versions it routes.
    clash = importlib.import_module("tests.version_slug_clash_urls").CLASH
    assert slug_conflicts(clash.scrud_specs, clash.scrud_declaration.routers)
    assert check_version_slugs(None) == []


@pytest.mark.django_db
@pytest.mark.urls("tests.version_twice_captured_urls")
def test_a_version_routed_under_two_namespaces_is_not_asked_to_reverse():
    # Neither location reverses its type routes; which one its links name
    # is undecided, E014's to report, not E019's.
    assert [e.id for e in check_api_versions(None)] == ["scrud_django.E014"]
    assert check_version_routes(None) == []


def test_an_iri_under_two_slugs_in_a_version_is_a_conflict():
    renamed = dataclasses.replace(folders_spec, slug="binders")
    declaration = VersionDeclaration(types=(folders_spec, renamed), routers={})
    (problem,) = slug_conflicts(declaration.types, declaration.routers)
    assert folders_spec.resource_type_uri in problem, problem
    assert "'folders'" in problem and "'binders'" in problem, problem
    (problem,) = slug_conflicts([folders_spec], {"services/": posts_v1})
    assert "'services'" in problem, problem
    assert slug_conflicts([folders_spec], {"posts/": posts_v1}) == []
