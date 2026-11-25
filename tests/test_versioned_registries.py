"""What depends on a type's representation is registered per API version
(`tests.versioned_urls`): its hooks (`scrud_django.core.types.type_options`,
a computed type's ``compute`` included), its slug and route names
(`slug_for`, `route_name`) and the service catalog. One IRI is served by
several versions, even under different slugs (v1's ``todo-lists`` is v2's
``todo-items``), while its ``ResourceType`` row keeps the first slug it was
registered with. A versioned registration leaves the unversioned registries
untouched. A stored type served by several versions with different specs
is ``scrud_django.E016``; served by a version and an unversioned API with
different hooks, it is ``ImproperlyConfigured``. Inside a version, a
lookup reads that version's registrations, then the unversioned ones,
never another version's; building a version again forgets what it no
longer serves."""

import dataclasses
import functools
import importlib
import logging

import pytest
from django.contrib.auth.models import User
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections
from django.http import Http404

import scrud_django.ninja
from scrud_django import registration, services
from scrud_django.checks import check_stored_type_versions
from scrud_django.core import transitions, types
from scrud_django.core.computed import computed_answer
from scrud_django.core.types import (
    TypeOptions,
    hook_leaf,
    register_type_options,
    route_name,
    served_slug,
    slug_for,
    type_options,
    type_options_for_slug,
)
from scrud_django.core.versions import serving_as
from scrud_django.models import ResourceType
from scrud_django.ninja.versions import representation_conflicts

