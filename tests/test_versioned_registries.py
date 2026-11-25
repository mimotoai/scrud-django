"""What depends on a type's representation is registered per API version
(`tests.versioned_urls`): its hooks (`scrud_django.core.types.type_options`,
a computed type's ``compute`` included), its slug and route names
(`slug_for`, `route_name`) and the service catalog. One IRI is served by
several versions, even under different slugs (v1's ``todo-lists`` is v2's
``todo-items``), while its ``ResourceType`` row keeps the first slug it was
registered with. A versioned registration leaves the unversioned registries
untouched. A stored type served by several versions with different specs
is ``scrud_django.E016``."""

import dataclasses
import importlib
import logging

import pytest
from django.contrib.auth.models import User
from django.core import checks
from django.db import OperationalError, connections

from scrud_django import registration, services
from scrud_django.checks import check_stored_type_versions
from scrud_django.core import types
from scrud_django.core.computed import computed_answer
from scrud_django.core.types import (
    TypeOptions,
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

from .resource_types import TODO_LIST_TYPE_URI
from .versioned import (
    FOLDER,
    WORD_COUNT,
    folders_spec,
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
    # Each version's options, by IRI and by slug; the first version's
    # outside any version.
    v1_compute = type_options(WORD_COUNT, version="v1").compute
    v2_compute = type_options(WORD_COUNT, version="v2").compute
    assert v1_compute is not v2_compute
    assert type_options_for_slug("word-count", version="v2").compute is v2_compute
    with serving_as("v2"):
        assert type_options(WORD_COUNT).compute is v2_compute
    assert type_options(WORD_COUNT, version=None).compute is v1_compute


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
    # A version without the slug or IRI, or none: the first version's.
    assert type_options(iri, version="r3") is first
    assert type_options(iri, version=None) is first
    assert type_options_for_slug("items", version=None) is second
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
    # Registered unversioned too: outside a version, the unversioned
    # options answer.
    unversioned = TypeOptions()
    register_type_options(iri, unversioned, slug="things")
    assert type_options(iri, version=None) is unversioned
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