from .models import Post
from .resource_types import TODO_LIST_TYPE_URI
from .versioned import (
    FOLDER,
    POST,
    TAG,
    WORD_COUNT,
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
    rolled back (`tests.test_versioned_api.served`)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


def _create(client, path):
    response = client.post(
        path, {"title": "Chores", "items": []}, content_type="application/json"
    )
    assert response.status_code == 201, (path, response.content)
    return response


@pytest.mark.django_db
@VERSIONED
def test_a_stored_type_keeps_its_row_slug_and_routes_by_version(admin, served):
    # One row, with the slug of the first version that registered it.
    assert ResourceType.objects.get(type_uri=TODO_LIST_TYPE_URI).slug == "todo-lists"
    for base, slug in (
        ("http://testserver/v1/", "todo-lists"),
        ("http://testserver/x/v2/", "todo-items"),
    ):
        collection = f"{base}{slug}/"
        path = collection.removeprefix("http://testserver")
        created = _create(admin, path)
        assert created["Location"].startswith(collection), created["Location"]
        listed = admin.get(path)
        assert listed.status_code == 200, listed.content
        hrefs = [item["href"] for item in listed.json()["content"]]
        assert hrefs, listed.json()
        assert all(href.startswith(collection) for href in hrefs), hrefs
        catalog = admin.get(f"{base.removeprefix('http://testserver')}services/")
        assert catalog.status_code == 200, catalog.content
        assert catalog.json()[TODO_LIST_TYPE_URI] == collection, catalog.json()
    # v2 serves no todo-lists, v1 no todo-items.
    assert admin.get("/x/v2/todo-lists/").status_code == 404
    assert admin.get("/v1/todo-items/").status_code == 404
    # Still one row, still v1's slug.
    assert ResourceType.objects.get(type_uri=TODO_LIST_TYPE_URI).slug == "todo-lists"


@pytest.mark.django_db
@VERSIONED
def test_a_stored_type_is_the_same_resource_in_both_versions(admin, served):
    created = _create(admin, "/v1/todo-lists/")
    pk = created["Location"].rstrip("/").rpartition("/")[2]
    v1 = admin.get(f"/v1/todo-lists/{pk}/")
    v2 = admin.get(f"/x/v2/todo-items/{pk}/")
    assert v1.status_code == v2.status_code == 200, (v1.content, v2.content)
    assert v1.json() == v2.json() == created.json()
    assert v1["ETag"] == v2["ETag"] == created["ETag"]


@pytest.mark.django_db
@VERSIONED
def test_a_computed_type_computes_per_version(admin, served):
    v1 = admin.get("/v1/word-count/one-two-three/")
    v2 = admin.get("/x/v2/word-count/one-two-three/")
    assert v1.status_code == v2.status_code == 200, (v1.content, v2.content)
    assert v1.json() == {"key": "one-two-three", "words": 3}
    assert v2.json() == {"key": "one-two-three", "word_count": 3, "characters": 11}
    # Each version's options, by IRI and by slug. Outside any version, a
    # computed type's are no version's: each version computes it its own
    # way (only a stored type's are the same in every version).
    v1_compute = type_options(WORD_COUNT, version="v1").compute
    v2_compute = type_options(WORD_COUNT, version="v2").compute
    assert v1_compute is not v2_compute
    assert type_options_for_slug("word-count", version="v2").compute is v2_compute
    with serving_as("v2"):
        assert type_options(WORD_COUNT).compute is v2_compute
    assert type_options(WORD_COUNT, version=None).compute is None


@pytest.mark.django_db
@VERSIONED
def test_unversioned_registries_are_untouched(monkeypatch, caplog):
    import tests.versioned_urls

    # The built-in types register through module-level caches, once per
    # process (their first registration adds them to the catalog): done
    # before the registries are emptied.
    for spec in registration.built_in_type_specs():
        spec.register()
    monkeypatch.setattr(types, "_OPTIONS", {})
    monkeypatch.setattr(types, "_SLUG_IRIS", {})
    monkeypatch.setattr(types, "_IRI_SLUGS", {})
    monkeypatch.setattr(services, "services", {})
    with caplog.at_level(logging.WARNING, logger="scrud_django.core.types"):
        importlib.reload(tests.versioned_urls)
    assert types._OPTIONS == {}
    assert types._SLUG_IRIS == {}
    assert types._IRI_SLUGS == {}
    assert services.services == {}
    # v1's and v2's word count are each their own version's: no
    # registration replaces another's hooks.
    assert [r.getMessage() for r in caplog.records] == []
    assert slug_for(TODO_LIST_TYPE_URI, version="v1") == "todo-lists"
    assert slug_for(TODO_LIST_TYPE_URI, version="v2") == "todo-items"
    assert type_options_for_slug("todo-items", version="v2") is (
        todo_lists_spec.options
    )


def test_options_slugs_and_route_names_answer_per_version(monkeypatch):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, {})
    monkeypatch.setattr(types, "_OPTIONS", {})
    monkeypatch.setattr(types, "_SLUG_IRIS", {})
    monkeypatch.setattr(types, "_IRI_SLUGS", {})
    first = TypeOptions(content_filter=True)
    second = TypeOptions(methods={"GET"})
    iri = "tests://Versioned"
    register_type_options(iri, first, slug="things", version="r1")
    register_type_options(iri, second, slug="items", version="r2")
    assert type_options(iri, version="r1") is first
    assert type_options(iri, version="r2") is second
    assert type_options_for_slug("things", version="r1") is first
    assert type_options_for_slug("items", version="r2") is second
    # A version without the IRI or the slug: never another version's.
    assert type_options(iri, version="r3") == TypeOptions()
    assert type_options_for_slug("items", version="r1") == TypeOptions()
    # Outside any version, a stored type's by its IRI (its versions agree,
    # E016); a slug is never read in a version, where it may name another
    # IRI in each.
    assert type_options(iri, version=None) is first
    assert type_options_for_slug("items", version=None) == TypeOptions()
    assert type_options_for_slug("nothing", version="r1") == TypeOptions()
    # The serving version's, by default.
    with serving_as("r2"):
        assert type_options(iri) is second
        assert slug_for(iri) == "items"
    assert slug_for(iri, version="r1") == "things"
    row = ResourceType(type_uri=iri, slug="things")
    assert route_name(row, "detail", version="r2") == "items-detail"
    assert route_name(row, "list", version="r1") == "things-list"
    # Outside any version, a row's route is named by its own slug, as before.
    assert route_name(row, "detail", version=None) == "things-detail"
    with pytest.raises(ValueError, match="kind"):
        route_name(row, "item", version="r1")
    # The unversioned registries hold none of it.
    assert types._OPTIONS == types._SLUG_IRIS == types._IRI_SLUGS == {}
    # Registered unversioned too with other hooks than the versions': a
    # stored type's hooks are the same wherever it is served.
    with pytest.raises(ImproperlyConfigured, match="r1"):
        register_type_options(iri, TypeOptions(), slug="things")
    assert types._OPTIONS == types._SLUG_IRIS == types._IRI_SLUGS == {}
    assert type_options(iri, version="r2") is second


def test_a_computed_type_under_another_slug_computes_with_its_version(monkeypatch):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, {})
    register_type_options(
        WORD_COUNT, word_count_v1.options, slug="word-count", version="r1"
    )
    register_type_options(
        WORD_COUNT, word_count_v2.options, slug="tallies", version="r2"
    )
    # One row, with the first registration's slug.
    row = ResourceType(type_uri=WORD_COUNT, slug="word-count")
    with serving_as("r2"):
        assert served_slug(row) == "tallies"
        content, _ = computed_answer(None, row, "a-b")
    assert content == {"key": "a-b", "word_count": 2, "characters": 2}
    with serving_as("r1"):
        content, _ = computed_answer(None, row, "a-b")
    assert content == {"key": "a-b", "words": 2}
    assert served_slug(row, version=None) == "word-count"


def _unreachable(execute, sql, params, many, context):
    """A connection's ``execute_wrapper``: the database is unreachable."""
    raise OperationalError("could not connect to server: Connection refused")


@pytest.mark.django_db
def test_a_versioned_registration_is_deferred_by_iri(
    monkeypatch, django_capture_on_commit_callbacks
):
    iri, first, later = "tests://DeferredVersioned", "deferred", "deferred-items"
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, {})
    monkeypatch.setattr(types, "_TYPE_SLUGS", set())
    monkeypatch.setattr(services, "versioned", {})
    monkeypatch.setattr(registration, "_PENDING_IRIS", {})
    monkeypatch.setattr(registration, "_PROBED", {})
    spec = registration.json_resource_type_spec(iri, first)
    renamed = spec.with_slug(later)
    # The database is unreachable while both versions register the type
    # (a URLconf imported then), the first under its own slug.
    with connections[registration.type_db()].execute_wrapper(_unreachable):
        assert spec.register(urls_func=lambda s: [s], version="r1") == [first]
        assert renamed.register(urls_func=lambda s: [s], version="r2") == [later]
    # Pending by IRI (the row is the type's), not by either version's slug.
    assert list(registration._PENDING_IRIS) == [iri]
    assert first not in registration._PENDING_REGISTRATIONS
    assert later not in registration._PENDING_REGISTRATIONS
    assert iri in services.versioned["r1"] and iri in services.versioned["r2"]
    assert iri not in services.services
    assert not ResourceType.objects.filter(type_uri=iri).exists()
    with django_capture_on_commit_callbacks(execute=True):
        registered = registration.get_resource_type_for_iri(iri)
    assert registered.type_uri == iri
    # The row takes the first version's slug, as it does when the database
    # is reachable.
    assert registered.slug == first
    assert ResourceType.objects.get(type_uri=iri).slug == first
    assert iri not in registration._PENDING_IRIS
    assert registration.get_resource_type_for_iri("tests://Missing") is None


@pytest.mark.django_db
def test_a_later_version_keeps_the_rows_slug_under_debug(settings, monkeypatch):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, {})
    monkeypatch.setattr(types, "_TYPE_SLUGS", set())
    monkeypatch.setattr(services, "versioned", {})
    settings.DEBUG = True
    iri = "tests://DebugVersioned"
    spec = registration.json_resource_type_spec(iri, "first-slug")
    spec.register(version="r1")
    spec.with_slug("second-slug").register(version="r2")
    assert ResourceType.objects.get(type_uri=iri).slug == "first-slug"


@pytest.mark.django_db
def test_a_service_is_added_to_its_version_alone(monkeypatch):
    monkeypatch.setattr(services, "versioned", {})
    services.add_service(
        "tests://Elsewhere", lambda request=None: "/r1/elsewhere/", version="r1"
    )
    assert "tests://Elsewhere" not in services.services
    with serving_as("r1"):
        assert services.catalog(None) == {"tests://Elsewhere": "/r1/elsewhere/"}
    with serving_as("r2"):
        assert services.catalog(None) == {}
    # Outside a version, the unversioned catalog.
    assert "tests://Elsewhere" not in services.catalog(None)


@pytest.mark.django_db
@VERSIONED
def test_the_versioned_urls_serve_one_representation_per_stored_type():
    assert check_stored_type_versions(None) == []


def test_a_stored_type_served_with_different_specs_is_a_conflict():
    filtered = dataclasses.replace(
        folders_spec,
        options=dataclasses.replace(folders_spec.options, content_filter=True),
    )
    (problem,) = representation_conflicts(
        {"a": [folders_spec], "b": [filtered.with_slug("binders")]}
    )
    assert FOLDER in problem, problem
    assert "'a'" in problem and "'b'" in problem, problem
    assert "options" in problem, problem
    # The same spec under another slug is the same representation.
    assert (
        representation_conflicts(
            {"a": [folders_spec], "b": [folders_spec.with_slug("binders")]}
        )
        == []
    )


@pytest.mark.django_db
@pytest.mark.urls("tests.version_drift_urls")
def test_a_stored_type_whose_spec_drifts_between_versions_is_an_error():
    errors = check_stored_type_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E016"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert FOLDER in error.msg, error.msg
    assert "'drift-a'" in error.msg and "'drift-b'" in error.msg, error.msg
    assert "options" in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E016" in {message.id for message in ran}, ran


def test_a_type_served_stored_by_one_version_and_computed_by_another_is_a_conflict():
    from tests.version_kind_change_urls import computed_folders

    (problem,) = representation_conflicts(
        {"a": [folders_spec], "b": [computed_folders]}
    )
    assert FOLDER in problem, problem
    assert "stored type by the API version 'a'" in problem, problem
    assert "computed type by 'b'" in problem, problem
    # Either order, and whichever versions serve it alike beside them.
    (problem,) = representation_conflicts(
        {"a": [computed_folders], "b": [computed_folders], "c": [folders_spec]}
    )
    assert "computed type by the API version 'a'" in problem, problem
    assert "stored type by 'c'" in problem, problem


@pytest.mark.django_db
@pytest.mark.urls("tests.version_kind_change_urls")
def test_a_stored_type_replaced_by_a_computed_type_is_an_error():
    errors = check_stored_type_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E016"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert FOLDER in error.msg, error.msg
    assert "'kind-stored'" in error.msg and "'kind-computed'" in error.msg
    assert "ResourceType row" in error.msg, error.msg
    assert "IRI of its own" in error.hint, error.hint
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E016" in {message.id for message in ran}, ran


def test_with_slug_copies_the_spec_under_another_slug():
    renamed = todo_lists_spec.with_slug("todo-items")
    assert renamed.slug == "todo-items"
    assert renamed.resource_type_uri == todo_lists_spec.resource_type_uri
    assert renamed.options is todo_lists_spec.options
    assert renamed._registration_arguments() == {
        **todo_lists_spec._registration_arguments(),
        "slug": "todo-items",
    }
    assert todo_lists_spec.slug == "todo-lists"


def _empty_registries(monkeypatch):
    """`scrud_django.core.types`' registries, unversioned and versioned,
    empty for the test and restored after it."""
    for name in (
        "_OPTIONS",
        "_SLUG_IRIS",
        "_IRI_SLUGS",
        "_VERSIONED_OPTIONS",
        "_VERSIONED_SLUG_IRIS",
        "_VERSIONED_IRI_SLUGS",
    ):
        monkeypatch.setattr(types, name, {})


def _deny(request, resource_type, body, context):
    return False


def _denying(reason):
    """A check closing over `reason`: each call builds a new, equal one (as
    a URLconf imported again builds its hooks again)."""

    def deny(request, resource_type, body, context):
        return reason is None

    return deny


def _allow(request, resource_type, body, context):
    return True


def test_a_version_cannot_drop_an_unversioned_registrations_hooks(monkeypatch):
    guarded = TypeOptions(checks=(_deny,))
    iri = "tests://Guarded"
    # Unversioned first, then a version serving the stored type without its
    # check: its writes would skip it.
    _empty_registries(monkeypatch)
    register_type_options(iri, guarded, slug="guarded")
    for slug in ("guarded", "shields"):
        with pytest.raises(ImproperlyConfigured) as raised:
            register_type_options(iri, TypeOptions(), slug=slug, version="r1")
        assert iri in str(raised.value) and "'r1'" in str(raised.value)
        assert "'guarded'" in str(raised.value), raised.value
    # Nor with another check in its place.
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri, TypeOptions(checks=(_allow,)), slug="guarded", version="r1"
        )
    assert types._VERSIONED_OPTIONS == types._VERSIONED_SLUG_IRIS == {}
    assert type_options(iri, version="r1") is guarded
    # The same hooks, under the version's own slug, are its to serve.
    register_type_options(iri, guarded, slug="shields", version="r1")
    assert type_options(iri, version="r1") is guarded
    # The version first, then an unversioned registration without its
    # check.
    _empty_registries(monkeypatch)
    register_type_options(iri, guarded, slug="shields", version="r1")
    for slug in ("guarded", "shields"):
        with pytest.raises(ImproperlyConfigured) as raised:
            register_type_options(iri, TypeOptions(), slug=slug)
        assert iri in str(raised.value) and "'r1'" in str(raised.value)
    assert types._OPTIONS == types._SLUG_IRIS == types._IRI_SLUGS == {}
    register_type_options(iri, guarded, slug="guarded")
    assert type_options(iri, version=None) is guarded
    # Hooks built again alike (a URLconf imported again: new closures over
    # the same values) are the same hooks, in either order.
    _empty_registries(monkeypatch)
    register_type_options(iri, TypeOptions(checks=(_denying("x"),)), slug="guarded")
    register_type_options(
        iri, TypeOptions(checks=(_denying("x"),)), slug="guarded", version="r1"
    )
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri, TypeOptions(checks=(_denying("y"),)), slug="guarded", version="r2"
        )
    # Through the specs api() registers: a version's spec of the type that
    # drops its check is refused, and registers nothing.
    _empty_registries(monkeypatch)
    monkeypatch.setattr(services, "versioned", {})
    spec = registration.json_resource_type_spec(iri, "guarded", checks=(_deny,))
    register_type_options(iri, spec.options, slug="guarded")
    unguarded = dataclasses.replace(spec, options=TypeOptions())
    with pytest.raises(ImproperlyConfigured):
        unguarded.with_slug("shields").register(version="r1")
    assert services.versioned == {}
    # A computed type is each version's own (its compute, its documents).
    computed = "tests://Tally"
    register_type_options(computed, word_count_v1.options, slug="tallies")
    register_type_options(computed, word_count_v2.options, slug="tallies", version="r1")
    assert type_options(computed, version="r1") is word_count_v2.options
    assert type_options(computed, version=None) is word_count_v1.options


@pytest.mark.django_db
@pytest.mark.urls("tests.version_removed_computed_urls")
def test_a_version_never_answers_from_another_versions_registry(admin, caplog):
    from tests.version_removed_computed_urls import REMOVED_1

    for spec in REMOVED_1.scrud_declaration.types:
        spec.register(version="removed-1")
    served = admin.get("/removed-1/word-count/one-two/")
    assert served.status_code == 200, served.content
    assert served.json() == {"key": "one-two", "words": 2}
    # removed-2 removed the computed type: nothing of it answers there.
    for path in (
        "/removed-2/word-count/one-two/",
        "/removed-2/collections-json-schema/word-count/",
        "/removed-2/collections-json-ld/word-count/",
    ):
        assert admin.get(path).status_code == 404, path
    row = ResourceType.objects.get(type_uri=WORD_COUNT)
    with caplog.at_level(logging.WARNING, logger="scrud_django.core.types"):
        with serving_as("removed-2"):
            assert type_options(WORD_COUNT) == TypeOptions()
            assert type_options(WORD_COUNT).compute is None
            assert type_options_for_slug("word-count") == TypeOptions()
            with pytest.raises(LookupError):
                slug_for(WORD_COUNT)
            with pytest.raises(LookupError):
                served_slug(row)
            with pytest.raises(LookupError):
                route_name(row, "detail")
            with pytest.raises(LookupError):
                computed_answer(None, row, "one-two")
            with pytest.raises(Http404):
                registration.get_resource_type_for("word-count")
    warned = [r for r in caplog.records if r.name == "scrud_django.core.types"]
    assert warned, caplog.records
    assert all(WORD_COUNT in r.getMessage() for r in warned), warned
    assert all("'removed-2'" in r.getMessage() for r in warned), warned
    # removed-1 still answers with its own.
    with serving_as("removed-1"):
        assert type_options(WORD_COUNT) is word_count_v1.options
        assert served_slug(row) == "word-count"
        assert computed_answer(None, row, "a-b")[0] == {"key": "a-b", "words": 2}


def test_no_label_slug_lookup_never_answers_another_iri(monkeypatch):
    _empty_registries(monkeypatch)
    stored, other = "tests://Stored", "tests://Other"
    guarded = TypeOptions(checks=(_deny,))
    # A version registers the type Y under ``things``.
    register_type_options(stored, guarded, slug="things", version="r1")
    # Outside any version, no slug lookup reads it: ``things`` may be
    # another type's slug outside r1 (DRF's routes of the type X, here).
    assert type_options_for_slug("things", version=None) == TypeOptions()
    with pytest.raises(LookupError):
        slug_for(stored, version=None)
    drf_row = ResourceType(type_uri=other, slug="things")
    assert hook_leaf(drf_row, "things") is None
    # By IRI, a stored type's options are the same in every version (E016,
    # and the rule above): they answer.
    assert type_options(stored, version=None) is guarded
    # Inside a version: its registrations, then the unversioned ones, never
    # another version's.
    loose = TypeOptions(content_filter=True)
    register_type_options(other, loose, slug="loose")
    assert type_options_for_slug("loose", version="r2") is loose
    assert type_options(other, version="r2") is loose
    assert slug_for(other, version="r2") == "loose"
    assert type_options_for_slug("things", version="r2") == TypeOptions()
    with pytest.raises(LookupError):
        slug_for(stored, version="r2")
    # An unversioned slug the version registers for another IRI is that
    # IRI's in the version; the unversioned type has no slug there.
    register_type_options(stored, guarded, slug="loose", version="r2")
    assert type_options_for_slug("loose", version="r2") is guarded
    with pytest.raises(LookupError):
        slug_for(other, version="r2")
    with pytest.raises(LookupError):
        served_slug(ResourceType(type_uri=other, slug="loose"), version="r2")
    # An unversioned slug whose IRI the version serves under a slug of its
    # own is no slug of the version.
    register_type_options(stored, guarded, slug="guarded")
    assert type_options_for_slug("guarded", version="r1") == TypeOptions()
    assert type_options_for_slug("guarded", version="r3") is guarded


@pytest.mark.django_db
@VERSIONED
def test_a_slug_the_version_does_not_serve_is_not_found(admin, served, monkeypatch):
    # Whether or not an unversioned API registered the to-do lists in this
    # process (``tests.urls`` does), with the same hooks.
    monkeypatch.setattr(types, "_OPTIONS", dict(types._OPTIONS))
    monkeypatch.setattr(types, "_SLUG_IRIS", dict(types._SLUG_IRIS))
    monkeypatch.setattr(
        types, "_IRI_SLUGS", {iri: set(s) for iri, s in types._IRI_SLUGS.items()}
    )
    register_type_options(
        TODO_LIST_TYPE_URI, todo_lists_spec.options, slug="todo-lists"
    )
    for path in (
        "/v1/collections-json-schema/todo-lists/",
        "/x/v2/collections-json-schema/todo-items/",
        "/x/v2/collections-json-ld/todo-items/",
        # The built-in types are unversioned registrations: every version
        # serves them.
        "/x/v2/collections-json-schema/json-schema/",
    ):
        response = admin.get(path)
        assert response.status_code == 200, (path, response.content)
    # v2 serves the to-do lists as todo-items, never under v1's slug (the
    # row's).
    for path in (
        "/x/v2/collections-json-schema/todo-lists/",
        "/x/v2/collections-json-ld/todo-lists/",
        "/v1/collections-json-schema/todo-items/",
    ):
        assert admin.get(path).status_code == 404, path
    with serving_as("v2"):
        with pytest.raises(Http404):
            registration.get_resource_type_for("todo-lists")
        found = registration.get_resource_type_for("todo-items")
        assert found.type_uri == TODO_LIST_TYPE_URI
        assert found.slug == "todo-lists"
        assert registration.get_resource_type_for("json-schema").slug == "json-schema"
        assert type_options_for_slug("todo-lists") == TypeOptions()


@pytest.fixture
def governed(monkeypatch):
    """The governed-model registries as the test found them, without
    ``Post``, restored afterwards (`tests.test_versioned_workflow`)."""

    def without_post(registry):
        return {model: entry for model, entry in registry.items() if model is not Post}

    monkeypatch.setattr(transitions, "_GOVERNED", without_post(transitions._GOVERNED))
    monkeypatch.setattr(transitions, "_SERVED_BY", without_post(transitions._SERVED_BY))
    monkeypatch.setattr(transitions, "_CONFLICTS", {})
    monkeypatch.setattr(transitions, "_BUILT_BY", dict(transitions._BUILT_BY))


def _other_state(post):
    return {"state": post.state}


@pytest.mark.django_db
def test_rebuilding_a_label_forgets_what_it_no_longer_serves(monkeypatch, governed):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, dict(getattr(types, name)))
    monkeypatch.setattr(
        services, "versioned", {k: dict(v) for k, v in services.versioned.items()}
    )
    label = "rebuilt"
    # Another version governs posts with another state: the rebuilt
    # version's registration is a conflict (E017).
    transitions.govern(
        Post,
        POST,
        state_of=_other_state,
        contexts_for=lambda post: [post.rbac_context],
        version="rebuilt-other",
    )
    scrud_django.ninja.api(
        label=label,
        types=[folders_spec, tags_spec, word_count_v1],
        routers={"posts/": posts_v1},
        ui_types=False,
    )
    assert type_options(TAG, version=label) is tags_spec.options
    assert slug_for(WORD_COUNT, version=label) == "word-count"
    assert TAG in services.versioned[label]
    assert list(transitions._SERVED_BY[Post]) == ["rebuilt-other", label]
    assert list(transitions._CONFLICTS[Post]) == [label]
    # Built again (its URLconf imported again, changed): it serves folders
    # alone.
    scrud_django.ninja.api(label=label, types=[folders_spec], ui_types=False)
    keys = {
        name: [key for key in getattr(types, name) if key[0] == label]
        for name in ("_VERSIONED_OPTIONS", "_VERSIONED_IRI_SLUGS")
    }
    assert keys == {
        "_VERSIONED_OPTIONS": [(label, FOLDER)],
        "_VERSIONED_IRI_SLUGS": [(label, FOLDER)],
    }, keys
    assert [key for key in types._VERSIONED_SLUG_IRIS if key[0] == label] == [
        (label, "folders")
    ]
    assert TAG not in services.versioned[label]
    assert FOLDER in services.versioned[label]
    assert type_options_for_slug("tags", version=label) == TypeOptions()
    with pytest.raises(LookupError):
        slug_for(WORD_COUNT, version=label)
    # Its registration of posts is forgotten, and with it the conflict: the
    # other version's governs.
    assert list(transitions._SERVED_BY[Post]) == ["rebuilt-other"]
    assert Post not in transitions._CONFLICTS
    assert transitions._GOVERNED[Post].state_of is _other_state
    # Built again as it was first: it serves them again.
    scrud_django.ninja.api(
        label=label,
        types=[folders_spec, tags_spec, word_count_v1],
        routers={"posts/": posts_v1},
        ui_types=False,
    )
    assert type_options(TAG, version=label) is tags_spec.options
    assert list(transitions._SERVED_BY[Post]) == ["rebuilt-other", label]
    assert list(transitions._CONFLICTS[Post]) == [label]


class _Guard:
    """A check bound to a role: an object without an ``__eq__`` of its own,
    so one guard equals only itself."""

    def __init__(self, role):
        self.role = role

    def check(self, request, resource_type, body, context):
        return self.role == "admin"


@dataclasses.dataclass(frozen=True)
class _EqualGuard:
    """`_Guard` with value equality: two guards of one role are one."""

    role: str

    def check(self, request, resource_type, body, context):
        return self.role == "admin"


def test_a_bound_hooks_object_counts(monkeypatch):
    iri = "tests://Bound"
    # Bound methods proxy their function's name, code and closure: their
    # objects are compared too, so a version cannot weaken the check by
    # binding it to another object.
    _empty_registries(monkeypatch)
    register_type_options(
        iri, TypeOptions(checks=(_Guard("admin").check,)), slug="bound"
    )
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri,
            TypeOptions(checks=(_Guard("anyone").check,)),
            slug="bound",
            version="r1",
        )
    # Nor an equal-looking one of another object without value equality.
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri,
            TypeOptions(checks=(_Guard("admin").check,)),
            slug="bound",
            version="r1",
        )
    assert types._VERSIONED_OPTIONS == {}
    # The same object's method (a new bound method each access) is the same
    # hook; so is an equal object's.
    _empty_registries(monkeypatch)
    guard = _Guard("admin")
    register_type_options(iri, TypeOptions(checks=(guard.check,)), slug="bound")
    register_type_options(
        iri, TypeOptions(checks=(guard.check,)), slug="bound", version="r1"
    )
    _empty_registries(monkeypatch)
    register_type_options(
        iri, TypeOptions(checks=(_EqualGuard("admin").check,)), slug="bound"
    )
    register_type_options(
        iri,
        TypeOptions(checks=(_EqualGuard("admin").check,)),
        slug="bound",
        version="r1",
    )
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri,
            TypeOptions(checks=(_EqualGuard("anyone").check,)),
            slug="bound",
            version="r2",
        )
    # E016 compares versions' bound hooks by their object too.
    admin_spec = registration.json_resource_type_spec(
        iri, "bound", checks=(_Guard("admin").check,)
    )
    anyone_spec = registration.json_resource_type_spec(
        iri, "bound", checks=(_Guard("anyone").check,)
    )
    assert "options" in registration.representation_differences(admin_spec, anyone_spec)
    # A hook with no code of its own (a partial, a callable object) is one
    # only with itself.
    _empty_registries(monkeypatch)
    register_type_options(
        iri, TypeOptions(checks=(functools.partial(_deny),)), slug="bound"
    )
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri,
            TypeOptions(checks=(functools.partial(_deny),)),
            slug="bound",
            version="r1",
        )
    # A closure over a mutable object is compared by its value when it
    # registers: accepted while equal (it may diverge later).
    _empty_registries(monkeypatch)
    register_type_options(iri, TypeOptions(checks=(_denying(["admin"]),)), slug="bound")
    register_type_options(
        iri, TypeOptions(checks=(_denying(["admin"]),)), slug="bound", version="r1"
    )


@pytest.mark.django_db
def test_inside_a_version_an_unversioned_slug_resolves_by_iri(monkeypatch):
    _empty_registries(monkeypatch)
    monkeypatch.setattr(types, "_TYPE_SLUGS", set())
    monkeypatch.setattr(services, "services", {})
    monkeypatch.setattr(services, "versioned", {})
    first, unversioned = "tests://SlugFirst", "tests://SlugUnversioned"
    # A version stores its type's row with the slug ``things`` first; then
    # an unversioned API serves another type as ``things``: two rows of the
    # slug, the version's the older.
    registration.json_resource_type_spec(first, "things").register(version="pv1")
    registration.json_resource_type_spec(unversioned, "things").register()
    assert ResourceType.objects.filter(slug="things").count() == 2
    with serving_as("pv1"):
        assert registration.get_resource_type_for("things").type_uri == first
    # Another version reads the unversioned slug by its type's IRI, never
    # the older row of the slug.
    with serving_as("pv2"):
        found = registration.get_resource_type_for("things")
        assert found.type_uri == unversioned
        found = registration.get_resource_type_for("things", using="default")
        assert found.type_uri == unversioned


def test_e016_compares_hook_code():
    iri = "tests://Lambdas"
    # Two lambdas of one scope share a name and close over nothing: only
    # their code tells the weaker check from the other.
    denying = registration.json_resource_type_spec(
        iri, "lambdas", checks=(lambda r, t, b, c: False,)
    )
    allowing = registration.json_resource_type_spec(
        iri, "lambdas", checks=(lambda r, t, b, c: True,)
    )
    assert registration.representation_differences(denying, allowing) == ["options"]
    (problem,) = representation_conflicts({"a": [denying], "b": [allowing]})
    assert iri in problem and "options" in problem, problem
    # As the cross-registration rule does.
    assert not types._same_hook_code(
        denying.options.checks[0], allowing.options.checks[0]
    )
    # The same spec, under another slug, is one representation.
    assert (
        representation_conflicts({"a": [denying], "b": [denying.with_slug("x")]}) == []
    )


def _making(role):
    def check(request, resource_type, body, context, *, want=role):
        return role == "admin"

    return check


def test_a_descriptor_hook_compares_its_functions_state():
    # A raw staticmethod or classmethod proxies its function's name, not its
    # closure or defaults.
    assert not types._same_hook_values(
        staticmethod(_making("admin")), staticmethod(_making(None))
    )
    assert not types._same_hook_code(
        classmethod(_making("admin")), classmethod(_making(None))
    )
    assert types._same_hook_code(
        staticmethod(_making("admin")), staticmethod(_making("admin"))
    )
    # Not one hook with the bare function, or the other descriptor type.
    assert not types._same_hook_values(staticmethod(_making("admin")), _making("admin"))
    assert not types._same_hook_values(
        staticmethod(_making("admin")), classmethod(_making("admin"))
    )
