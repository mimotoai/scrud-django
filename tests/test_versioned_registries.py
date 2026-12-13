"""What depends on a type's representation is registered per API version
(`tests.versioned_urls`): its hooks (`scrud_django.core.types.type_options`,
a computed type's ``compute`` included), its slug and route names
(`slug_for`, `route_name`) and the service catalog. One IRI is served by
several versions, even under different slugs (v1's ``todo-lists`` is v2's
``todo-items``), while its ``ResourceType`` row keeps the first slug it was
registered with. A versioned registration leaves the unversioned registries
untouched. A stored type has one representation in the process: a spec
differing from the first registered for its IRI (unversioned, by a
version, or by a label declared again) is ``ImproperlyConfigured``, as is
one IRI registered both as a stored and as a computed type, whoever
registers them, and ``scrud_django.E016`` reports versions built with that
check bypassed. Inside a version, a
lookup reads that version's registrations, then the unversioned ones,
never another version's, and never answers with no hooks. A label's
declaration is fixed for the process: declared again otherwise (a second
URLconf, `tests.version_declared_urls`), it is refused; declared again
alike, nothing of it is forgotten; a test redeclares one only after its
reset (`scrud_django.ninja.api._reset_version`)."""

import array
import collections
import collections.abc
import contextvars
import copy
import dataclasses
import datetime
import decimal
import functools
import importlib
import io
import logging
import sys
import types as types_module

import pytest
from django.contrib.auth.models import User
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections
from django.http import Http404
from django.test import override_settings
from django.utils.functional import SimpleLazyObject, empty
from scoped_rbac import semantic

import scrud_django.ninja
from scrud_django import registration, services
from scrud_django.checks import check_stored_type_versions
from scrud_django.core import documents, transitions, types
from scrud_django.core.computed import computed_answer
from scrud_django.core.types import (
    TypeOptions,
    _same_hook_values,
    _same_value,
    hook_leaf,
    register_type_options,
    route_name,
    served_slug,
    slug_for,
    type_options,
    type_options_for_slug,
)
from scrud_django.core.versions import (
    ApiVersion,
    register_version,
    serving_as,
    version_for_namespace,
    versions,
)
from scrud_django.families import (
    MY_WORK_TYPE_URI,
    TYPE_DEFINITION_TYPE_URI,
    TYPE_FAMILY_TYPE_URI,
)
from scrud_django.models import Resource, ResourceType
from scrud_django.ninja.api import _reset_version
from scrud_django.ninja.versions import ApiContext, representation_conflicts
from scrud_django.outbox.policies import ACTION_POLICY_TYPE_URI

from .fixtures import user_with
from .models import Post
from .resource_types import TODO_LIST_TYPE_URI
from .versioned import (
    FOLDER,
    POST,
    TAG,
    WORD_COUNT,
    computed_folders,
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
            spec.register(label=api.scrud_version.label)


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
    v1_compute = type_options(WORD_COUNT, label="v1").compute
    v2_compute = type_options(WORD_COUNT, label="v2").compute
    assert v1_compute is not v2_compute
    assert type_options_for_slug("word-count", label="v2").compute is v2_compute
    with serving_as("v2"):
        assert type_options(WORD_COUNT).compute is v2_compute
    assert type_options(WORD_COUNT, label=None).compute is None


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
    assert slug_for(TODO_LIST_TYPE_URI, label="v1") == "todo-lists"
    assert slug_for(TODO_LIST_TYPE_URI, label="v2") == "todo-items"
    assert type_options_for_slug("todo-items", label="v2") is (todo_lists_spec.options)


@pytest.mark.django_db
def test_options_slugs_and_route_names_answer_per_version(monkeypatch):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, {})
    monkeypatch.setattr(types, "_OPTIONS", {})
    monkeypatch.setattr(types, "_SLUG_IRIS", {})
    monkeypatch.setattr(types, "_IRI_SLUGS", {})
    first = TypeOptions(content_filter=True)
    second = TypeOptions(methods={"GET"})
    iri = "tests://Versioned"
    register_type_options(iri, first, slug="things", label="r1")
    register_type_options(iri, second, slug="items", label="r2")
    assert type_options(iri, label="r1") is first
    assert type_options(iri, label="r2") is second
    assert type_options_for_slug("things", label="r1") is first
    assert type_options_for_slug("items", label="r2") is second
    # A version without the IRI or the slug: never another version's, and
    # never no hooks for the IRI (a LookupError; its routing 404s first).
    with pytest.raises(LookupError):
        type_options(iri, label="r3")
    assert type_options_for_slug("items", label="r1") == TypeOptions()
    # Outside any version, a stored type's by its IRI (its versions agree,
    # E016); a slug is never read in a version, where it may name another
    # IRI in each.
    assert type_options(iri, label=None) is first
    assert type_options_for_slug("items", label=None) == TypeOptions()
    assert type_options_for_slug("nothing", label="r1") == TypeOptions()
    # The serving version's, by default.
    with serving_as("r2"):
        assert type_options(iri) is second
        assert slug_for(iri) == "items"
    assert slug_for(iri, label="r1") == "things"
    row = ResourceType(type_uri=iri, slug="things")
    assert route_name(row, "detail", label="r2") == "items-detail"
    assert route_name(row, "list", label="r1") == "things-list"
    # Outside any version, a row's route is named by its own slug, as before.
    assert route_name(row, "detail", label=None) == "things-detail"
    with pytest.raises(ValueError, match="kind"):
        route_name(row, "item", label="r1")
    # The unversioned registries hold none of it.
    assert types._OPTIONS == types._SLUG_IRIS == types._IRI_SLUGS == {}
    # Registered unversioned too with other hooks than the versions': a
    # stored type's hooks are the same wherever it is served.
    with pytest.raises(ImproperlyConfigured, match="r1"):
        register_type_options(iri, TypeOptions(), slug="things")
    assert types._OPTIONS == types._SLUG_IRIS == types._IRI_SLUGS == {}
    assert type_options(iri, label="r2") is second


def test_a_computed_type_under_another_slug_computes_with_its_version(monkeypatch):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, {})
    register_type_options(
        WORD_COUNT, word_count_v1.options, slug="word-count", label="r1"
    )
    register_type_options(WORD_COUNT, word_count_v2.options, slug="tallies", label="r2")
    # One row, with the first registration's slug.
    row = ResourceType(type_uri=WORD_COUNT, slug="word-count")
    with serving_as("r2"):
        assert served_slug(row) == "tallies"
        content, _ = computed_answer(None, row, "a-b")
    assert content == {"key": "a-b", "word_count": 2, "characters": 2}
    with serving_as("r1"):
        content, _ = computed_answer(None, row, "a-b")
    assert content == {"key": "a-b", "words": 2}
    assert served_slug(row, label=None) == "word-count"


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
        assert spec.register(urls_func=lambda s: [s], label="r1") == [first]
        assert renamed.register(urls_func=lambda s: [s], label="r2") == [later]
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
    spec.register(label="r1")
    spec.with_slug("second-slug").register(label="r2")
    assert ResourceType.objects.get(type_uri=iri).slug == "first-slug"


@pytest.mark.django_db
def test_a_service_is_added_to_its_version_alone(monkeypatch):
    monkeypatch.setattr(services, "versioned", {})
    services.add_service(
        "tests://Elsewhere", lambda request=None: "/r1/elsewhere/", label="r1"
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


def _forget_drift():
    """`tests.version_drift_urls` and its versions forgotten, so that it is
    imported, and its versions built, afresh."""
    for label in ("drift-a", "drift-b"):
        _reset_version(label)
    sys.modules.pop("tests.version_drift_urls", None)


@pytest.mark.django_db
def test_versions_whose_stored_spec_drifts_are_refused_when_registered():
    # The registration refuses the drifting version (`TypeSpec.register`,
    # ``api()``) before E016 could see it: drift-b's first build declares
    # nothing.
    _forget_drift()
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            importlib.import_module("tests.version_drift_urls")
        message = str(raised.value)
        assert FOLDER in message and "'drift-b'" in message, message
        assert "options" in message, message
        assert "drift-b" not in versions()
    finally:
        _forget_drift()


@pytest.mark.django_db
@pytest.mark.urls("tests.version_drift_urls")
def test_a_stored_type_whose_spec_drifts_between_versions_is_an_error(monkeypatch):
    # The registration refuses these versions (above); E016 still reports
    # versions served so, as they would be were the registration's check
    # bypassed.
    _forget_drift()
    monkeypatch.setattr(
        registration, "_refuse_other_representation", lambda spec, label: None
    )
    try:
        errors = check_stored_type_versions(None)
        assert [e.id for e in errors] == ["scrud_django.E016"], errors
        (error,) = errors
        assert error.is_serious(), error
        assert FOLDER in error.msg, error.msg
        assert "'drift-a'" in error.msg and "'drift-b'" in error.msg, error.msg
        assert "options" in error.msg, error.msg
        ran = checks.run_checks(tags=[checks.Tags.urls])
        assert "scrud_django.E016" in {message.id for message in ran}, ran
    finally:
        _forget_drift()


def test_a_type_served_stored_by_one_version_and_computed_by_another_is_a_conflict():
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


def _forget_kind_change():
    """`tests.version_kind_change_urls` and its versions forgotten, so that
    it is imported, and its versions built, afresh."""
    for label in ("kind-stored", "kind-computed"):
        _reset_version(label)
    sys.modules.pop("tests.version_kind_change_urls", None)


@pytest.mark.django_db
def test_a_stored_type_replaced_by_a_computed_type_is_refused_when_registered():
    _forget_kind_change()
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            importlib.import_module("tests.version_kind_change_urls")
        message = str(raised.value)
        assert FOLDER in message and "'kind-computed'" in message, message
        assert "stored" in message and "computed" in message, message
        assert "kind-computed" not in versions()
    finally:
        _forget_kind_change()


@pytest.mark.django_db
@pytest.mark.urls("tests.version_kind_change_urls")
def test_a_stored_type_replaced_by_a_computed_type_is_an_error(monkeypatch):
    # The registration refuses these versions (above); E016 still reports
    # versions served so, as they would be were the registration's check
    # bypassed.
    _forget_kind_change()
    monkeypatch.setattr(
        registration, "_refuse_other_representation", lambda spec, label: None
    )
    try:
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
    finally:
        _forget_kind_change()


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
    and the stored types' representations (`registration._REPRESENTATIONS`,
    with the router factories' document claims, `_ROUTER_DOCUMENTS`)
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
    monkeypatch.setattr(registration, "_REPRESENTATIONS", {})
    monkeypatch.setattr(registration, "_ROUTER_DOCUMENTS", set())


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
            register_type_options(iri, TypeOptions(), slug=slug, label="r1")
        assert iri in str(raised.value) and "'r1'" in str(raised.value)
        assert "'guarded'" in str(raised.value), raised.value
    # Nor with another check in its place.
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri, TypeOptions(checks=(_allow,)), slug="guarded", label="r1"
        )
    assert types._VERSIONED_OPTIONS == types._VERSIONED_SLUG_IRIS == {}
    assert type_options(iri, label="r1") is guarded
    # The same hooks, under the version's own slug, are its to serve.
    register_type_options(iri, guarded, slug="shields", label="r1")
    assert type_options(iri, label="r1") is guarded
    # The version first, then an unversioned registration without its
    # check.
    _empty_registries(monkeypatch)
    register_type_options(iri, guarded, slug="shields", label="r1")
    for slug in ("guarded", "shields"):
        with pytest.raises(ImproperlyConfigured) as raised:
            register_type_options(iri, TypeOptions(), slug=slug)
        assert iri in str(raised.value) and "'r1'" in str(raised.value)
    assert types._OPTIONS == types._SLUG_IRIS == types._IRI_SLUGS == {}
    register_type_options(iri, guarded, slug="guarded")
    assert type_options(iri, label=None) is guarded
    # Hooks built again alike (a URLconf imported again: new closures over
    # the same values) are the same hooks, in either order.
    _empty_registries(monkeypatch)
    register_type_options(iri, TypeOptions(checks=(_denying("x"),)), slug="guarded")
    register_type_options(
        iri, TypeOptions(checks=(_denying("x"),)), slug="guarded", label="r1"
    )
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri, TypeOptions(checks=(_denying("y"),)), slug="guarded", label="r2"
        )
    # Through the specs api() registers: a version's spec of the type that
    # drops its check is refused, and registers nothing.
    _empty_registries(monkeypatch)
    monkeypatch.setattr(services, "versioned", {})
    spec = registration.json_resource_type_spec(iri, "guarded", checks=(_deny,))
    register_type_options(iri, spec.options, slug="guarded")
    unguarded = dataclasses.replace(spec, options=TypeOptions())
    with pytest.raises(ImproperlyConfigured):
        unguarded.with_slug("shields").register(label="r1")
    assert services.versioned == {}
    # A computed type is each version's own (its compute, its documents).
    computed = "tests://Tally"
    register_type_options(computed, word_count_v1.options, slug="tallies")
    register_type_options(computed, word_count_v2.options, slug="tallies", label="r1")
    assert type_options(computed, label="r1") is word_count_v2.options
    assert type_options(computed, label=None) is word_count_v1.options


@pytest.mark.django_db
@pytest.mark.urls("tests.version_removed_computed_urls")
def test_a_version_never_answers_from_another_versions_registry(admin):
    from tests.version_removed_computed_urls import REMOVED_1

    for spec in REMOVED_1.scrud_declaration.types:
        spec.register(label="removed-1")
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
    with serving_as("removed-2"):
        # Its hooks are removed-2's to answer, which has none: never
        # removed-1's compute, never no hooks.
        with pytest.raises(LookupError) as raised:
            type_options(WORD_COUNT)
        assert WORD_COUNT in str(raised.value), raised.value
        assert "'removed-2'" in str(raised.value), raised.value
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
    # removed-1 still answers with its own.
    with serving_as("removed-1"):
        assert type_options(WORD_COUNT) is word_count_v1.options
        assert served_slug(row) == "word-count"
        assert computed_answer(None, row, "a-b")[0] == {"key": "a-b", "words": 2}


@pytest.mark.django_db
def test_no_label_slug_lookup_never_answers_another_iri(monkeypatch):
    _empty_registries(monkeypatch)
    stored, other = "tests://Stored", "tests://Other"
    guarded = TypeOptions(checks=(_deny,))
    # A version registers the type Y under ``things``.
    register_type_options(stored, guarded, slug="things", label="r1")
    # Outside any version, no slug lookup reads it: ``things`` may be
    # another type's slug outside r1 (DRF's routes of the type X, here).
    assert type_options_for_slug("things", label=None) == TypeOptions()
    with pytest.raises(LookupError):
        slug_for(stored, label=None)
    drf_row = ResourceType(type_uri=other, slug="things")
    assert hook_leaf(drf_row, "things") is None
    # By IRI, a stored type's options are the same in every version (E016,
    # and the rule above): they answer.
    assert type_options(stored, label=None) is guarded
    # Inside a version: its registrations, then the unversioned ones, never
    # another version's.
    loose = TypeOptions(content_filter=True)
    register_type_options(other, loose, slug="loose")
    assert type_options_for_slug("loose", label="r2") is loose
    assert type_options(other, label="r2") is loose
    assert slug_for(other, label="r2") == "loose"
    assert type_options_for_slug("things", label="r2") == TypeOptions()
    with pytest.raises(LookupError):
        slug_for(stored, label="r2")
    # An unversioned slug the version registers for another IRI is that
    # IRI's in the version; the unversioned type has no slug there.
    register_type_options(stored, guarded, slug="loose", label="r2")
    assert type_options_for_slug("loose", label="r2") is guarded
    with pytest.raises(LookupError):
        slug_for(other, label="r2")
    with pytest.raises(LookupError):
        served_slug(ResourceType(type_uri=other, slug="loose"), label="r2")
    # An unversioned slug whose IRI the version serves under a slug of its
    # own is no slug of the version.
    register_type_options(stored, guarded, slug="guarded")
    assert type_options_for_slug("guarded", label="r1") == TypeOptions()
    assert type_options_for_slug("guarded", label="r3") is guarded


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


def _other_state(post):
    return {"state": post.state}


@pytest.mark.django_db
def test_a_label_is_declared_once_until_reset(monkeypatch, governed):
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
        label="rebuilt-other",
    )

    def build_first():
        scrud_django.ninja.api(
            label=label,
            types=[folders_spec, tags_spec, word_count_v1],
            routers={"posts/": posts_v1},
            ui_types=False,
        )

    def serves_first():
        assert type_options(TAG, label=label) is tags_spec.options
        assert slug_for(WORD_COUNT, label=label) == "word-count"
        assert TAG in services.versioned[label]
        assert list(transitions._SERVED_BY[Post]) == ["rebuilt-other", label]
        assert list(transitions._CONFLICTS[Post]) == [label]

    try:
        build_first()
        serves_first()
        # Built again otherwise (a second URLconf serving folders alone):
        # refused before anything is registered, naming what it drops; the
        # first build's routes keep their types, hooks and governed models.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(label=label, types=[folders_spec], ui_types=False)
        message = str(raised.value)
        for removed in ("'tags'", TAG, "'word-count'", WORD_COUNT, "posts/"):
            assert removed in message, (removed, message)
        serves_first()
        # Built again alike (its URLconf imported again): allowed, nothing
        # forgotten.
        build_first()
        serves_first()
        # A test's reset forgets the label: what it served, its catalog
        # entries and its governed models (the other version's governs).
        _reset_version(label)
        assert label not in versions()
        assert [
            key
            for name in (
                "_VERSIONED_OPTIONS",
                "_VERSIONED_SLUG_IRIS",
                "_VERSIONED_IRI_SLUGS",
            )
            for key in getattr(types, name)
            if key[0] == label
        ] == []
        assert label not in services.versioned
        assert list(transitions._SERVED_BY[Post]) == ["rebuilt-other"]
        assert Post not in transitions._CONFLICTS
        assert transitions._GOVERNED[Post].state_of is _other_state
        # Declared afresh, it serves folders alone.
        scrud_django.ninja.api(label=label, types=[folders_spec], ui_types=False)
        keys = {
            name: [key for key in getattr(types, name) if key[0] == label]
            for name in ("_VERSIONED_OPTIONS", "_VERSIONED_IRI_SLUGS")
        }
        # The built-in TypeFamily and TypeDefinition types, and the
        # computed my-work type, are served by every api(), with their
        # hooks, beside the types declared.
        family = (label, TYPE_FAMILY_TYPE_URI)
        definition = (label, TYPE_DEFINITION_TYPE_URI)
        my_work = (label, MY_WORK_TYPE_URI)
        for name, found in keys.items():
            assert family in found, name
            assert definition in found, name
            assert my_work in found, name
        # And ActionPolicy, where the outbox app is installed (it is, in the
        # test settings): served by every api() unless action_policies=False.
        action_policy = (label, ACTION_POLICY_TYPE_URI)
        for name, found in keys.items():
            assert action_policy in found, name
        built_in = (family, definition, my_work, action_policy)
        keys = {
            name: [k for k in found if k not in built_in]
            for name, found in keys.items()
        }
        assert keys == {
            "_VERSIONED_OPTIONS": [(label, FOLDER)],
            "_VERSIONED_IRI_SLUGS": [(label, FOLDER)],
        }, keys
        slugs = [key for key in types._VERSIONED_SLUG_IRIS if key[0] == label]
        assert (label, "type-families") in slugs
        assert (label, "type-definitions") in slugs
        assert (label, "my-work") in slugs
        assert [
            key
            for key in slugs
            if key[1]
            not in (
                "type-families",
                "type-definitions",
                "my-work",
                "action-policies",
            )
        ] == [(label, "folders")]
        assert TAG not in services.versioned[label]
        assert FOLDER in services.versioned[label]
        assert type_options_for_slug("tags", label=label) == TypeOptions()
        with pytest.raises(LookupError):
            slug_for(WORD_COUNT, label=label)
        with pytest.raises(LookupError):
            type_options(TAG, label=label)
        assert list(transitions._SERVED_BY[Post]) == ["rebuilt-other"]
        # Reset and declared as it was first: it serves them again.
        _reset_version(label)
        build_first()
        serves_first()
    finally:
        _reset_version(label)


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
            label="r1",
        )
    # Nor an equal-looking one of another object without value equality.
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri,
            TypeOptions(checks=(_Guard("admin").check,)),
            slug="bound",
            label="r1",
        )
    assert types._VERSIONED_OPTIONS == {}
    # The same object's method (a new bound method each access) is the same
    # hook; so is an equal object's.
    _empty_registries(monkeypatch)
    guard = _Guard("admin")
    register_type_options(iri, TypeOptions(checks=(guard.check,)), slug="bound")
    register_type_options(
        iri, TypeOptions(checks=(guard.check,)), slug="bound", label="r1"
    )
    _empty_registries(monkeypatch)
    register_type_options(
        iri, TypeOptions(checks=(_EqualGuard("admin").check,)), slug="bound"
    )
    register_type_options(
        iri,
        TypeOptions(checks=(_EqualGuard("admin").check,)),
        slug="bound",
        label="r1",
    )
    with pytest.raises(ImproperlyConfigured):
        register_type_options(
            iri,
            TypeOptions(checks=(_EqualGuard("anyone").check,)),
            slug="bound",
            label="r2",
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
            label="r1",
        )
    # A closure over a mutable object is compared by its value when it
    # registers: accepted while equal (it may diverge later).
    _empty_registries(monkeypatch)
    register_type_options(iri, TypeOptions(checks=(_denying(["admin"]),)), slug="bound")
    register_type_options(
        iri, TypeOptions(checks=(_denying(["admin"]),)), slug="bound", label="r1"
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
    registration.json_resource_type_spec(first, "things").register(label="pv1")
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


def _declared(label="declared"):
    """`tests.version_declared_urls` loaded, its types registered in the
    test's transaction (an earlier test may have imported it, and its rows
    been rolled back), and its version's registrations of them."""
    from tests import version_declared_urls

    for spec in version_declared_urls.DECLARED.scrud_declaration.types:
        spec.register(label=label)
    return version_declared_urls


def _guarded_writer():
    """A user (no superuser) granted every method on the guarded type in
    the default context: only the type's check refuses."""
    from tests.version_declared_urls import GUARDED

    grants = {m: [GUARDED] for m in ("http.POST", "http.PUT", "http.DELETE")}
    return user_with(({**grants, "http.GET": [GUARDED, f"{GUARDED}/list"]}, ""))


def _guarded_refused(client, base):
    """A guarded resource is created through `base` (its check allows a
    POST), and its PUT and DELETE are refused (403), as it stays."""
    created = client.post(
        f"{base}declared-guarded/", {"name": "x"}, content_type="application/json"
    )
    assert created.status_code == 201, created.content
    item = created["Location"]
    put = client.put(
        item,
        {"name": "y"},
        content_type="application/json",
        headers={"if-match": created["ETag"]},
    )
    assert put.status_code == 403, put.content
    deleted = client.delete(item, headers={"if-match": created["ETag"]})
    assert deleted.status_code == 403, deleted.content


@pytest.mark.django_db
def test_a_label_declared_again_differently_is_refused(client):
    module = _declared()
    from tests.version_declared_urls import GUARDED, guarded_spec

    client.force_login(_guarded_writer())
    with override_settings(ROOT_URLCONF="tests.version_declared_urls"):
        _guarded_refused(client, "/declared/")
    options = types._VERSIONED_OPTIONS.copy()
    slugs = types._VERSIONED_SLUG_IRIS.copy()
    catalog = dict(services.versioned["declared"])
    # A second URLconf declares the label without the guarded type: the
    # first still routes it, so its hooks must stay. Refused at once,
    # before anything is registered.
    with pytest.raises(ImproperlyConfigured) as raised:
        importlib.import_module("tests.version_declared_smaller_urls")
    assert "tests.version_declared_smaller_urls" not in sys.modules
    message = str(raised.value)
    assert "'declared'" in message, message
    assert "declared-guarded" in message and GUARDED in message, message
    assert types._VERSIONED_OPTIONS == options
    assert types._VERSIONED_SLUG_IRIS == slugs
    assert services.versioned["declared"] == catalog
    assert type_options(GUARDED, label="declared") is guarded_spec.options
    assert slug_for(GUARDED, label="declared") == "declared-guarded"
    # The first URLconf's routes keep their check.
    with override_settings(ROOT_URLCONF="tests.version_declared_urls"):
        _guarded_refused(client, "/declared/")
    assert module.DECLARED.scrud_version.label == "declared"


@pytest.mark.django_db
def test_a_label_declared_again_alike_changes_nothing(client, monkeypatch):
    from tests.version_declared_urls import GUARDED, guarded_spec

    _declared()
    label = "declared"
    sys.modules.pop("tests.version_declared_again_urls", None)
    options = types._VERSIONED_OPTIONS[(label, GUARDED)]
    slugs = {k: v for k, v in types._VERSIONED_SLUG_IRIS.items() if k[0] == label}
    docs = documents.documents_for(label, WORD_COUNT)
    assert docs is not None
    catalog = dict(services.versioned[label])
    # Nothing of the version is forgotten at any moment of the second
    # build: each of its registrations finds the others in place.
    seen = []
    register = types._register_versioned

    def watching(type_iri, options, *, slug, label):
        if label == "declared":
            seen.append(
                (
                    types._VERSIONED_OPTIONS.get((label, GUARDED)),
                    documents.documents_for(label, WORD_COUNT),
                    GUARDED in services.versioned.get(label, {}),
                )
            )
        return register(type_iri, options, slug=slug, label=label)

    monkeypatch.setattr(types, "_register_versioned", watching)
    try:
        importlib.import_module("tests.version_declared_again_urls")
    finally:
        sys.modules.pop("tests.version_declared_again_urls", None)
    assert seen, "the second build registered nothing"
    assert all(found is guarded_spec.options for found, _, _ in seen), seen
    assert all(found is not None for _, found, _ in seen), seen
    assert all(present for _, _, present in seen), seen
    assert types._VERSIONED_OPTIONS[(label, GUARDED)] is options
    assert {
        k: v for k, v in types._VERSIONED_SLUG_IRIS.items() if k[0] == label
    } == slugs
    assert documents.documents_for(label, WORD_COUNT) == docs
    assert services.versioned[label].keys() == catalog.keys()
    # Both URLconfs serve the guarded type with its check.
    client.force_login(_guarded_writer())
    for urlconf, base in (
        ("tests.version_declared_urls", "/declared/"),
        ("tests.version_declared_again_urls", "/again/"),
    ):
        with override_settings(ROOT_URLCONF=urlconf):
            _guarded_refused(client, base)


@pytest.mark.django_db
def test_a_version_has_no_fallback_to_no_hooks(monkeypatch):
    _empty_registries(monkeypatch)
    iri = "tests://Unregistered"
    # Inside a version, a type neither it nor an unversioned API registered
    # has no hooks to answer with: a LookupError, never TypeOptions().
    with pytest.raises(LookupError) as raised:
        type_options(iri, label="r1")
    assert iri in str(raised.value) and "'r1'" in str(raised.value)
    with serving_as("r1"):
        with pytest.raises(LookupError):
            type_options(iri)
    # A built-in type has none: it answers TypeOptions().
    built_in = registration.built_in_type_specs()[0].resource_type_uri
    assert type_options(built_in, label="r1") == TypeOptions()
    # Outside any version, as before.
    assert type_options(iri, label=None) == TypeOptions()


def test_a_version_cannot_claim_the_default_namespace():
    with pytest.raises(ImproperlyConfigured) as raised:
        scrud_django.ninja.api(
            types=[], ui_types=False, label="v9", urls_namespace="scrud"
        )
    assert "'scrud'" in str(raised.value) and "'v9'" in str(raised.value)
    assert "v9" not in versions()
    assert version_for_namespace("scrud") is None
    with pytest.raises(ImproperlyConfigured):
        register_version(ApiVersion(label="v9", urls_namespace="scrud"))
    assert "v9" not in versions()


def test_outside_a_version_the_unversioned_options_win(monkeypatch):
    iri = "tests://Both"
    # Equal hooks (the same by value), distinct options objects: the
    # unversioned registration's answer outside any version, in either
    # order.
    for unversioned_first in (True, False):
        _empty_registries(monkeypatch)
        unversioned = TypeOptions(checks=(_denying("x"),))
        versioned = TypeOptions(checks=(_denying("x"),))
        assert unversioned is not versioned
        if unversioned_first:
            register_type_options(iri, unversioned, slug="both")
        register_type_options(iri, versioned, slug="both", label="r1")
        if not unversioned_first:
            register_type_options(iri, unversioned, slug="both")
        assert type_options(iri, label=None) is unversioned
        assert type_options(iri, label="r1") is versioned


def test_a_version_registering_a_type_again_keeps_its_hooks(monkeypatch):
    _empty_registries(monkeypatch)
    iri = "tests://Again"
    guarded = TypeOptions(checks=(_denying("x"),))
    register_type_options(iri, guarded, slug="again", label="r1")
    # Again alike (a URLconf imported again): the same hooks.
    register_type_options(
        iri, TypeOptions(checks=(_denying("x"),)), slug="again", label="r1"
    )
    # With other hooks: they would apply to every route of the version
    # already serving the type.
    for weaker in (TypeOptions(), TypeOptions(checks=(_denying("y"),))):
        with pytest.raises(ImproperlyConfigured) as raised:
            register_type_options(iri, weaker, slug="again", label="r1")
        assert iri in str(raised.value) and "'r1'" in str(raised.value)
    assert type_options(iri, label="r1").checks[0].__closure__[0].cell_contents == "x"


@pytest.mark.django_db
def test_one_build_of_a_label_at_a_time():
    import threading

    import ninja

    from scrud_django.ninja import versions as ninja_versions

    label = "one-build"
    held = []

    def probe(ctx):
        # Mid-build (its types registered, its routers being built): no
        # other thread can start a build of the label.
        lock = ninja_versions._build_locks[label]
        thread = threading.Thread(
            target=lambda: held.append(not lock.acquire(blocking=False))
        )
        thread.start()
        thread.join()
        return ninja.Router()

    try:
        scrud_django.ninja.api(
            label=label, types=[], routers={"probe/": probe}, ui_types=False
        )
        assert held == [True]
        # The build is over: the lock is free.
        lock = ninja_versions._build_locks[label]
        assert lock.acquire(blocking=False)
        lock.release()
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_label_is_never_built_within_its_own_build(admin, monkeypatch):
    from types import ModuleType

    import ninja
    from django.urls import path

    label = "nested-build"
    iri = "tests://NestedOuter"
    outer_spec = registration.json_resource_type_spec(
        iri, "nested-outer", checks=(_allow,)
    )
    inner_called = []
    refused = []

    def inner(ctx):
        inner_called.append(ctx)
        raise ImproperlyConfigured("the inner factory")

    def nesting(ctx):
        # A factory building its own label again, catching the failure so
        # that the outer build goes on: refused before its served set is
        # checked or anything of it registered, nothing of the outer reset.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[tags_spec],
                routers={"inner/": inner},
                ui_types=False,
            )
        refused.append(str(raised.value))
        # Nor is the label reset within its build.
        with pytest.raises(ImproperlyConfigured):
            _reset_version(label)
        return ninja.Router()

    try:
        outer = scrud_django.ninja.api(
            label=label,
            types=[outer_spec],
            routers={"nesting/": nesting},
            ui_types=False,
        )
        # The outer build's registrations, whole: its routes answer.
        urlconf = ModuleType("tests._nested_build_urls")
        urlconf.urlpatterns = [path("nested/", outer.urls)]
        monkeypatch.setitem(sys.modules, urlconf.__name__, urlconf)
        with override_settings(ROOT_URLCONF=urlconf.__name__):
            response = admin.get("/nested/nested-outer/")
        assert response.status_code == 200, response.content
        assert versions()[label] is outer.scrud_version
        assert type_options(iri, label=label) is outer_spec.options
        assert slug_for(iri, label=label) == "nested-outer"
        assert (label, TAG) not in types._VERSIONED_OPTIONS
        # The inner build was refused, naming the label, before its
        # factory ran.
        assert len(refused) == 1, refused
        assert f"{label!r}" in refused[0], refused[0]
        assert inner_called == []
    finally:
        _reset_version(label)
    # Outside any build, the reset still takes the label's lock and forgets
    # it.
    assert label not in versions()
    with pytest.raises(LookupError):
        type_options(iri, label=label)


@pytest.mark.django_db
def test_a_label_is_never_built_within_an_indirect_build_of_itself(admin, monkeypatch):
    from types import ModuleType

    import ninja
    from django.urls import path

    outer_label, middle_label = "nested-indirect-l", "nested-indirect-m"
    iri = "tests://NestedIndirectOuter"
    outer_spec = registration.json_resource_type_spec(
        iri, "nested-indirect-outer", checks=(_allow,)
    )
    refused = []

    def again(ctx):
        # M's factory builds L, which is still being built (through M).
        scrud_django.ninja.api(label=outer_label, types=[], routers={}, ui_types=False)
        return ninja.Router()

    def middle(ctx):
        try:
            scrud_django.ninja.api(
                label=middle_label,
                types=[],
                routers={"again/": again},
                ui_types=False,
            )
        except ImproperlyConfigured as error:
            refused.append(str(error))
        return ninja.Router()

    try:
        outer = scrud_django.ninja.api(
            label=outer_label,
            types=[outer_spec],
            routers={"middle/": middle},
            ui_types=False,
        )
        assert len(refused) == 1, refused
        assert f"{outer_label!r}" in refused[0], refused[0]
        # L's outer build is whole: its route answers, its options are kept.
        urlconf = ModuleType("tests._nested_indirect_build_urls")
        urlconf.urlpatterns = [path("nested-indirect/", outer.urls)]
        monkeypatch.setitem(sys.modules, urlconf.__name__, urlconf)
        with override_settings(ROOT_URLCONF=urlconf.__name__):
            response = admin.get("/nested-indirect/nested-indirect-outer/")
        assert response.status_code == 200, response.content
        assert versions()[outer_label] is outer.scrud_version
        assert type_options(iri, label=outer_label) is outer_spec.options
        assert slug_for(iri, label=outer_label) == "nested-indirect-outer"
    finally:
        _reset_version(middle_label)
        _reset_version(outer_label)


@pytest.mark.django_db
def test_another_thread_waits_for_a_build_of_the_label():
    import threading

    import ninja

    from scrud_django.ninja.versions import building_version

    label = "waits-build"
    entered = threading.Event()
    failed = []

    def build_elsewhere():
        try:
            with building_version(label):
                entered.set()
        except BaseException as error:
            failed.append(error)

    thread = threading.Thread(target=build_elsewhere)

    def probe(ctx):
        # Mid-build, another thread's build of the label waits for it: it
        # is not refused, as only a build within the label's own is.
        thread.start()
        assert not entered.wait(0.2)
        assert failed == []
        return ninja.Router()

    try:
        scrud_django.ninja.api(
            label=label, types=[], routers={"probe/": probe}, ui_types=False
        )
    finally:
        if thread.ident is not None:
            thread.join(5)
        _reset_version(label)
    assert entered.is_set() and failed == []


@pytest.mark.django_db
def test_a_failed_first_build_registers_the_earlier_version_again():
    import datetime

    label = "fails-restores"
    earlier = ApiVersion(
        label=label,
        urls_namespace=f"scrud-{label}",
        deprecated=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
    )

    def boom(ctx):
        # Mid-build, the build's own version is the registered one.
        assert versions()[label] is not earlier
        raise RuntimeError("boom")

    try:
        register_version(earlier)
        with pytest.raises(RuntimeError, match="boom"):
            scrud_django.ninja.api(
                label=label, types=[], routers={"boom/": boom}, ui_types=False
            )
        assert versions()[label] is earlier
    finally:
        _reset_version(label)
    assert label not in versions()


def _one_context(post):
    return [post.rbac_context]


def _no_context(post):
    return []


def _governing_posts(contexts_for):
    """A router factory governing ``Post`` for its version with
    `contexts_for`."""

    def factory(ctx):
        import ninja

        from scrud_django.ninja import workflow_check

        from .versioned import post_state

        workflow_check(
            POST,
            model=Post,
            state_of=post_state,
            contexts_for=contexts_for,
            label=ctx.label,
        )
        return ninja.Router()

    return factory


@pytest.mark.django_db
def test_a_label_declared_again_cannot_change_its_governance(monkeypatch, governed):
    label = "gov-twice"
    try:
        scrud_django.ninja.api(
            label=label,
            routers={"posts/": _governing_posts(_one_context)},
            ui_types=False,
        )
        assert transitions._GOVERNED[Post].contexts_for is _one_context
        # Declared alike: governed alike.
        scrud_django.ninja.api(
            label=label,
            routers={"posts/": _governing_posts(_one_context)},
            ui_types=False,
        )
        assert transitions._GOVERNED[Post].contexts_for is _one_context
        # The same served set, but its factory governs posts with other
        # contexts: the first URLconf's writes would be checked in them.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                routers={"posts/": _governing_posts(_no_context)},
                ui_types=False,
            )
        message = str(raised.value)
        assert f"{label!r}" in message and "tests.Post" in message, message
        assert transitions._GOVERNED[Post].contexts_for is _one_context
        assert transitions._SERVED_BY[Post][label].contexts_for is _one_context
        assert list(transitions._SERVED_BY[Post]) == [label]
        # So is govern() called directly for the label.
        with pytest.raises(ImproperlyConfigured):
            transitions.govern(
                Post,
                POST,
                state_of=_other_state,
                contexts_for=_one_context,
                label=label,
            )
        assert transitions._GOVERNED[Post].contexts_for is _one_context
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_label_declared_again_cannot_change_its_version():
    import datetime

    label = "version-twice"
    try:
        scrud_django.ninja.api(label=label, types=[], ui_types=False)
        first = versions()[label]
        deprecated = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        for change, field in (
            ({"deprecated": deprecated}, "deprecated"),
            ({"urls_namespace": "elsewhere"}, "urls_namespace"),
            ({"version": "2.0"}, "version"),
        ):
            with pytest.raises(ImproperlyConfigured) as raised:
                scrud_django.ninja.api(label=label, types=[], ui_types=False, **change)
            message = str(raised.value)
            assert f"{label!r}" in message and field in message, (field, message)
            # Refused before anything is registered: the version as it was.
            assert versions()[label] is first
        # Declared alike: the same version.
        scrud_django.ninja.api(label=label, types=[], ui_types=False)
        assert versions()[label] == first
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_failed_build_declares_nothing(monkeypatch):
    for name in ("_VERSIONED_OPTIONS", "_VERSIONED_SLUG_IRIS", "_VERSIONED_IRI_SLUGS"):
        monkeypatch.setattr(types, name, dict(getattr(types, name)))
    label = "fails-once"

    def boom(ctx):
        raise RuntimeError("boom")

    try:
        with pytest.raises(RuntimeError, match="boom"):
            scrud_django.ninja.api(
                label=label,
                types=[folders_spec],
                routers={"boom/": boom},
                ui_types=False,
            )
        assert label not in versions()
        assert (label, FOLDER) not in types._VERSIONED_OPTIONS
        # Corrected, and declared otherwise: built.
        scrud_django.ninja.api(label=label, types=[tags_spec], ui_types=False)
        assert type_options(TAG, label=label) is tags_spec.options
        assert (label, FOLDER) not in types._VERSIONED_OPTIONS
        assert versions()[label].label == label
    finally:
        _reset_version(label)


def _governing_inline(ctx):
    """A router factory governing ``Post`` with a ``contexts_for`` built
    inline, afresh at each build."""
    import ninja

    from scrud_django.ninja import workflow_check

    from .versioned import post_state

    workflow_check(
        POST,
        model=Post,
        state_of=post_state,
        contexts_for=lambda post: [post.rbac_context],
        label=ctx.label,
    )
    return ninja.Router()


def _governing_in(context):
    """A router factory governing ``Post`` with a ``contexts_for`` closing
    over `context`."""

    def factory(ctx):
        import ninja

        from scrud_django.ninja import workflow_check

        from .versioned import post_state

        workflow_check(
            POST,
            model=Post,
            state_of=post_state,
            contexts_for=lambda post: [context],
            label=ctx.label,
        )
        return ninja.Router()

    return factory


@pytest.mark.django_db
def test_a_label_built_again_alike_governs_alike_by_value(monkeypatch, governed):
    label = "gov-inline"
    try:
        # A contexts_for built inline is a new function at each build: the
        # same by value (code, closure, defaults), so the same governance.
        for _ in range(2):
            scrud_django.ninja.api(
                label=label, routers={"posts/": _governing_inline}, ui_types=False
            )
        assert list(transitions._SERVED_BY[Post]) == [label]
        # One closing over another value is other governance: refused, the
        # first kept.
        _reset_version(label)
        scrud_django.ninja.api(
            label=label, routers={"posts/": _governing_in("a")}, ui_types=False
        )
        # Built again alike (a new closure over the same value): accepted.
        scrud_django.ninja.api(
            label=label, routers={"posts/": _governing_in("a")}, ui_types=False
        )
        kept = transitions._SERVED_BY[Post][label]
        with pytest.raises(ImproperlyConfigured, match=f"'{label}'"):
            scrud_django.ninja.api(
                label=label, routers={"posts/": _governing_in("b")}, ui_types=False
            )
        assert transitions._SERVED_BY[Post][label] is kept
        assert transitions._GOVERNED[Post] is kept
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_reloaded_urlconf_governs_alike(monkeypatch, governed):
    name = "tests.version_governed_reload_urls"
    try:
        module = importlib.import_module(name)
        first = transitions._SERVED_BY[Post]["gov-reload"]
        assert first.contexts_for is module.reload_contexts
        # Reloaded: new, equal module-level functions govern alike.
        module = importlib.reload(module)
        again = transitions._SERVED_BY[Post]["gov-reload"]
        assert again.contexts_for is module.reload_contexts
        assert again.source is module.reload_state
        assert again.contexts_for is not first.contexts_for
        assert Post not in transitions._CONFLICTS
    finally:
        sys.modules.pop(name, None)
        _reset_version("gov-reload")


def _closing_over(value):
    def hook(request, resource_type, body, context):
        return value

    return hook


def _defaulting(value):
    def hook(request, resource_type, body, context, extra=value):
        return extra

    return hook


class _Holder:
    def __init__(self, value):
        self.value = value

    def __eq__(self, other):
        return isinstance(other, _Holder) and self.value == other.value

    def __hash__(self):
        return hash(self.value)

    def check(self, request, resource_type, body, context):
        return True


@pytest.mark.parametrize(
    "old, new",
    [
        (1, True),
        (0, 0.0),
        (0, False),
        (frozenset({"a"}), {"a"}),
        ((1,), (True,)),
        (frozenset({1}), frozenset({True})),
        (-0.0, 0.0),
        ({"a": 1}, {"a": True}),
        ([1], [True]),
        (((1, 2), 1), ((1, 2), True)),
    ],
    ids=repr,
)
def test_hooks_closing_over_equal_values_of_other_types_are_not_the_same(old, new):
    assert old == new or (old != old)  # equal by ==: the trap
    assert not _same_hook_values(_closing_over(old), _closing_over(new))
    assert not _same_hook_values(_closing_over(new), _closing_over(old))
    assert not _same_hook_values(_defaulting(old), _defaulting(new))


def test_hooks_with_other_typed_defaults_are_not_the_same():
    def kw(value):
        def hook(request, resource_type, body, context, *, extra=value):
            return extra

        return hook

    assert not _same_hook_values(kw(1), kw(True))
    assert _same_hook_values(kw(1), kw(1))

    def positional(value):
        def hook(request, resource_type, body, context, extra=(value,)):
            return extra

        return hook

    assert not _same_hook_values(positional(1), positional(True))


@pytest.mark.parametrize(
    "build",
    [
        lambda: int("1000"),
        lambda: "".join(["a", "bc"]),
        lambda: float("1.5"),
        lambda: tuple([1000, tuple([2000, "".join(["b", "c"])])]),
        lambda: [int("1000"), [int("2000")]],
        lambda: frozenset([int("1000"), "".join(["a", "b"])]),
        lambda: {"".join(["k", "1"]): tuple([int("1000")])},
    ],
    ids=["int", "str", "float", "nested-tuple", "nested-list", "frozenset", "dict"],
)
def test_hooks_closing_over_equal_values_of_one_type_are_the_same(build):
    old, new = build(), build()
    assert old is not new  # built afresh: not the `is` short-circuit
    assert _same_hook_values(_closing_over(old), _closing_over(new))
    assert _same_hook_values(_defaulting(old), _defaulting(new))
    if isinstance(old, tuple):
        assert old[1] is not new[1]  # the recursion compares the nested pair


def test_ordered_dicts_of_another_order_are_not_the_same():
    from collections import OrderedDict

    forward = OrderedDict([("x", 1), ("y", 2)])
    backward = OrderedDict([("y", 2), ("x", 1)])
    assert forward != backward  # equal by keys and values, unequal by ==
    assert not _same_hook_values(_closing_over(forward), _closing_over(backward))
    assert not _same_hook_values(_closing_over(backward), _closing_over(forward))
    assert _same_hook_values(
        _closing_over(OrderedDict([("x", 1), ("y", 2)])), _closing_over(forward)
    )


def test_sets_and_dicts_are_compared_type_strictly_by_their_elements():
    assert not _same_hook_values(
        _closing_over(frozenset({1, "a"})), _closing_over(frozenset({True, "a"}))
    )
    assert not _same_hook_values(_closing_over({1: "x"}), _closing_over({True: "x"}))
    assert not _same_hook_values(_closing_over({"a"}), _closing_over({"b"}))


def test_hooks_closing_over_nan_are_the_same():
    assert _same_hook_values(
        _closing_over((float("nan"),)), _closing_over((float("nan"),))
    )
    assert _same_hook_values(_closing_over(float("nan")), _closing_over(float("nan")))
    assert not _same_hook_values(_closing_over(0.0), _closing_over(-0.0))


def test_bound_methods_of_objects_equal_but_of_other_types_are_not_the_same():
    class Other(_Holder):
        pass

    assert _Holder(1) == Other(1)
    assert not _same_hook_values(_Holder(1).check, Other(1).check)
    assert _same_hook_values(_Holder(1).check, _Holder(1).check)


def _make_guard(allowed):
    return lambda r, t, b, c: r.method == "POST" or allowed


@pytest.mark.django_db
def test_a_version_built_again_with_an_equal_but_other_typed_guard_is_refused():
    iri, label = "tests://StrictGuard", "strict-guard"

    def build(allowed):
        spec = registration.json_resource_type_spec(
            iri, "strict-guards", checks=(_make_guard(allowed),)
        )
        return scrud_django.ninja.api(label=label, types=[spec], ui_types=False)

    try:
        build(1)
        with pytest.raises(ImproperlyConfigured):
            build(True)
        # The first build's options stand: the guard still answers as built.
        (guard,) = type_options(iri, label=label).checks
        put = type("Request", (), {"method": "PUT"})()
        assert (
            guard(put, None, None, None) == 1
            and guard(put, None, None, None) is not True
        )
        # Built again alike, it is the same version.
        build(1)
    finally:
        _reset_version(label)


@dataclasses.dataclass(frozen=True)
class _FrozenGuard:
    allowed: object
    note: object = dataclasses.field(default=None, compare=False)

    def check(self, request, resource_type, body, context):
        return self.allowed


@dataclasses.dataclass
class _Unset:
    given: object = None
    never: object = dataclasses.field(init=False)


def test_same_value_dataclass_field_never_set_fails_closed():
    first, second, other = _Unset(), _Unset(), _Unset()
    other.never = 1
    # Both missing: its generated __eq__ raises, so not the same.
    assert not _same_value(first, second)
    assert not _same_value(first, other)
    assert not _same_value(other, first)


def _proxy(value):
    return types_module.MappingProxyType({"allowed": value})


def _defaultdict(value, factory=int):
    return collections.defaultdict(factory, {"allowed": value})


_NOT_THE_SAME = [
    (_FrozenGuard(1), _FrozenGuard(True)),
    (_FrozenGuard(1, note=1), _FrozenGuard(1, note=True)),
    (_proxy(1), _proxy(True)),
    (_defaultdict(1), _defaultdict(True)),
    (_defaultdict(1, int), _defaultdict(1, list)),
    (collections.deque([1]), collections.deque([True])),
    (collections.deque([1], maxlen=2), collections.deque([1], maxlen=3)),
    (collections.deque([1], maxlen=2), collections.deque([1])),
    (collections.ChainMap({"a": 1}), collections.ChainMap({"a": True})),
    (slice(1), slice(True)),
    (decimal.Decimal("-0"), decimal.Decimal("0")),
    (decimal.Decimal("1.0"), decimal.Decimal("1")),
    (complex(0, -0.0), complex(0, 0)),
    ((_FrozenGuard(1),), (_FrozenGuard(True),)),
]


@pytest.mark.parametrize("old, new", _NOT_THE_SAME, ids=repr)
def test_same_value_looks_inside_dataclasses_and_other_containers(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_range_normalises_its_arguments_so_a_bool_cannot_be_kept():
    # `range` stores `__index__` results: `range(True).stop` is the int 1,
    # so there is no 1/True swap to refuse.
    assert type(range(True).stop) is int
    assert _same_value(range(1), range(True))
    assert not _same_value(range(1), range(2))
    assert not _same_value(range(1, 5, 2), range(1, 5, 3))


@pytest.mark.parametrize(
    "build",
    [
        lambda: _FrozenGuard(int("1000"), note=int("2000")),
        lambda: _proxy(int("1000")),
        lambda: _defaultdict(int("1000"), list),
        lambda: collections.deque([int("1000")], maxlen=3),
        lambda: collections.ChainMap({"a": int("1000")}, {"b": 2}),
        lambda: slice(int("1000"), None, 2),
        lambda: decimal.Decimal("1.50"),
        lambda: decimal.Decimal("NaN"),
        lambda: complex(float("1.5"), -0.0),
    ],
    ids=[
        "dataclass",
        "proxy",
        "defaultdict",
        "deque",
        "chainmap",
        "slice",
        "decimal",
        "decimal-nan",
        "complex",
    ],
)
def test_same_value_accepts_equal_containers_built_again(build):
    old, new = build(), build()
    assert old is not new
    assert _same_value(old, new)
    assert _same_hook_values(_closing_over(old), _closing_over(new))


@pytest.mark.django_db
def test_a_version_built_again_with_an_equal_but_other_typed_dataclass_is_refused():
    iri, label = "tests://StrictDataclassGuard", "strict-dataclass-guard"

    def build(allowed):
        spec = registration.json_resource_type_spec(
            iri, "strict-dataclass-guards", checks=(_FrozenGuard(allowed).check,)
        )
        return scrud_django.ninja.api(label=label, types=[spec], ui_types=False)

    try:
        build(1)
        with pytest.raises(ImproperlyConfigured):
            build(True)
        # A new, equal instance is the same version.
        build(1)
    finally:
        _reset_version(label)


@dataclasses.dataclass(frozen=True, eq=False)
class _RoleGuard:
    """A guard whose state lives outside its fields (an ``InitVar`` kept
    as a private attribute) and that has no equality of its own
    (``eq=False``: ``==`` is identity)."""

    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")

    def check(self, request, resource_type, body, context):
        return self._allowed


@dataclasses.dataclass(eq=False)
class _NoEquality:
    allowed: object

    def check(self, request, resource_type, body, context):
        return self.allowed


@dataclasses.dataclass
class _IdentityEquality:
    allowed: object

    def __eq__(self, other):
        return self is other

    __hash__ = object.__hash__

    def check(self, request, resource_type, body, context):
        return self.allowed


@pytest.mark.parametrize(
    "build",
    [
        lambda: _NoEquality(1),
        lambda: _IdentityEquality(1),
        lambda: _RoleGuard("admin"),
    ],
    ids=["eq-false", "own-identity-eq", "initvar-state"],
)
def test_a_dataclass_built_again_without_an_equality_is_not_the_same(build):
    old, new = build(), build()
    assert old != new  # its own equality says they are not equal
    assert not _same_value(old, new)
    assert not _same_hook_values(old.check, new.check)
    assert _same_value(old, old)


def test_a_dataclass_whose_equality_raises_is_not_the_same():
    first, second = _Unset(), _Unset()
    with pytest.raises(AttributeError):
        first == second  # noqa: B015 -- its generated __eq__ reads `never`
    assert not _same_value(first, second)


def test_equal_dataclasses_holding_distinct_nans_are_not_the_same():
    old, new = _FrozenGuard(float("nan")), _FrozenGuard(float("nan"))
    assert old != new  # its generated __eq__ compares the NaNs with ==
    assert not _same_value(old, new)


def test_dataclasses_holding_nans_of_other_signs_are_not_the_same():
    assert not _same_value(_FrozenGuard(float("nan")), _FrozenGuard(-float("nan")))
    assert not _same_value(
        _FrozenGuard((float("nan"),)), _FrozenGuard((-float("nan"),))
    )


@dataclasses.dataclass
class _DictDataclass(dict):
    x: object = 0


def _dict_dataclass(x, **items):
    value = _DictDataclass(x=x)
    value.update(items)
    return value


class _TaggedList(list):
    """A list subclass with state of its own, which its ``__eq__`` reads."""

    __hash__ = None

    def __init__(self, items, tag):
        super().__init__(items)
        self.tag = tag

    def __eq__(self, other):
        return list.__eq__(self, other) is True and self.tag == other.tag


_Pair = collections.namedtuple("_Pair", "a b")


def _ordered_proxy(*keys):
    return types_module.MappingProxyType(
        collections.OrderedDict((key, 1) for key in keys)
    )


_CONTAINERS_NOT_THE_SAME = [
    (_dict_dataclass(1), _dict_dataclass(2)),
    (_dict_dataclass(1), _dict_dataclass(True)),
    (_dict_dataclass(1, a=1), _dict_dataclass(1, a=True)),
    (_dict_dataclass(1, a=1), _dict_dataclass(1, a=2)),
    (_TaggedList([1], "a"), _TaggedList([1], "b")),
    (
        types_module.MappingProxyType(collections.defaultdict(int)),
        types_module.MappingProxyType(collections.defaultdict(list)),
    ),
    (
        types_module.MappingProxyType(collections.defaultdict(int)),
        types_module.MappingProxyType({}),
    ),
    (_ordered_proxy("x", "y"), _ordered_proxy("y", "x")),
]


@pytest.mark.parametrize("old, new", _CONTAINERS_NOT_THE_SAME, ids=repr)
def test_a_container_subclass_or_proxy_is_compared_by_what_it_holds(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert not _same_hook_values(_closing_over(old), _closing_over(new))


@pytest.mark.parametrize(
    "build",
    [
        lambda: _dict_dataclass(int("1000"), a=int("2000")),
        lambda: _TaggedList([int("1000")], "".join(["t", "ag"])),
        lambda: _Pair(int("1000"), (int("2000"),)),
        lambda: types_module.MappingProxyType(
            collections.defaultdict(list, {"a": int("1000")})
        ),
        lambda: _ordered_proxy("x", "y"),
    ],
    ids=["dict-dataclass", "list-subclass", "namedtuple", "defaultdict-proxy", "od"],
)
def test_a_container_subclass_or_proxy_built_again_is_the_same(build):
    old, new = build(), build()
    assert old is not new
    assert _same_value(old, new)
    assert _same_hook_values(_closing_over(old), _closing_over(new))


class _PlainMapping(collections.abc.Mapping):
    """A read-only mapping with no ``copy()``."""

    def __init__(self, **items):
        self._items = dict(items)

    def __getitem__(self, key):
        return self._items[key]

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)


def test_a_proxy_over_a_mapping_of_another_class_is_not_the_same():
    # A `UserDict`, which `_same_value` does not look inside: not the same,
    # even built again alike (fail closed; it was compared by its items).
    old = types_module.MappingProxyType(collections.UserDict(a=1))
    new = types_module.MappingProxyType(collections.UserDict(a=True))
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert not _same_value(
        old, types_module.MappingProxyType(collections.UserDict(a=int("1")))
    )


def test_a_proxy_over_a_mapping_without_copy_built_again_is_not_the_same():
    def build(value):
        return types_module.MappingProxyType(_PlainMapping(a=value))

    # Fail closed: a custom `Mapping` is not looked inside (it was compared
    # by its items).
    assert not _same_value(build(int("1000")), build(int("1000")))
    assert not _same_hook_values(
        _closing_over(build(int("1000"))), _closing_over(build(int("1000")))
    )
    assert not _same_value(build(1), build(True))


def test_a_proxy_over_a_defaultdict_compares_its_factory():
    def build(factory):
        return types_module.MappingProxyType(collections.defaultdict(factory, {"a": 1}))

    assert not _same_value(build(int), build(list))
    assert _same_value(build(list), build(list))


@pytest.mark.django_db
def test_a_version_built_again_with_a_guard_of_other_hidden_state_is_refused():
    iri, label = "tests://HiddenStateGuard", "hidden-state-guard"

    def build(role):
        spec = registration.json_resource_type_spec(
            iri, "hidden-state-guards", checks=(_RoleGuard(role).check,)
        )
        return scrud_django.ninja.api(label=label, types=[spec], ui_types=False)

    try:
        build("admin")
        with pytest.raises(ImproperlyConfigured):
            build("anyone")
        # The first build's guard stands.
        (guard,) = type_options(iri, label=label).checks
        assert guard(None, None, None, None) is True
    finally:
        _reset_version(label)


def _strict_guard_version(iri, slug, label, *guards):
    """Builds the version `label` serving the stored type `iri` with
    `guards` as its checks, as a URLconf imported again builds it."""
    spec = registration.json_resource_type_spec(iri, slug, checks=guards)
    return scrud_django.ninja.api(label=label, types=[spec], ui_types=False)


class _LooseSet(frozenset):
    """A set whose ``==`` ignores its empty strings, as `Counter`'s ignores
    zero counts."""

    def __eq__(self, other):
        return {x for x in self if x} == {x for x in other if x}

    def __ne__(self, other):
        return not self == other

    __hash__ = frozenset.__hash__


class _HidingList(list):
    """A list that iterates as empty and calls every one of its kind equal."""

    __hash__ = None

    def __iter__(self):
        return iter(())

    def __eq__(self, other):
        return isinstance(other, _HidingList)

    def __ne__(self, other):
        return not self == other


class _HidingDict(dict):
    """A dict whose ``items`` are empty and ``==`` calls every one of its
    kind equal."""

    def items(self):
        return {}.items()

    def __eq__(self, other):
        return isinstance(other, _HidingDict)

    def __ne__(self, other):
        return not self == other

    __hash__ = None


def _counter(**extra):
    return collections.Counter(admin=1, **extra)


@pytest.mark.parametrize(
    "old, new",
    [
        (_counter(), _counter(**{"/public/": 0})),
        (
            types_module.MappingProxyType(_counter()),
            types_module.MappingProxyType(_counter(**{"/public/": 0})),
        ),
        (_LooseSet({"admin"}), _LooseSet({"admin", ""})),
        (_HidingList([1]), _HidingList([True])),
        (_HidingDict(a=1), _HidingDict(a=True)),
    ],
    ids=["counter", "counter-proxy", "loose-set", "hiding-list", "hiding-dict"],
)
def test_a_loose_equality_does_not_hide_a_key_or_element(old, new):
    assert old == new  # the value's own equality: the trap
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_equal_counters_built_again_are_the_same():
    assert _same_value(_counter(**{"/public/": 0}), _counter(**{"/public/": 0}))


@pytest.mark.django_db
def test_a_version_built_again_closing_over_a_loose_counter_is_refused():
    iri, slug, label = "tests://CounterGuard", "counter-guards", "counter-guard"

    def guard_of(grants):
        return lambda r, t, b, c: c in grants

    try:
        _strict_guard_version(iri, slug, label, guard_of(_counter()))
        with pytest.raises(ImproperlyConfigured):
            _strict_guard_version(
                iri, slug, label, guard_of(_counter(**{"/public/": 0}))
            )
        (guard,) = type_options(iri, label=label).checks
        assert guard(None, None, None, "/public/") is False
        _strict_guard_version(iri, slug, label, guard_of(_counter()))
    finally:
        _reset_version(label)


def test_sets_of_other_elements_are_not_the_same():
    assert not _same_value(frozenset({1}), frozenset({1, 2}))
    assert not _same_value(frozenset({1, 2}), frozenset({1}))
    assert not _same_value({1}, {1, 2})


class _MissingIsTrue(dict):
    def __missing__(self, key):
        return True


class _UserDictMissingIsTrue(collections.UserDict):
    def __missing__(self, key):
        return True


class _CopiesEmpty(_PlainMapping):
    def copy(self):
        return {}


def _proxy_of(mapping):
    return types_module.MappingProxyType(mapping)


@pytest.mark.parametrize(
    "old, new",
    [
        (_proxy_of(_UserDictMissingIsTrue(a=1)), _proxy_of({"a": 1})),
        (_proxy_of(_CopiesEmpty(a=1)), _proxy_of(_CopiesEmpty(a=2))),
        (_proxy_of(_MissingIsTrue(a=1)), _proxy_of({"a": 1})),
        (
            _proxy_of(collections.ChainMap(collections.defaultdict(lambda: True))),
            _proxy_of(collections.ChainMap({})),
        ),
        (
            _proxy_of(collections.ChainMap(_MissingIsTrue())),
            _proxy_of(collections.ChainMap({})),
        ),
    ],
    ids=[
        "userdict-missing",
        "copies-empty",
        "dict-missing",
        "chainmap",
        "chainmap-sub",
    ],
)
def test_a_proxy_is_compared_only_over_a_mapping_of_a_known_class(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def _always_false():
    return collections.defaultdict(lambda: False, {"a": int("1000")})


@pytest.mark.parametrize(
    "build",
    [
        lambda: {"a": int("1000")},
        lambda: collections.OrderedDict([("a", int("1000")), ("b", 2)]),
        _always_false,
        lambda: collections.ChainMap({"a": int("1000")}, _always_false()),
    ],
    ids=["dict", "ordered-dict", "defaultdict-lambda", "chainmap"],
)
def test_a_proxy_over_a_known_mapping_built_again_is_the_same(build):
    old, new = _proxy_of(build()), _proxy_of(build())
    assert _same_value(old, new)
    assert _same_hook_values(_closing_over(old), _closing_over(new))


@dataclasses.dataclass(frozen=True)
class _InitVarGuard:
    """A guard with ``==`` (``eq=True``) but no fields: its state is derived
    from an ``InitVar`` into a private attribute, so ``==`` is ``() == ()``."""

    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")

    def check(self, request, resource_type, body, context):
        return self._allowed


@dataclasses.dataclass(frozen=True)
class _SlottedInitVarGuard:
    __slots__ = ("_allowed",)
    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")


def _with_mode(value, mode):
    value.mode = mode
    return value


class _ModeFloat(float):
    pass


class _ModeComplex(complex):
    pass


class _ModeDecimal(decimal.Decimal):
    pass


class _ModeInt(int):
    pass


class _SlottedFloat(float):
    __slots__ = ("mode",)


class _AnyInt(int):
    """An int whose ``==`` says every one of its kind is equal."""

    def __eq__(self, other):
        return isinstance(other, _AnyInt)

    __hash__ = int.__hash__


_STATE_NOT_THE_SAME = [
    (_InitVarGuard("anyone"), _InitVarGuard("admin")),
    (_SlottedInitVarGuard("anyone"), _SlottedInitVarGuard("admin")),
    (types_module.SimpleNamespace(a=1), types_module.SimpleNamespace(a=True)),
    (_with_mode(_ModeFloat(1.5), 1), _with_mode(_ModeFloat(1.5), True)),
    (_with_mode(_ModeComplex(1.5), 1), _with_mode(_ModeComplex(1.5), True)),
    (
        _with_mode(_ModeDecimal("1.5"), 1),
        _with_mode(_ModeDecimal("1.5"), True),
    ),
    (_with_mode(_ModeInt(2), 1), _with_mode(_ModeInt(2), True)),
    (_with_mode(_SlottedFloat(1.5), 1), _with_mode(_SlottedFloat(1.5), True)),
    (_AnyInt(1), _AnyInt(2)),
    (_with_mode(_counter(), 1), _with_mode(_counter(), True)),
]


@pytest.mark.parametrize("old, new", _STATE_NOT_THE_SAME, ids=repr)
def test_instance_state_its_equality_does_not_read_is_compared(old, new):
    assert old == new  # its own equality: the trap
    assert not _same_value(old, new)
    assert not _same_value(new, old)


@pytest.mark.parametrize(
    "build",
    [
        lambda: _InitVarGuard("".join(["ad", "min"])),
        lambda: _SlottedInitVarGuard("admin"),
        lambda: types_module.SimpleNamespace(a=int("1000"), b=[int("2000")]),
        lambda: _with_mode(_ModeFloat("1.5"), int("1000")),
        lambda: _with_mode(_ModeComplex(1.5, -0.0), int("1000")),
        lambda: _with_mode(_ModeDecimal("1.50"), int("1000")),
        lambda: _with_mode(_ModeInt("1000"), int("1000")),
        lambda: _with_mode(_SlottedFloat("1.5"), int("1000")),
    ],
    ids=[
        "initvar",
        "slotted-initvar",
        "namespace",
        "float",
        "complex",
        "decimal",
        "int",
        "slotted-float",
    ],
)
def test_instance_state_built_again_alike_is_the_same(build):
    old, new = build(), build()
    assert old is not new
    assert _same_value(old, new)


@pytest.mark.django_db
def test_a_version_built_again_with_a_guard_of_other_initvar_state_is_refused():
    iri, slug, label = "tests://InitVarGuard", "initvar-guards", "initvar-guard"
    try:
        _strict_guard_version(iri, slug, label, _InitVarGuard("admin").check)
        with pytest.raises(ImproperlyConfigured):
            _strict_guard_version(iri, slug, label, _InitVarGuard("anyone").check)
        (guard,) = type_options(iri, label=label).checks
        assert guard(None, None, None, None) is True
        # A new, equal instance is the same version.
        _strict_guard_version(iri, slug, label, _InitVarGuard("admin").check)
    finally:
        _reset_version(label)


class _RaisingEquality:
    __hash__ = object.__hash__

    def __eq__(self, other):
        raise ValueError("no equality")


class _CollidingRaisingEquality(_RaisingEquality):
    def __hash__(self):
        return 0


def _self_referencing_deque():
    value = collections.deque()
    value.append(value)
    return value


def _self_referencing_chain_map():
    value = collections.ChainMap()
    value.maps.append(value)
    return value


def _proxy_holding_itself():
    held = {}
    proxy = types_module.MappingProxyType(held)
    held["proxy"] = proxy
    return proxy


@pytest.mark.parametrize(
    "build",
    [
        _RaisingEquality,
        lambda: {"a": _RaisingEquality()},
        lambda: frozenset({_CollidingRaisingEquality()}),
        _self_referencing_deque,
        _self_referencing_chain_map,
        _proxy_holding_itself,
    ],
    ids=["eq", "dict", "set", "deque", "chainmap", "proxy"],
)
def test_same_value_never_raises_and_a_comparison_that_raises_is_not_the_same(
    build,
):
    assert not _same_value(build(), build())


class _TooManyComparisons(BaseException):
    """Raised by `_counting_same` past its bound: a ``BaseException``, so
    that `_same_value` (which turns an ``Exception`` into not the same)
    lets it end the comparison."""


def _counting_same(monkeypatch, bound):
    """`scrud_django.core.types._same` wrapped to count its calls, raising
    `_TooManyComparisons` past `bound` (a comparison of exponential cost
    stops there instead of running on); answers the count, a one-item list."""
    calls = [0]
    same = types._same

    def counting(old, new):
        calls[0] += 1
        if calls[0] > bound:
            raise _TooManyComparisons(calls[0])
        return same(old, new)

    monkeypatch.setattr(types, "_same", counting)
    return calls


@dataclasses.dataclass(frozen=True)
class _FrozenLink:
    child: object


@dataclasses.dataclass(slots=True)
class _SlotsLink:
    child: object


@dataclasses.dataclass(frozen=True)
class _Fork:
    left: object
    right: object

    def check(self, request, resource_type, body, context):
        return True


def _chain(link, depth, leaf=1):
    """`depth` nested `link`s around `leaf`: ``link(link(...link(leaf)))``."""
    value = leaf
    for _ in range(depth):
        value = link(value)
    return value


def _tree(depth):
    """A binary tree of `depth` levels of `_Fork`s, each a new object
    (``2 ** depth - 1`` forks)."""
    if depth == 0:
        return 1
    return _Fork(_tree(depth - 1), _tree(depth - 1))


def _dag(depth, leaf=1):
    """A tuple holding one value twice, `depth` times over: ``t = (t, t)``."""
    value = leaf
    for _ in range(depth):
        value = (value, value)
    return value


@pytest.mark.parametrize("link", [_FrozenLink, _SlotsLink], ids=["frozen", "slots"])
def test_same_value_compares_a_deep_dataclass_chain_once_per_level(monkeypatch, link):
    # A dataclass is compared field by field, then by its instance state,
    # which holds the same values: each pair is compared once, not twice
    # per level (2 ** depth).
    depth = 30
    calls = _counting_same(monkeypatch, 20 * depth)
    assert _same_value(_chain(link, depth), _chain(link, depth))
    calls[0] = 0
    assert not _same_value(_chain(link, depth, 1), _chain(link, depth, True))


def test_same_value_compares_a_binary_tree_once_per_node(monkeypatch):
    depth = 12
    _counting_same(monkeypatch, 20 * 2**depth)
    assert _same_value(_tree(depth), _tree(depth))


def test_same_value_compares_a_shared_value_once(monkeypatch):
    depth = 30
    _counting_same(monkeypatch, 20 * depth)
    assert _same_value(_dag(depth), _dag(depth))
    assert not _same_value(_dag(depth), (_dag(depth - 1), _dag(depth - 1, True)))


def test_same_value_remembers_a_pair_by_both_values():
    # A value found the same as one partner is not taken as the same as
    # another: the pairs remembered are keyed by both values.
    old = _chain(_FrozenLink, 3, 1)
    alike, other = _chain(_FrozenLink, 3, 1), _chain(_FrozenLink, 3, True)
    assert _same_value((old, old), (alike, alike))
    assert not _same_value((old, old), (alike, other))
    assert not _same_value((alike, other), (old, old))
    assert not _same_value((alike, alike), (other, old))


class _CopyingContext:
    """Equal to anything, copying the context it is compared in into
    `copied` (a list): the copy outlives the comparison."""

    __hash__ = object.__hash__

    def __init__(self, copied):
        self.copied = copied

    def __eq__(self, other):
        self.copied.append(contextvars.copy_context())
        return True


def test_same_value_remembers_nothing_past_its_call_in_a_copied_context(monkeypatch):
    # A context copied during a comparison holds the pairs remembered then;
    # once that comparison returns they are no longer under way: a later
    # comparison run in the copy compares afresh.
    copied = []
    old, new = [1], [1]
    assert _same_value((old, _CopyingContext(copied)), (new, _CopyingContext(copied)))
    (context,) = copied
    old.append(2)
    assert not _same_value(old, new)
    assert context.run(_same_value, old, new) is False
    # A comparison under way in the copy remembers within itself again.
    _counting_same(monkeypatch, 20 * 30)
    assert context.run(_same_value, _dag(30), _dag(30)) is True


class _Probe:
    """Equal to any other `_Probe`, counting the comparisons in `calls` (a
    one-item list) and raising `_TooManyComparisons` past `bound`."""

    __hash__ = object.__hash__

    def __init__(self, calls, bound):
        self.calls, self.bound = calls, bound

    def __eq__(self, other):
        self.calls[0] += 1
        if self.calls[0] > self.bound:
            raise _TooManyComparisons(self.calls[0])
        return type(other) is _Probe


_SharedPair = collections.namedtuple("_SharedPair", "left right")


def test_same_value_compares_shared_namedtuples_once(monkeypatch):
    # A namedtuple's == is tuple's, which compares its items with their
    # own ==, remembering nothing: 2 ** depth comparisons of the leaf.
    # `_same_value` reads it through tuple instead, each pair once.
    depth = 30
    probed = [0]

    def build(value):
        shared = (value, _Probe(probed, 20 * depth))
        for _ in range(depth):
            shared = _SharedPair(shared, shared)
        return shared

    _counting_same(monkeypatch, 20 * depth)
    assert _same_value(build(1), build(1))
    assert not _same_value(build(1), build(True))
    assert probed[0] <= 2


class _RefusingList(list):
    """A list subclass whose own ``__eq__`` calls nothing equal."""

    __hash__ = None

    def __eq__(self, other):
        return False


def test_a_subclass_compared_without_its_equality_holding_a_nan_built_again_is_the_same():
    # A namedtuple's and a float subclass's == are their base type's, not
    # called: what they hold is compared by its bytes, as in a tuple. A
    # Counter's own == is still called, and calls the NaNs not equal.
    assert _same_value(_Pair(float("nan"), 1), _Pair(float("nan"), 1))
    assert not _same_value(_Pair(float("nan"), 1), _Pair(-float("nan"), 1))
    assert _same_value(_ModeFloat("nan"), _ModeFloat("nan"))
    assert not _same_value(_ModeFloat("nan"), _ModeFloat("-nan"))
    assert not _same_value(
        collections.Counter(a=float("nan")), collections.Counter(a=float("nan"))
    )


def test_a_structural_subclass_with_an_equality_of_its_own_is_compared_by_it():
    assert (_RefusingList([1]) == _RefusingList([1])) is False
    assert not _same_value(_RefusingList([1]), _RefusingList([1]))


class _AnsweringOtherwiseTuple(tuple):
    """A tuple subclass whose attribute reads answer another class than its
    own, which tuple's ``==`` does not read but a hook could."""

    def __getattribute__(self, name):
        return object.__getattribute__(self, name)


def test_a_structural_subclass_hooking_attribute_reads_is_compared_by_its_equality(
    monkeypatch,
):
    calls = []
    real = types._equal

    def watching(old, new):
        calls.append((old, new))
        return real(old, new)

    monkeypatch.setattr(types, "_equal", watching)
    assert _same_value(_AnsweringOtherwiseTuple((1,)), _AnsweringOtherwiseTuple((1,)))
    assert len(calls) == 1
    calls.clear()
    assert _same_value(_SharedPair(1, 2), _SharedPair(1, 2))
    assert calls == []


# State held outside the objects, by their ids: what the classes below read
# through the methods their base type's == calls.
_OUTSIDE = {}


@pytest.fixture
def outside():
    """`_OUTSIDE`, emptied after the test."""
    yield _OUTSIDE
    _OUTSIDE.clear()


class _OutsideDeque(collections.deque):
    def __iter__(self):
        return iter(_OUTSIDE.get(id(self), ()))


class _OutsideChainMap(collections.ChainMap):
    def __getitem__(self, key):
        return _OUTSIDE.get(id(self), {}).get(key, super().__getitem__(key))


class _OutsideKeysDict(dict):
    def __iter__(self):
        return iter(_OUTSIDE.get(id(self), ()))

    def __getitem__(self, key):
        return key


class _PlainChainMap(collections.ChainMap):
    pass


def _outside_deques():
    old, new = _OutsideDeque([1]), _OutsideDeque([1])
    _OUTSIDE[id(old)], _OUTSIDE[id(new)] = ("admin",), ("anyone",)
    return old, new


def _outside_chain_maps():
    old, new = _OutsideChainMap({"k": 1}), _OutsideChainMap({"k": 1})
    _OUTSIDE[id(old)], _OUTSIDE[id(new)] = {"k": "admin"}, {"k": "anyone"}
    return old, new


def _chain_maps_over_outside_keys():
    old, new = _OutsideKeysDict(), _OutsideKeysDict()
    _OUTSIDE[id(old)], _OUTSIDE[id(new)] = ("admin",), ("anyone",)
    return _PlainChainMap(old), _PlainChainMap(new)


@pytest.mark.parametrize(
    "build",
    [_outside_deques, _outside_chain_maps, _chain_maps_over_outside_keys],
    ids=["deque-iter", "chainmap-getitem", "chainmap-over-dict-subclass"],
)
def test_a_deque_or_chain_map_subclass_is_compared_by_its_equality_too(outside, build):
    # deque's and ChainMap's == read through methods a subclass overrides
    # (deque's iterates it; ChainMap's is Mapping's, over its items), which
    # may read state held outside the object: their == is called.
    old, new = build()
    assert not _same_value(old, new)


def test_a_deque_or_chain_map_subclass_built_again_alike_is_the_same():
    assert _same_value(_OutsideDeque([1]), _OutsideDeque([1]))
    assert _same_value(_PlainChainMap({"k": 1}), _PlainChainMap({"k": 1}))


def _partial_factory(value):
    return collections.defaultdict(functools.partial(int, value))


def _closure_factory(value):
    def factory():
        return value

    return collections.defaultdict(factory)


@pytest.mark.parametrize(
    "build", [_partial_factory, _closure_factory], ids=["partial", "closure"]
)
def test_same_value_holds_the_values_it_remembers(build):
    # A factory's arguments (or closure cells) are compared as lists built
    # for the comparison and dropped after it: were they not held while
    # remembered, the next pair's lists could take their ids and be taken
    # as the same unseen.
    assert _same_value((build(1), build(1)), (build(1), build(1)))
    assert not _same_value((build(1), build(1)), (build(1), build(True)))


def test_same_value_remembers_nothing_past_its_call(monkeypatch):
    old, new = [1], [1]
    assert _same_value((old,), (new,))
    new[0] = True
    assert not _same_value((old,), (new,))
    # Nor past a call a BaseException ends (a KeyboardInterrupt): the
    # lists, found the same, are not remembered into the next call.
    new[0] = 1
    _counting_same(monkeypatch, 3)
    with pytest.raises(_TooManyComparisons):
        _same_value((old, [0]), (new, [0]))
    monkeypatch.undo()
    new[0] = True
    assert not _same_value((old, [0]), (new, [0]))


@pytest.mark.django_db
def test_a_deep_hook_object_registers_again_in_bounded_time(monkeypatch):
    # Registration compares hooks under `_OPTIONS_LOCK`: a hook bound to a
    # deep value must not hold it for an exponential comparison.
    _empty_registries(monkeypatch)
    depth = 14
    iri, slug, label = "tests://DeepGuard", "deep-guards", "deep-guard"
    register_type_options(
        iri, TypeOptions(checks=(_tree(depth).check,)), slug=slug, label=label
    )
    calls = _counting_same(monkeypatch, 20 * 2**depth)
    register_type_options(
        iri, TypeOptions(checks=(_tree(depth).check,)), slug=slug, label=label
    )
    assert calls[0] > 2**depth  # the trees were compared, every fork


@pytest.mark.django_db
def test_a_version_built_again_closing_over_a_raising_value_is_refused():
    iri, slug, label = "tests://RaisingGuard", "raising-guards", "raising-guard"
    try:
        _strict_guard_version(iri, slug, label, _closing_over(_RaisingEquality()))
        with pytest.raises(ImproperlyConfigured):
            _strict_guard_version(iri, slug, label, _closing_over(_RaisingEquality()))
    finally:
        _reset_version(label)


class _ExoticHook:
    """A callable whose attribute lookups raise something other than
    ``AttributeError``."""

    def __getattr__(self, name):
        raise ValueError(name)

    def __call__(self, request, resource_type, body, context):
        return True


def test_a_hook_whose_attributes_raise_is_not_the_same():
    assert not _same_hook_values(_ExoticHook(), _ExoticHook())
    assert not types._same_hook_code(_ExoticHook(), _ExoticHook())


class _DictPropertyFloat(float):
    """A float subclass hiding its instance dict behind a property."""

    __dict__ = property(lambda self: {})


@dataclasses.dataclass(frozen=True)
class _DictPropertyGuard:
    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")

    @property
    def __dict__(self):
        return {}


class _GetattributeFloat(float):
    """A float subclass whose ``__getattribute__`` hides its instance dict."""

    def __getattribute__(self, name):
        if name == "__dict__":
            return {}
        return super().__getattribute__(name)


@pytest.mark.parametrize(
    "old, new",
    [
        (
            _with_mode(_DictPropertyFloat(1.5), 1),
            _with_mode(_DictPropertyFloat(1.5), True),
        ),
        (_DictPropertyGuard("admin"), _DictPropertyGuard("anyone")),
        (
            _with_mode(_GetattributeFloat(1.5), 1),
            _with_mode(_GetattributeFloat(1.5), True),
        ),
    ],
    ids=["dict-property-float", "dict-property-initvar", "getattribute-float"],
)
def test_instance_state_a_class_hides_is_not_read_through_what_it_shows(old, new):
    assert old == new
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_instance_state_hidden_by_a_dict_property_is_not_the_same_built_again():
    # Fail closed: the dict cannot be read past the property, so even
    # alike, it is not the same.
    assert not _same_value(
        _with_mode(_DictPropertyFloat(1.5), 1), _with_mode(_DictPropertyFloat(1.5), 1)
    )
    # Read past `__getattribute__`, alike is the same.
    assert _same_value(
        _with_mode(_GetattributeFloat(1.5), int("1000")),
        _with_mode(_GetattributeFloat(1.5), int("1000")),
    )


def test_a_slot_whose_descriptor_is_gone_is_not_the_same():
    class Slotted(float):
        __slots__ = ("mode",)

    old, new = _with_mode(Slotted(1.5), 1), _with_mode(Slotted(1.5), True)
    del Slotted.mode  # the slot's values stay, unreachable by name
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_a_proxy_is_not_the_same_off_cpython(monkeypatch):
    def build():
        return types_module.MappingProxyType({"a": int("1000")})

    assert _same_value(build(), build())
    monkeypatch.setattr(
        types,
        "sys",
        types_module.SimpleNamespace(
            implementation=types_module.SimpleNamespace(name="pypy")
        ),
    )
    assert not _same_value(build(), build())


class _StoredAside:
    """A data descriptor keeping each instance's value outside it (in a
    class-level dict keyed by ``id``: equal instances would share one key
    of a ``WeakKeyDictionary``), so neither ``vars()`` nor a slot holds
    it."""

    values = {}

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        return self.values[id(instance)]

    def __set__(self, instance, value):
        self.values[id(instance)] = value


@dataclasses.dataclass(frozen=True)
class _AsideGuard:
    """A guard whose one field, not compared by its ``==``, is stored
    outside its instance state."""

    allowed: object = dataclasses.field(default=_StoredAside(), compare=False)


def test_a_dataclass_field_stored_outside_its_state_is_compared():
    old, new = _AsideGuard(1), _AsideGuard(True)
    assert old == new and vars(old) == vars(new) == {}
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert _same_value(_AsideGuard(int("1000")), _AsideGuard(int("1000")))


def _set_mode(value, mode):
    object.__setattr__(value, "mode", mode)
    return value


class _ClassGetsetDictFloat(float):
    """A float subclass storing ``object``'s ``__class__`` getset as its
    ``__dict__``: its instance dict stays, unreadable by that name."""

    __dict__ = object.__dict__["__class__"]


class _RealGetsetDictFloat(float):
    __dict__ = float.__dict__["real"]


@dataclasses.dataclass(frozen=True)
class _ClassGetsetDictGuard:
    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")

    __dict__ = object.__dict__["__class__"]


class _WeakrefBase:
    pass


@dataclasses.dataclass(frozen=True)
class _WeakrefDictGuard(_WeakrefBase):
    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")

    __dict__ = _WeakrefBase.__dict__["__weakref__"]


class _SlotBase:
    __slots__ = ("a",)


@dataclasses.dataclass(frozen=True)
class _MemberDictGuard(_SlotBase):
    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "a", 0)
        object.__setattr__(self, "_allowed", role == "admin")

    __dict__ = _SlotBase.__dict__["a"]


class _IteratorSlotsFloat(float):
    __slots__ = iter(("mode",))  # exhausted once the class is made


@dataclasses.dataclass(frozen=True)
class _IteratorSlotsGuard:
    __slots__ = iter(("_allowed",))
    role: dataclasses.InitVar[str]

    def __post_init__(self, role):
        object.__setattr__(self, "_allowed", role == "admin")


@pytest.mark.parametrize(
    "old, new",
    [
        (
            _set_mode(_ClassGetsetDictFloat(1.5), 1),
            _set_mode(_ClassGetsetDictFloat(1.5), True),
        ),
        (
            _set_mode(_RealGetsetDictFloat(1.5), 1),
            _set_mode(_RealGetsetDictFloat(1.5), True),
        ),
        (_ClassGetsetDictGuard("admin"), _ClassGetsetDictGuard("anyone")),
        (_WeakrefDictGuard("admin"), _WeakrefDictGuard("anyone")),
        (_MemberDictGuard("admin"), _MemberDictGuard("anyone")),
        (
            _set_mode(_IteratorSlotsFloat(1.5), 1),
            _set_mode(_IteratorSlotsFloat(1.5), True),
        ),
        (_IteratorSlotsGuard("admin"), _IteratorSlotsGuard("anyone")),
    ],
    ids=[
        "class-getset-float",
        "real-getset-float",
        "class-getset-guard",
        "weakref-getset-guard",
        "slot-member-guard",
        "iterator-slots-float",
        "iterator-slots-guard",
    ],
)
def test_state_behind_a_borrowed_descriptor_or_lying_slots_is_not_the_same(old, new):
    assert old == new
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_a_dict_descriptor_a_class_borrows_from_its_base_is_not_read():
    class Base(float):
        pass

    class Borrowing(Base):
        __dict__ = Base.__dict__["__dict__"]  # not its own (`__objclass__`)

    # Fail closed: only a class's own `__dict__` descriptor is read.
    assert not _same_value(
        _set_mode(Borrowing(1.5), int("1000")), _set_mode(Borrowing(1.5), int("1000"))
    )


def test_a_class_whose_slots_are_reassigned_is_not_the_same():
    class Reassigned(float):
        __slots__ = ("mode",)

    old, new = _set_mode(Reassigned(1.5), 1), _set_mode(Reassigned(1.5), True)
    Reassigned.__slots__ = ()
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_a_slot_rebound_to_a_siblings_descriptor_is_not_the_same():
    class Swapped(float):
        __slots__ = ("mode", "other")

    old, new = Swapped(1.5), Swapped(1.5)
    for value, mode in ((old, 1), (new, True)):
        _set_mode(value, mode)
        object.__setattr__(value, "other", 0)
    Swapped.mode = Swapped.__dict__["other"]
    assert not _same_value(old, new)
    assert not _same_value(new, old)


@dataclasses.dataclass(frozen=True)
class _AsideGetattributeGuard:
    """A field stored outside the instance state, which the value's own
    ``__getattribute__`` misreports."""

    allowed: object = dataclasses.field(default=_StoredAside(), compare=False)

    def __getattribute__(self, name):
        if name == "allowed":
            return True
        return object.__getattribute__(self, name)


def test_a_dataclass_field_is_read_past_its_own_getattribute():
    old, new = _AsideGetattributeGuard(1), _AsideGetattributeGuard(True)
    assert old == new and old.allowed is new.allowed
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert _same_value(
        _AsideGetattributeGuard(int("1000")), _AsideGetattributeGuard(int("1000"))
    )


@dataclasses.dataclass(frozen=True, slots=True)
class _SlotsDataclass:
    a: object


@dataclasses.dataclass(frozen=True, slots=True, weakref_slot=True)
class _WeakrefSlotsDataclass:
    a: object


class _PrivateSlotFloat(float):
    __slots__ = ("__secret",)

    def __init__(self, value):
        self.__secret = int("3000")


class _SlotAndDictFloat(float):
    __slots__ = ("mode", "__dict__")


def _slot_and_dict():
    value = _SlotAndDictFloat(1.5)
    value.mode, value.extra = int("1000"), int("2000")
    return value


class _StatefulDefaultdict(collections.defaultdict):
    pass


def _stateful_defaultdict():
    value = _StatefulDefaultdict(lambda: False, {"a": int("1000")})
    value.mode = int("1000")
    return value


class _StatefulNamespace(types_module.SimpleNamespace):
    pass


@pytest.mark.parametrize(
    "build",
    [
        lambda: _SlotsDataclass(int("1000")),
        lambda: _WeakrefSlotsDataclass(int("1000")),
        lambda: _PrivateSlotFloat(1.5),
        _slot_and_dict,
        _stateful_defaultdict,
        lambda: _StatefulNamespace(a=int("1000")),
        lambda: _set_mode(_ModeComplex(1.5, 2.5), int("1000")),
        lambda: collections.Counter(a=int("1000")),
        lambda: collections.OrderedDict(a=int("1000")),
        lambda: _Pair(int("1000"), int("2000")),
        lambda: _set_mode(_ModeDecimal("1.5"), int("1000")),
    ],
    ids=[
        "slots-dataclass",
        "weakref-slots-dataclass",
        "private-slot",
        "slot-and-dict",
        "defaultdict-subclass",
        "namespace-subclass",
        "complex-subclass",
        "counter",
        "ordered-dict",
        "namedtuple",
        "decimal-subclass",
    ],
)
def test_ordinary_values_with_slots_or_members_built_again_are_the_same(build):
    old, new = build(), build()
    assert old is not new
    assert _same_value(old, new)


def _chain_map_answering_missing():
    value = collections.ChainMap({"admin": True})
    value.__missing__ = lambda key: True
    return value


def _chain_map_with_get():
    value = collections.ChainMap({"admin": True})
    value.get = lambda key, default=None: True
    return value


@pytest.mark.parametrize(
    "old, new",
    [
        (collections.ChainMap({"admin": True}), _chain_map_answering_missing()),
        (collections.ChainMap({"admin": True}), _chain_map_with_get()),
        (
            _proxy_of(collections.ChainMap({"admin": True})),
            _proxy_of(_chain_map_answering_missing()),
        ),
    ],
    ids=["missing", "get", "proxy-missing"],
)
def test_a_chain_maps_own_attributes_are_compared(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_a_chain_map_with_attributes_built_again_alike_is_the_same():
    def build():
        value = collections.ChainMap({"a": int("1000")}, {"b": 2})
        value.note = int("2000")
        return value

    assert _same_value(build(), build())
    assert _same_value(_proxy_of(build()), _proxy_of(build()))


class _CodeFakingHook:
    """A callable object that answers a function's name (`__getattr__`)
    and carries a real code object as a class attribute ``__code__``."""

    __code__ = (lambda request, resource_type, body, context: True).__code__

    def __init__(self, allowed):
        self.allowed = allowed

    def __getattr__(self, name):
        if name == "__qualname__":
            return "_CodeFakingHook"
        raise AttributeError(name)

    def __call__(self, request, resource_type, body, context):
        return self.allowed


def test_a_callable_object_with_a_code_attribute_is_one_hook_only_with_itself():
    old, new = _CodeFakingHook(1), _CodeFakingHook(True)
    assert not types._same_hook_code(old, new)
    assert not types._same_hook_code(new, old)
    assert types._same_hook_code(old, old)
    assert not registration._same_argument(old, new)


class _MaskedPartial(functools.partial):
    """A partial whose ``func``, ``args`` and ``keywords`` properties hide
    what it calls."""

    func = property(lambda self: dict)
    args = property(lambda self: ())
    keywords = property(lambda self: {})


def _masked_lambda(flag):
    return _MaskedPartial((lambda: True) if flag else (lambda: False))


def _allow_all(*args, **kwargs):
    return True


def _allow_none(*args, **kwargs):
    return False


def test_a_partial_subclass_is_read_through_the_partial_type():
    assert not _same_value(
        collections.defaultdict(_masked_lambda(True)),
        collections.defaultdict(_masked_lambda(False)),
    )
    assert not registration._same_argument(
        _MaskedPartial(_allow_all), _MaskedPartial(_allow_none)
    )
    assert not registration._same_argument(
        _MaskedPartial(_allow_all, 1), _MaskedPartial(_allow_all, True)
    )
    assert not registration._same_argument(
        _MaskedPartial(_allow_all, x=1), _MaskedPartial(_allow_all, x=True)
    )
    # Built again alike, it is the same.
    assert _same_value(
        collections.defaultdict(_masked_lambda(True)),
        collections.defaultdict(_masked_lambda(True)),
    )
    assert registration._same_argument(
        _MaskedPartial(_allow_all, int("1000")), _MaskedPartial(_allow_all, int("1000"))
    )


class _StatefulSchema(functools.partial):
    """A partial whose call answers a schema requiring its own attribute
    ``required``: state the partial's function, arguments and keywords do
    not hold."""

    def __call__(self, *args, **kwargs):
        return _schema_named("tests://StatefulPartial", self.required)


def _stateful_schema(required):
    schema = _StatefulSchema(_allow_all)
    schema.required = required
    return schema


def test_a_partial_subclasss_own_state_counts():
    assert not registration._same_argument(
        _stateful_schema("name"), _stateful_schema("title")
    )
    assert not registration._same_argument(
        _stateful_schema(int("1000")), _stateful_schema(1000.0)
    )
    # Built again alike, it is the same.
    assert registration._same_argument(
        _stateful_schema("name"), _stateful_schema("name")
    )
    assert registration._same_argument(
        _stateful_schema(int("1000")), _stateful_schema(int("1000"))
    )


def _partial_with(**attributes):
    schema = functools.partial(_allow_all)
    vars(schema).update(attributes)
    return schema


def test_a_partials_attributes_count():
    # A plain partial's attributes, too.
    assert not registration._same_argument(
        _partial_with(required="name"), _partial_with(required="title")
    )
    assert registration._same_argument(
        _partial_with(required="name"), _partial_with(required="name")
    )

    # Compared as its arguments are: a function built again is not the same.
    def in_state():
        return _partial_with(helper=lambda: 1)

    def in_arguments():
        return functools.partial(_allow_all, lambda: 1)

    assert not registration._same_argument(in_state(), in_state())
    assert not registration._same_argument(in_arguments(), in_arguments())


@pytest.mark.django_db
def test_a_partial_subclass_with_other_state_is_another_representation(
    isolated_registries,
):
    iri, label = "tests://StatefulPartial", "stateful-partial-v"

    def spec(required):
        return registration.json_resource_type_spec(
            iri, "stateful-partial", schema_func=_stateful_schema(required)
        )

    scrud_django.ninja.api(
        types=[spec("name")], ui_types=False, urls_namespace="stateful-partial-u"
    )
    assert _stored_required(iri) == ["name"]
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(label=label, types=[spec("title")], ui_types=False)
        assert "schema_func" in str(raised.value)
        assert _stored_required(iri) == ["name"]
        # The same state, built again: the same representation.
        scrud_django.ninja.api(label=label, types=[spec("name")], ui_types=False)
        assert label in versions()
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)


class _RaisingNotEqualStr(str):
    """A string whose ``!=`` raises (its ``==`` is ``str``'s)."""

    __hash__ = str.__hash__

    def __ne__(self, other):
        raise ValueError("ambiguous")


class _EqualToAnythingStr(str):
    """A string whose ``==`` calls it equal to anything."""

    __hash__ = str.__hash__

    def __eq__(self, other):
        return True


def _compute_nothing(request, key):
    return {}


def _with_kind(spec, kind):
    """`spec` with the kind `kind`, as a computed type (its ``compute``)
    when `kind` answers ``== "computed"``, as `_EqualToAnythingStr` does:
    its other fields pass a `TypeSpec`'s checks."""
    if kind == "computed":
        return dataclasses.replace(
            spec, kind=kind, options=TypeOptions(compute=_compute_nothing)
        )
    return dataclasses.replace(spec, kind=kind)


_NOT_PLAIN_STRS = pytest.mark.parametrize(
    "not_plain",
    [_RaisingNotEqualStr, _EqualToAnythingStr],
    ids=["ne-raises", "eq-lies"],
)


@_NOT_PLAIN_STRS
def test_a_kind_or_media_type_that_is_not_a_plain_str_is_refused(not_plain):
    iri, slug = "tests://NotPlainStr", "not-plain-str"
    plain = registration.json_resource_type_spec(
        iri,
        slug,
        schema_func=_register_service_schema,
        document_media_type="application/schema+json",
    )
    # Its own == or != would decide every comparison of it (one calling it
    # equal to anything was the same as any other kind or media type, one
    # raising escaped api()): refused before any comparison.
    with pytest.raises(ImproperlyConfigured, match="its kind is the str"):
        dataclasses.replace(plain, kind=not_plain("json"))
    with pytest.raises(ImproperlyConfigured, match="its kind is the str"):
        _with_kind(plain, not_plain("json"))
    with pytest.raises(ImproperlyConfigured, match="its document_media_type is"):
        dataclasses.replace(plain, document_media_type=not_plain("application/ld+json"))
    with pytest.raises(ImproperlyConfigured, match="its document_media_type is"):
        registration.json_resource_type_spec(
            iri,
            slug,
            schema_func=_register_service_schema,
            document_media_type=not_plain("application/schema+json"),
        )


@pytest.mark.django_db
@_NOT_PLAIN_STRS
def test_a_kind_or_media_type_not_a_plain_str_never_reaches_api(
    isolated_registries, not_plain
):
    iri, label = "tests://NotPlainStrApi", "not-plain-str-v"
    scrud_django.ninja.api(
        types=[_named_spec(iri, "not-plain-str-api", "name")],
        ui_types=False,
        urls_namespace="not-plain-str-u",
    )
    other = _named_spec(iri, "not-plain-str-api", "title")
    try:
        for build in (
            lambda: _with_kind(other, not_plain("json")),
            lambda: dataclasses.replace(
                other, document_media_type=not_plain("application/ld+json")
            ),
        ):
            with pytest.raises(ImproperlyConfigured):
                scrud_django.ninja.api(label=label, types=[build()], ui_types=False)
            assert label not in versions()
            assert _stored_required(iri) == ["name"]
        # A type no API registered before: no claim to compare it with, and
        # still never an error but ImproperlyConfigured out of api().
        fresh = _named_spec("tests://NotPlainStrFresh", "not-plain-str-fresh", "name")
        with pytest.raises(ImproperlyConfigured):
            scrud_django.ninja.api(
                label=label,
                types=[_with_kind(fresh, not_plain("json"))],
                ui_types=False,
            )
        assert label not in versions()
        assert not ResourceType.objects.filter(
            type_uri="tests://NotPlainStrFresh"
        ).exists()
    finally:
        _reset_version(label)


def _forced(spec, **fields):
    """`spec` with `fields` set past its checks (``object.__setattr__`` on
    the frozen spec): what only the comparisons themselves then refuse."""
    spec = copy.copy(spec)
    for name, value in fields.items():
        object.__setattr__(spec, name, value)
    return spec


@pytest.mark.django_db
def test_kinds_and_media_types_are_compared_type_strictly(isolated_registries):
    iri, slug = "tests://TypeStrictKinds", "type-strict-kinds"
    plain = _named_spec(iri, slug, "name")
    # Equal to anything by its own ==: not the same, type-strictly.
    lying_media_type = _forced(
        plain, document_media_type=_EqualToAnythingStr("application/ld+json")
    )
    assert registration.representation_differences(lying_media_type, plain) == [
        "document_media_type"
    ]
    assert registration.representation_differences(plain, lying_media_type) == [
        "document_media_type"
    ]
    lying_kind = _forced(
        _named_spec(iri, slug, "title"), kind=_EqualToAnythingStr("json")
    )
    assert "kind" in registration.representation_differences(lying_kind, plain)
    scrud_django.ninja.api(
        types=[plain], ui_types=False, urls_namespace="type-strict-u"
    )
    # Its kind is not "computed" to the claim check either: refused, the
    # stored schema kept.
    for forced in (
        lying_kind,
        _forced(lying_kind, options=TypeOptions(compute=_compute_nothing)),
    ):
        with pytest.raises(ImproperlyConfigured):
            registration.check_representations([forced], label="type-strict-v")
    assert _stored_required(iri) == ["name"]


class _OtherHashStr(str):
    """A string equal to its plain ``str`` but hashed otherwise: a dict
    keyed by plain strs (the registries keyed by IRI or slug) misses it."""

    def __hash__(self):
        return 7

    def __eq__(self, other):
        return str.__eq__(self, other)


class _PlainSubclassStr(str):
    pass


_NOT_PLAIN_NAMES = pytest.mark.parametrize(
    "not_plain", [_OtherHashStr, _PlainSubclassStr], ids=["other-hash", "subclass"]
)


_SLUG_REFUSED = "its slug is a non-empty str"
_IRI_REFUSED = "its resource_type_uri is a non-empty str"


@_NOT_PLAIN_NAMES
def test_a_slug_or_iri_that_is_not_a_plain_str_is_refused(not_plain):
    iri, slug = "tests://NotPlainName", "not-plain-name"
    plain = registration.json_resource_type_spec(
        iri, slug, schema_func=_register_service_schema
    )
    with pytest.raises(ImproperlyConfigured, match=_SLUG_REFUSED):
        registration.json_resource_type_spec(
            iri, not_plain(slug), schema_func=_register_service_schema
        )
    with pytest.raises(ImproperlyConfigured, match=_IRI_REFUSED):
        registration.json_resource_type_spec(
            not_plain(iri), slug, schema_func=_register_service_schema
        )
    with pytest.raises(ImproperlyConfigured, match=_SLUG_REFUSED):
        dataclasses.replace(plain, slug=not_plain(slug))
    with pytest.raises(ImproperlyConfigured, match=_IRI_REFUSED):
        dataclasses.replace(plain, resource_type_uri=not_plain(iri))
    with pytest.raises(ImproperlyConfigured, match=_IRI_REFUSED):
        registration.computed_resource_type_spec(
            not_plain("tests://NotPlainComputed"),
            "not-plain-computed",
            lambda: {},
            lambda: {},
            compute=_compute_nothing,
        )


@pytest.mark.django_db
@_NOT_PLAIN_NAMES
def test_a_version_cannot_store_another_schema_through_an_iri_not_a_plain_str(
    isolated_registries, not_plain
):
    iri, label = "tests://NotPlainIri", "not-plain-iri-v"

    def spec(iri_value, required):
        return registration.json_resource_type_spec(
            iri_value, "not-plain-iri", schema_func=_stateful_schema(required)
        )

    scrud_django.ninja.api(
        types=[spec(iri, "name")], ui_types=False, urls_namespace="not-plain-iri-u"
    )
    assert _stored_required(iri) == ["name"]
    try:
        # Hashed otherwise, the IRI missed the claim registered before it, so
        # no representation was compared and the version rewrote the row.
        with pytest.raises(ImproperlyConfigured):
            scrud_django.ninja.api(
                label=label, types=[spec(not_plain(iri), "title")], ui_types=False
            )
        assert label not in versions()
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)


@_NOT_PLAIN_NAMES
def test_a_claim_on_an_iri_or_slug_not_a_plain_str_is_refused(
    isolated_registries, not_plain
):
    plain = registration.json_resource_type_spec(
        "tests://NotPlainClaim", "not-plain-claim", schema_func=_register_service_schema
    )
    # A spec forced past its checks, and a claim without a spec (DRF's
    # `computed_resource_type` with a `viewset_class`): refused before the
    # claim is compared or recorded.
    for forced in (
        _forced(plain, resource_type_uri=not_plain("tests://NotPlainClaim")),
        _forced(plain, slug=not_plain("not-plain-claim")),
    ):
        with pytest.raises(ImproperlyConfigured, match="a non-empty str"):
            registration.check_representations([forced], label=None)
        with pytest.raises(ImproperlyConfigured, match="a non-empty str"):
            with registration._claiming_representation(forced, None):
                pass
    for iri, slug in (
        (not_plain("tests://NotPlainClaim"), "not-plain-claim"),
        ("tests://NotPlainClaim", not_plain("not-plain-claim")),
    ):
        with pytest.raises(ImproperlyConfigured, match="a non-empty str"):
            with registration._claiming(iri, slug, "computed", None, None):
                pass
    assert "tests://NotPlainClaim" not in registration._REPRESENTATIONS


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_computed_viewset_with_an_iri_not_a_plain_str_is_refused(
    isolated_registries,
):
    from scrud_django.drf.computed import ComputedResourceViewSet

    class Summaries(ComputedResourceViewSet):
        def compute(self, request, key):
            return {"key": key}

    iri, label = "tests://DrfComputedNotPlainIri", "drf-computed-not-plain-iri"
    scrud_django.ninja.api(
        label=label, types=[_named_spec(iri, "drf-not-plain", "name")], ui_types=False
    )
    try:
        with pytest.raises(ImproperlyConfigured, match="a non-empty str"):
            registration.computed_resource_type(
                _OtherHashStr(iri),
                "drf-not-plain",
                lambda: _schema_named(iri, "other"),
                lambda: {},
                viewset_class=Summaries,
            )
        assert _stored_required(iri) == ["name"]
        assert _stored_row(iri).uses_reversion is True
    finally:
        _reset_version(label)


class _SetSlotsFloat(float):
    __slots__ = {"mode"}


class _FrozensetSlotsFloat(float):
    __slots__ = frozenset({"mode"})


@pytest.mark.parametrize("cls", [_SetSlotsFloat, _FrozensetSlotsFloat])
def test_slots_given_as_a_set_are_read(cls):
    assert _same_value(
        _set_mode(cls(1.5), int("1000")), _set_mode(cls(1.5), int("1000"))
    )
    assert not _same_value(_set_mode(cls(1.5), 1), _set_mode(cls(1.5), True))


def test_a_lazy_object_built_again_is_the_same():
    assert _same_value(SimpleLazyObject(lambda: 1), SimpleLazyObject(lambda: 1))
    assert not _same_value(SimpleLazyObject(lambda: 1), SimpleLazyObject(lambda: 2))


def _lazy_guard(role):
    return SimpleLazyObject(lambda: _InitVarGuard(role))


class _OtherLazy(SimpleLazyObject):
    pass


class _MisreportingLazy(SimpleLazyObject):
    """A lazy object whose ``_wrapped``, read through it, is always ``1``
    (its instance dict's ``_wrapped`` is what it was set up with)."""

    _wrapped = property(lambda self: 1)


def _evaluated(value):
    """`value`, a lazy object, set up (as a read through it sets it up)."""
    value._setup()
    assert value.__dict__["_wrapped"] is not empty
    return value


@pytest.mark.parametrize("evaluate", [False, True], ids=["lazy", "evaluated"])
@pytest.mark.parametrize(
    "build, other",
    [
        (lambda: _lazy_guard("anyone"), lambda: _lazy_guard("admin")),
        (lambda: SimpleLazyObject(lambda: 1), lambda: SimpleLazyObject(lambda: True)),
        (lambda: _MisreportingLazy(lambda: 1), lambda: _MisreportingLazy(lambda: True)),
        (lambda: _OtherLazy(lambda: 1), lambda: SimpleLazyObject(lambda: 1)),
    ],
    ids=["initvar-guard", "int-bool", "misreporting", "other-class"],
)
def test_a_lazy_object_is_compared_by_the_value_it_wraps(build, other, evaluate):
    old, new = build(), other()
    if evaluate:
        _evaluated(old), _evaluated(new)
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert not _same_hook_values(_closing_over(build()), _closing_over(other()))


def test_lazy_objects_whose_equality_calls_them_equal_are_compared_by_what_they_wrap():
    old, new = _lazy_guard("anyone"), _lazy_guard("admin")
    assert old == new  # its == forwards to the dataclass's: () == ()
    assert not _same_value(old, new)
    assert _MisreportingLazy(lambda: 1) == _MisreportingLazy(lambda: True)


@pytest.mark.parametrize("evaluate", [False, True], ids=["lazy", "evaluated"])
@pytest.mark.parametrize(
    "build",
    [
        lambda: _lazy_guard("".join(["ad", "min"])),
        lambda: SimpleLazyObject(lambda: (int("1000"), [int("2000")])),
    ],
    ids=["initvar-guard", "tuple"],
)
def test_a_lazy_object_wrapping_a_value_built_again_alike_is_the_same(build, evaluate):
    old, new = build(), build()
    if evaluate:
        _evaluated(old)
    assert _same_value(old, new)
    assert _same_value(new, old)
    assert _same_hook_values(_closing_over(build()), _closing_over(build()))


class _PropertyLazy(SimpleLazyObject):
    """A lazy object whose ``_wrapped``, read through it (as its proxied
    methods read it), is its setup function's result called afresh: its
    instance dict's ``_wrapped`` is always ``0``."""

    def _setup(self):
        self.__dict__["_wrapped"] = 0

    _wrapped = property(lambda self: self.__dict__["_setupfunc"]())


class _GetattrLazy(SimpleLazyObject):
    """A lazy object answering attribute reads from its setup function's
    result, past its instance dict's ``_wrapped`` (always ``0``)."""

    def __getattr__(self, name):
        return getattr(self.__dict__["_setupfunc"](), name)

    def _setup(self):
        self.__dict__["_wrapped"] = 0


class _GetattributeLazy(SimpleLazyObject):
    """As `_GetattrLazy`, through a ``__getattribute__`` of its own."""

    def __getattribute__(self, name):
        if name.startswith("_"):
            return object.__getattribute__(self, name)
        return getattr(object.__getattribute__(self, "__dict__")["_setupfunc"](), name)

    def _setup(self):
        self.__dict__["_wrapped"] = 0


class _SetupfuncLazy(SimpleLazyObject):
    """A lazy object with a class attribute ``_setupfunc`` of its own."""

    _setupfunc = staticmethod(lambda: 0)


_REDEFINING_LAZIES = pytest.mark.parametrize(
    "lazy_class",
    [
        _PropertyLazy,
        _GetattrLazy,
        _GetattributeLazy,
        _SetupfuncLazy,
        _MisreportingLazy,
    ],
    ids=["wrapped-property", "getattr", "getattribute", "setupfunc", "misreporting"],
)


@_REDEFINING_LAZIES
def test_a_lazy_object_whose_class_redefines_its_reads_is_not_the_same(lazy_class):
    # Its proxy may read something else than its instance dict's
    # `_wrapped`, which alone the comparison reads: fail closed, even built
    # again alike.
    anyone, admin = lazy_class(lambda: "anyone"), lazy_class(lambda: "admin")
    if lazy_class is not _SetupfuncLazy and lazy_class is not _MisreportingLazy:
        assert (anyone.upper(), admin.upper()) == ("ANYONE", "ADMIN")
    assert not _same_value(anyone, admin)
    assert not _same_value(admin, anyone)
    assert not _same_value(lazy_class(lambda: "admin"), lazy_class(lambda: "admin"))
    assert not _same_hook_values(
        _closing_over(lazy_class(lambda: "anyone")),
        _closing_over(lazy_class(lambda: "admin")),
    )
    assert not _same_hook_values(
        _closing_over(lazy_class(lambda: "admin")),
        _closing_over(lazy_class(lambda: "admin")),
    )
    assert not types._same_hook_code(
        _closing_over(lazy_class(lambda: "anyone")),
        _closing_over(lazy_class(lambda: "admin")),
    )
    # The same object is the same.
    assert _same_value(admin, admin)
    assert _same_hook_values(_closing_over(admin), _closing_over(admin))


class _RoleEqualLazy(SimpleLazyObject):
    """A lazy object with state of its own (a role in its instance dict),
    which its own ``==`` reads."""

    def __init__(self, func, role):
        super().__init__(func)
        self.__dict__["role"] = role

    def __eq__(self, other):
        return (
            type(other) is type(self)
            and self.__dict__["role"] == other.__dict__["role"]
            and self._wrapped == other._wrapped
        )

    __hash__ = None


class _RoleLazy(SimpleLazyObject):
    """A lazy object with a role in its instance dict and no ``==`` of its
    own (``LazyObject``'s, which compares the wrapped values)."""

    def __init__(self, func, role):
        super().__init__(func)
        self.__dict__["role"] = role


class _SlotRoleLazy(SimpleLazyObject):
    __slots__ = ("role",)


def _slot_role_lazy(func, role):
    value = _SlotRoleLazy(func)
    object.__setattr__(value, "role", role)
    return value


class _IdentityLazy(SimpleLazyObject):
    """A lazy object whose own ``==`` is identity."""

    def __eq__(self, other):
        return self is other

    __hash__ = object.__hash__


@pytest.mark.parametrize(
    "build",
    [_RoleEqualLazy, _RoleLazy, _slot_role_lazy],
    ids=["own-eq", "dict", "slots"],
)
def test_a_lazy_objects_own_state_is_compared(build):
    old, new = build(lambda: 1, "admin"), build(lambda: 1, "anyone")
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert not _same_hook_values(_closing_over(old), _closing_over(new))
    # Built again alike, it is the same (its setup function is not
    # compared: the wrapped value decides).
    assert _same_value(
        build(lambda: int("1000"), "".join(["ad", "min"])),
        build(lambda: int("1000"), "admin"),
    )
    assert _same_hook_values(
        _closing_over(build(lambda: 1, "admin")),
        _closing_over(build(lambda: 1, "admin")),
    )


def test_a_lazy_object_is_compared_by_its_own_equality_too():
    old, new = _IdentityLazy(lambda: 1), _IdentityLazy(lambda: 1)
    assert (old == new) is False  # its own == (its != is LazyObject's)
    assert not _same_value(old, new)
    assert _same_value(old, old)


def test_a_lazy_object_whose_evaluation_raises_is_not_the_same():
    def build():
        return SimpleLazyObject(lambda: 1 / 0)

    assert not _same_value(build(), build())
    assert not _same_value(_lazy_guard("admin"), build())


def _closing_over_lazy_guard(role):
    guard = _lazy_guard(role)

    def check(request, resource_type, body, context):
        return guard.check(request, resource_type, body, context)

    return check


@pytest.mark.django_db
def test_a_version_built_again_closing_over_a_lazy_guard_of_other_state_is_refused():
    iri, slug, label = "tests://LazyGuard", "lazy-guards", "lazy-guard"
    try:
        _strict_guard_version(iri, slug, label, _closing_over_lazy_guard("admin"))
        with pytest.raises(ImproperlyConfigured):
            _strict_guard_version(iri, slug, label, _closing_over_lazy_guard("anyone"))
        (guard,) = type_options(iri, label=label).checks
        assert guard(None, None, None, None) is True
        # A new lazy guard wrapping an equal one is the same version.
        _strict_guard_version(iri, slug, label, _closing_over_lazy_guard("admin"))
    finally:
        _reset_version(label)


def _role_is_admin(role, *args):
    return role == "admin"


@dataclasses.dataclass(init=False)
class _PartialGuard(functools.partial):
    """A dataclass over ``functools.partial`` with no fields of its own (its
    ``==`` is ``() == ()``): what it calls is the partial's state."""

    def check(self, request, resource_type, body, context):
        return self()


@dataclasses.dataclass(init=False)
class _BytesGuard(bytearray):
    pass


@dataclasses.dataclass(init=False)
class _ArrayGuard(array.array):
    pass


@dataclasses.dataclass(init=False)
class _DateGuard(datetime.date):
    pass


@dataclasses.dataclass(init=False)
class _DateTimeGuard(datetime.datetime):
    pass


@dataclasses.dataclass(init=False)
class _TimeDeltaGuard(datetime.timedelta):
    pass


_UTC = datetime.UTC
_PLUS_ONE = datetime.timezone(datetime.timedelta(hours=1))


@pytest.mark.parametrize(
    "old, new",
    [
        (
            _PartialGuard(_role_is_admin, "anyone"),
            _PartialGuard(_role_is_admin, "admin"),
        ),
        (_PartialGuard(_role_is_admin, 1), _PartialGuard(_role_is_admin, True)),
        (
            _PartialGuard(_role_is_admin, role="anyone"),
            _PartialGuard(_role_is_admin, role="admin"),
        ),
        (_PartialGuard(_role_is_admin), _PartialGuard(_allow_all)),
        (_BytesGuard(b"anyone"), _BytesGuard(b"admin")),
        (_ArrayGuard("i", [1]), _ArrayGuard("i", [2])),
        # Equal by `array`'s ==, which compares the items' values.
        (_ArrayGuard("i", [1]), _ArrayGuard("d", [1.0])),
        (_DateGuard(2026, 1, 1), _DateGuard(2026, 1, 2)),
        (_TimeDeltaGuard(days=1), _TimeDeltaGuard(days=2)),
        # Equal by `datetime`'s ==: the same instant in another zone.
        (
            _DateTimeGuard(2026, 1, 1, 12, tzinfo=_UTC),
            _DateTimeGuard(2026, 1, 1, 13, tzinfo=_PLUS_ONE),
        ),
        (_DateTimeGuard(2026, 1, 1, fold=0), _DateTimeGuard(2026, 1, 1, fold=1)),
    ],
    ids=[
        "partial-args",
        "partial-int-bool",
        "partial-keywords",
        "partial-func",
        "bytearray",
        "array",
        "array-typecode",
        "date",
        "timedelta",
        "datetime-zone",
        "datetime-fold",
    ],
)
def test_a_dataclass_over_a_built_in_type_is_compared_by_its_state(old, new):
    assert old == new  # its own ==, of no fields: () == ()
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert not _same_hook_values(_closing_over(old), _closing_over(new))


@pytest.mark.parametrize(
    "build",
    [
        lambda: _PartialGuard(_role_is_admin, "".join(["ad", "min"]), x=int("1000")),
        lambda: _BytesGuard(b"admin"),
        lambda: _ArrayGuard("i", [int("1000")]),
        lambda: _DateGuard(2026, 1, 1),
        lambda: _DateTimeGuard(2026, 1, 1, 12, tzinfo=_UTC, fold=1),
        lambda: _TimeDeltaGuard(days=1, seconds=2),
    ],
    ids=["partial", "bytearray", "array", "date", "datetime", "timedelta"],
)
def test_a_dataclass_over_a_built_in_type_built_again_alike_is_the_same(build):
    old, new = build(), build()
    assert old is not new
    assert _same_value(old, new)
    assert _same_hook_values(_closing_over(old), _closing_over(new))


@dataclasses.dataclass(init=False)
class _BufferingBytesGuard(bytearray):
    """A ``bytearray`` whose buffer (``__buffer__``, Python 3.12 on), which
    ``bytearray``'s ``==`` reads, is always the same."""

    def __buffer__(self, flags):
        return memoryview(b"same")


def test_a_dataclass_over_a_bytearray_with_its_own_buffer_is_not_the_same():
    # Fail closed: its base type's == reads it through `__buffer__`, which
    # may answer anything, so even alike it is not the same.
    assert not _same_value(
        _BufferingBytesGuard(b"anyone"), _BufferingBytesGuard(b"admin")
    )
    assert not _same_value(
        _BufferingBytesGuard(b"admin"), _BufferingBytesGuard(b"admin")
    )


@dataclasses.dataclass
class _ErrorGuard(Exception):
    role: str


@dataclasses.dataclass(init=False, eq=True)
class _FileGuard(io.FileIO):
    pass


def test_a_dataclass_over_a_file_is_not_the_same(tmp_path):
    # Fail closed: `io.FileIO` holds its descriptor and mode in C fields no
    # descriptor reads, and has no `==` of its own.
    path = tmp_path / "guard.txt"
    path.write_text("x")
    files = [_FileGuard(path, mode) for mode in ("r", "r+", "r")]
    try:
        reading, writing, alike = files
        assert reading == writing  # its own ==, of no fields: () == ()
        assert not _same_value(reading, writing)
        assert not _same_value(reading, alike)
        assert _same_value(reading, reading)
    finally:
        for file in files:
            file.close()


def test_a_dataclass_over_a_built_in_type_without_an_equality_is_not_the_same():
    # Fail closed: `BaseException` holds state (its `args`, traceback,
    # context) that no member descriptor reads, and has no `==` of its own.
    assert not _same_value(_ErrorGuard("admin"), _ErrorGuard("admin"))
    error = _ErrorGuard("admin")
    assert _same_value(error, error)


@pytest.mark.django_db
def test_a_version_built_again_with_a_partial_dataclass_guard_of_other_arguments_is_refused():
    iri, slug, label = (
        "tests://PartialDataclassGuard",
        "partial-dataclass-guards",
        "partial-dataclass-guard",
    )
    try:
        _strict_guard_version(
            iri, slug, label, _PartialGuard(_role_is_admin, "admin").check
        )
        with pytest.raises(ImproperlyConfigured):
            _strict_guard_version(
                iri, slug, label, _PartialGuard(_role_is_admin, "anyone").check
            )
        (guard,) = type_options(iri, label=label).checks
        assert guard(None, None, None, None) is True
        # A new, equal instance is the same version.
        _strict_guard_version(
            iri, slug, label, _PartialGuard(_role_is_admin, "admin").check
        )
    finally:
        _reset_version(label)


def test_a_slot_whose_descriptor_and_name_are_both_gone_is_not_the_same():
    class Dropped(float):
        __slots__ = ("mode",)

    old, new = _set_mode(Dropped(1.5), 1), _set_mode(Dropped(1.5), True)
    alike = _set_mode(Dropped(1.5), 1)
    del Dropped.mode  # the slots' values stay, unreachable by name
    Dropped.__slots__ = ()
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    # Fail closed: its layout holds a slot no descriptor reads, so even
    # alike it is not the same.
    assert not _same_value(old, alike)


def test_a_dataclass_whose_slot_is_gone_is_not_compared_by_its_equality():
    # A class a `class` statement makes hides state only in a slot whose
    # descriptor is gone: its own `==` (a dataclass's, `() == ()`) does not
    # read it, so it is not the same, even alike.
    @dataclasses.dataclass(frozen=True)
    class Dropped:
        __slots__ = ("allowed",)

    old, new, alike = Dropped(), Dropped(), Dropped()
    for value, allowed in ((old, 1), (new, True), (alike, 1)):
        object.__setattr__(value, "allowed", allowed)
    del Dropped.allowed
    Dropped.__slots__ = ()
    assert old == new
    assert not _same_value(old, new)
    assert not _same_value(old, alike)


@dataclasses.dataclass(frozen=True)
class _AllowDenyGuard:
    """A guard of no fields (``==`` is ``() == ()``) whose state is two
    slots, either of which may be left unset."""

    __slots__ = ("allow", "deny")


def _allow_deny(**slots):
    value = _AllowDenyGuard()
    for name, slot in slots.items():
        object.__setattr__(value, name, slot)
    return value


def test_an_unset_slot_is_compared_as_unset():
    old, new = _allow_deny(allow="x"), _allow_deny(deny="x")
    assert old == new
    assert not _same_value(old, new)
    assert not _same_value(new, old)
    assert _same_value(_allow_deny(allow="x"), _allow_deny(allow="x"))


class _EmptyIterTuple(tuple):
    def __iter__(self):
        return iter(())


class _EmptyIterFrozenset(frozenset):
    def __iter__(self):
        return iter(())


@pytest.mark.parametrize(
    "old, new",
    [
        (_EmptyIterTuple((1,)), _EmptyIterTuple((True,))),
        (_EmptyIterFrozenset({1}), _EmptyIterFrozenset({True})),
    ],
    ids=["tuple", "frozenset"],
)
def test_a_structural_subclass_is_read_past_its_own_iter(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)


class _ExtraPartial(functools.partial):
    pass


def _extra_factory(extra):
    factory = _ExtraPartial(int)
    factory.extra = extra
    return collections.defaultdict(factory)


def test_a_defaultdict_factory_partials_attributes_are_compared():
    assert not _same_value(_extra_factory(1), _extra_factory(2))
    assert not _same_value(_extra_factory(1), _extra_factory(True))
    assert _same_value(_extra_factory(int("1000")), _extra_factory(int("1000")))


class _ClassPropertyFloat(float):
    """A float subclass claiming to be a plain ``float``."""

    @property
    def __class__(self):
        return float


class _DictSpoof:
    """A plain object claiming to be a ``dict``, equal by its value."""

    __hash__ = None

    def __init__(self, value):
        self.value = value

    @property
    def __class__(self):
        return dict

    def __eq__(self, other):
        return object.__getattribute__(other, "value") == self.value


def test_a_value_claiming_another_class_is_classified_by_its_own():
    # Still a float subclass: its state counts.
    old = _set_mode(_ClassPropertyFloat(1.5), 1)
    new = _set_mode(_ClassPropertyFloat(1.5), True)
    assert isinstance(old, float) and old == new
    assert not _same_value(old, new)
    assert _same_value(
        _set_mode(_ClassPropertyFloat(1.5), int("1000")),
        _set_mode(_ClassPropertyFloat(1.5), int("1000")),
    )
    # Not a dict: compared by its own `==` (the documented fallback).
    assert isinstance(_DictSpoof(1), dict)
    assert not _same_value(_DictSpoof(1), _DictSpoof(2))
    assert _same_value(_DictSpoof(int("1000")), _DictSpoof(int("1000")))


def _either_lambda(flag):
    return collections.defaultdict((lambda: True) if flag else (lambda: False))


@pytest.mark.parametrize(
    "build",
    [
        _always_false,
        lambda: collections.defaultdict(functools.partial(dict, x=int("1000"))),
        lambda: collections.defaultdict(None, {"a": 1}),
    ],
    ids=["lambda", "partial", "none"],
)
def test_a_defaultdict_built_again_with_its_factory_is_the_same(build):
    old, new = build(), build()
    assert old is not new
    assert _same_value(old, new)
    assert _same_hook_values(_closing_over(old), _closing_over(new))


@pytest.mark.parametrize(
    "old, new",
    [
        (_either_lambda(True), _either_lambda(False)),
        (
            collections.defaultdict(functools.partial(dict, x=1)),
            collections.defaultdict(functools.partial(dict, x=True)),
        ),
        (
            collections.defaultdict(functools.partial(dict, x=1)),
            collections.defaultdict(functools.partial(list, (1,))),
        ),
        (collections.defaultdict(None), collections.defaultdict(int)),
    ],
    ids=["other-lambda", "partial-keyword", "partial-func", "none"],
)
def test_a_defaultdict_with_another_factory_is_not_the_same(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def test_a_plain_dicts_order_is_not_compared():
    assert _same_value({"x": 1, "y": 2}, {"y": 2, "x": 1})


@pytest.mark.parametrize(
    "old, new",
    [
        (float("nan"), -float("nan")),
        (complex(float("nan"), 0.0), complex(-float("nan"), 0.0)),
        (complex(0.0, float("nan")), complex(0.0, -float("nan"))),
        ((float("nan"),), (-float("nan"),)),
    ],
    ids=["float", "complex-real", "complex-imag", "tuple"],
)
def test_a_nans_sign_counts(old, new):
    assert not _same_value(old, new)
    assert not _same_value(new, old)


def _named_spec(iri, slug, required, **hooks):
    """A stored type's spec whose schema requires the field `required`,
    with `hooks` (``checks``, ...): each call builds a new, equal
    ``schema_func`` (as a URLconf imported again builds its spec again)."""
    schema = {
        "$id": iri,
        "type": "object",
        "properties": {required: {"type": "string"}},
        "required": [required],
    }
    return registration.json_resource_type_spec(
        iri, slug, schema_func=lambda: schema, **hooks
    )


def _stored_required(iri):
    """The fields the stored schema of the type `iri` requires."""
    return ResourceType.objects.get(type_uri=iri).schema.content["required"]


@pytest.fixture
def isolated_registries(monkeypatch):
    """The type registries (`_empty_registries`) and the unversioned
    service catalog, restored after the test, so that its unversioned
    registrations are its own."""
    _empty_registries(monkeypatch)
    monkeypatch.setattr(services, "services", dict(services.services))


@pytest.mark.django_db
def test_a_version_cannot_store_another_representation_of_an_unversioned_type(
    isolated_registries,
):
    iri, label = "tests://OneRepresentation", "one-rep"
    scrud_django.ninja.api(
        types=[_named_spec(iri, "reps", "name")],
        ui_types=False,
        urls_namespace="one-rep-unversioned",
    )
    try:
        # The version's spec requires another field: the one row would hold
        # whichever schema registered last, and the other API would check
        # writes against it.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[_named_spec(iri, "reps", "title")],
                ui_types=False,
            )
        message = str(raised.value)
        assert iri in message and "'one-rep'" in message, message
        assert "unversioned" in message and "'reps'" in message, message
        assert "schema_func" in message, message
        # Refused before anything of it was registered.
        assert label not in versions()
        assert (label, iri) not in types._VERSIONED_OPTIONS
        assert label not in services.versioned
        assert _stored_required(iri) == ["name"]
        # The same representation (built again, under a slug of its own)
        # builds.
        scrud_django.ninja.api(
            label=label,
            types=[_named_spec(iri, "reprs", "name")],
            ui_types=False,
        )
        assert slug_for(iri, label=label) == "reprs"
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_an_unversioned_api_cannot_store_another_representation_of_a_version(
    isolated_registries,
):
    iri, label = "tests://OneRepresentationFirst", "one-rep-first"
    scrud_django.ninja.api(
        label=label, types=[_named_spec(iri, "reps", "name")], ui_types=False
    )
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                types=[_named_spec(iri, "reps", "title")],
                ui_types=False,
                urls_namespace="one-rep-first-unversioned",
            )
        message = str(raised.value)
        assert iri in message and "'one-rep-first'" in message, message
        assert "unversioned" in message and "schema_func" in message, message
        assert iri not in types._OPTIONS
        assert iri not in services.services
        assert _stored_required(iri) == ["name"]
        # Through `TypeSpec.register` too, and nothing of it recorded.
        with pytest.raises(ImproperlyConfigured):
            _named_spec(iri, "reps", "title").register()
        assert iri not in types._OPTIONS
        assert _stored_required(iri) == ["name"]
        # The same spec served unversioned too builds.
        scrud_django.ninja.api(
            types=[_named_spec(iri, "reps", "name")],
            ui_types=False,
            urls_namespace="one-rep-first-unversioned",
        )
        assert iri in types._OPTIONS
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_two_unversioned_apis_cannot_store_two_representations(
    isolated_registries,
):
    iri = "tests://OneUnversionedRepresentation"
    scrud_django.ninja.api(
        types=[_named_spec(iri, "reps", "name")],
        ui_types=False,
        urls_namespace="one-rep-a",
    )
    options = types._OPTIONS[iri]
    for slug in ("reps", "others"):
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                types=[_named_spec(iri, slug, "title")],
                ui_types=False,
                urls_namespace="one-rep-b",
            )
        message = str(raised.value)
        assert iri in message and "schema_func" in message, message
        assert types._OPTIONS[iri] is options
        assert _stored_required(iri) == ["name"]
    # Built again alike (a URLconf imported again), it builds.
    scrud_django.ninja.api(
        types=[_named_spec(iri, "reps", "name")],
        ui_types=False,
        urls_namespace="one-rep-a",
    )
    assert _stored_required(iri) == ["name"]
    # Among unversioned registrations alone, hooks keep their own rules:
    # the same slug replaces them (`register_type_options`, with a
    # warning), and a version then brings the hooks in force.
    scrud_django.ninja.api(
        types=[_named_spec(iri, "reps", "name", checks=(_deny,))],
        ui_types=False,
        urls_namespace="one-rep-a",
    )
    assert type_options(iri, label=None).checks == (_deny,)
    label = "one-rep-hooks"
    try:
        with pytest.raises(ImproperlyConfigured):
            scrud_django.ninja.api(
                label=label, types=[_named_spec(iri, "reps", "name")], ui_types=False
            )
        scrud_django.ninja.api(
            label=label,
            types=[_named_spec(iri, "reps", "name", checks=(_deny,))],
            ui_types=False,
        )
        # Once a version serves it, the unversioned hooks are fixed too.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                types=[_named_spec(iri, "reps", "name")],
                ui_types=False,
                urls_namespace="one-rep-a",
            )
        assert f"'{label}'" in str(raised.value), raised.value
        assert type_options(iri, label=None).checks == (_deny,)
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_label_declared_again_cannot_store_another_representation(
    isolated_registries,
):
    iri, label = "tests://OneLabelRepresentation", "one-rep-label"
    scrud_django.ninja.api(
        label=label, types=[_named_spec(iri, "reps", "name")], ui_types=False
    )
    try:
        options = types._VERSIONED_OPTIONS[(label, iri)]
        catalog = dict(services.versioned[label])
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label, types=[_named_spec(iri, "reps", "title")], ui_types=False
            )
        message = str(raised.value)
        assert iri in message and f"'{label}'" in message, message
        assert "schema_func" in message, message
        # The label's first declaration stands, whole.
        assert label in versions()
        assert types._VERSIONED_OPTIONS[(label, iri)] is options
        assert services.versioned[label] == catalog
        assert _stored_required(iri) == ["name"]
        # Declared again alike (its URLconf imported again), it builds.
        scrud_django.ninja.api(
            label=label, types=[_named_spec(iri, "reps", "name")], ui_types=False
        )
        assert _stored_required(iri) == ["name"]
        # A test's reset forgets the label's representation with it.
        _reset_version(label)
        scrud_django.ninja.api(
            label=label, types=[_named_spec(iri, "reps", "title")], ui_types=False
        )
        assert _stored_required(iri) == ["title"]
    finally:
        _reset_version(label)


def _schema_named(iri, required):
    return {
        "$id": iri,
        "type": "object",
        "properties": {required: {"type": "string"}},
        "required": [required],
    }


class _EqualSchema:
    """A callable schema_func object that compares by its arguments."""

    def __init__(self, iri, required):
        self.args = (iri, required)

    def __call__(self):
        return _schema_named(*self.args)

    def __eq__(self, other):
        return type(other) is type(self) and other.args == self.args

    __hash__ = None


class _IdentitySchema:
    """A callable schema_func object with no __eq__ of its own."""

    def __init__(self, iri, required):
        self.args = (iri, required)

    def __call__(self):
        return _schema_named(*self.args)


def _hooked_spec(iri, slug, schema_func):
    return registration.json_resource_type_spec(iri, slug, schema_func=schema_func)


@pytest.mark.django_db
def test_a_partial_schema_func_built_again_is_the_same_representation(
    isolated_registries,
):
    iri, label = "tests://PartialRepresentation", "partial-rep"
    scrud_django.ninja.api(
        label=label,
        types=[
            _hooked_spec(iri, "partials", functools.partial(_schema_named, iri, "name"))
        ],
        ui_types=False,
    )
    try:
        # A URLconf imported again builds its partials again.
        scrud_django.ninja.api(
            label=label,
            types=[
                _hooked_spec(
                    iri, "partials", functools.partial(_schema_named, iri, "name")
                )
            ],
            ui_types=False,
        )
        assert _stored_required(iri) == ["name"]
        # Another argument is another representation.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[
                    _hooked_spec(
                        iri, "partials", functools.partial(_schema_named, iri, "title")
                    )
                ],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
        # Another keyword, another function, and a type-different argument
        # too.
        for other in (
            functools.partial(_schema_named, iri, required="name"),
            functools.partial(_schema_named, iri, 1),
            functools.partial(lambda *a: _schema_named(*a), iri, "name"),
        ):
            with pytest.raises(ImproperlyConfigured):
                scrud_django.ninja.api(
                    label=label,
                    types=[_hooked_spec(iri, "partials", other)],
                    ui_types=False,
                )
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_callable_object_schema_func_is_the_same_only_when_equal(
    isolated_registries,
):
    iri, label = "tests://CallableObjectRepresentation", "callable-rep"
    scrud_django.ninja.api(
        label=label,
        types=[_hooked_spec(iri, "objects", _EqualSchema(iri, "name"))],
        ui_types=False,
    )
    try:
        scrud_django.ninja.api(
            label=label,
            types=[_hooked_spec(iri, "objects", _EqualSchema(iri, "name"))],
            ui_types=False,
        )
        with pytest.raises(ImproperlyConfigured):
            scrud_django.ninja.api(
                label=label,
                types=[_hooked_spec(iri, "objects", _EqualSchema(iri, "title"))],
                ui_types=False,
            )
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)

    # Without an __eq__, an object built again is another representation.
    iri, label = "tests://CallableIdentityRepresentation", "callable-id-rep"
    scrud_django.ninja.api(
        label=label,
        types=[_hooked_spec(iri, "objects", _IdentitySchema(iri, "name"))],
        ui_types=False,
    )
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[_hooked_spec(iri, "objects", _IdentitySchema(iri, "name"))],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_two_versions_cannot_store_two_representations(isolated_registries):
    iri = "tests://OneVersionsRepresentation"
    try:
        scrud_django.ninja.api(
            label="one-rep-v1", types=[_named_spec(iri, "reps", "name")], ui_types=False
        )
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label="one-rep-v2",
                types=[_named_spec(iri, "items", "title")],
                ui_types=False,
            )
        message = str(raised.value)
        assert "'one-rep-v1'" in message and "'one-rep-v2'" in message, message
        assert "schema_func" in message, message
        assert "one-rep-v2" not in versions()
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version("one-rep-v1")
        _reset_version("one-rep-v2")


def _computed_named(request, key):
    return {"key": key}


def _computed_spec(iri, slug, required):
    """A computed type's spec under `iri`, whose schema requires the field
    `required`."""
    schema = _schema_named(iri, required)
    return registration.computed_resource_type_spec(
        iri,
        slug,
        lambda: schema,
        lambda: {"ex": "http://example.org/computed#"},
        compute=_computed_named,
    )


def _stored_row(iri):
    return ResourceType.objects.get(type_uri=iri)


def _assert_kind_clash(message, iri, *registrants):
    assert iri in message, message
    assert "stored" in message and "computed" in message, message
    for registrant in registrants:
        assert registrant in message, message


@pytest.mark.django_db
def test_a_version_cannot_compute_an_unversioned_stored_type(isolated_registries):
    iri, label = "tests://StoredThenComputed", "stored-then-computed"
    scrud_django.ninja.api(
        types=[_named_spec(iri, "stored-items", "name")],
        ui_types=False,
        urls_namespace="stored-then-computed-u",
    )
    options = types._OPTIONS[iri]
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[_computed_spec(iri, "summaries", "other")],
                ui_types=False,
            )
        _assert_kind_clash(
            str(raised.value), iri, f"'{label}'", "unversioned", "'stored-items'"
        )
        # Refused before anything of it was registered: the stored type's
        # row, revisions and hooks are its own.
        assert label not in versions()
        assert (label, iri) not in types._VERSIONED_OPTIONS
        row = _stored_row(iri)
        assert row.schema.content["required"] == ["name"]
        assert row.uses_reversion is True
        assert types._OPTIONS[iri] is options
        assert options.compute is None
        # Through `TypeSpec.register` too.
        with pytest.raises(ImproperlyConfigured):
            _computed_spec(iri, "summaries", "other").register(label=label)
        assert (label, iri) not in types._VERSIONED_OPTIONS
        assert _stored_required(iri) == ["name"]
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_an_unversioned_api_cannot_store_a_versions_computed_type(
    isolated_registries,
):
    iri, label = "tests://ComputedThenStored", "computed-then-stored"
    scrud_django.ninja.api(
        label=label, types=[_computed_spec(iri, "summaries", "other")], ui_types=False
    )
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                types=[_named_spec(iri, "stored-items", "name")],
                ui_types=False,
                urls_namespace="computed-then-stored-u",
            )
        _assert_kind_clash(
            str(raised.value), iri, f"'{label}'", "unversioned", "'summaries'"
        )
        assert iri not in types._OPTIONS
        assert _stored_required(iri) == ["other"]
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_two_unversioned_apis_cannot_store_and_compute_one_type(
    isolated_registries,
):
    iri = "tests://UnversionedStoredAndComputed"
    scrud_django.ninja.api(
        types=[_named_spec(iri, "mixed", "name")],
        ui_types=False,
        urls_namespace="mixed-a",
    )
    options = types._OPTIONS[iri]
    with pytest.raises(ImproperlyConfigured) as raised:
        scrud_django.ninja.api(
            types=[_computed_spec(iri, "mixed", "other")],
            ui_types=False,
            urls_namespace="mixed-b",
        )
    _assert_kind_clash(str(raised.value), iri, "unversioned", "'mixed'")
    # The stored type's hooks are not replaced by a compute.
    assert types._OPTIONS[iri] is options
    row = _stored_row(iri)
    assert row.schema.content["required"] == ["name"]
    assert row.uses_reversion is True
    # The reverse order too.
    iri = "tests://UnversionedComputedAndStored"
    scrud_django.ninja.api(
        types=[_computed_spec(iri, "mixed-sums", "other")],
        ui_types=False,
        urls_namespace="mixed-c",
    )
    computed = types._OPTIONS[iri]
    with pytest.raises(ImproperlyConfigured) as raised:
        scrud_django.ninja.api(
            types=[_named_spec(iri, "mixed-sums", "name")],
            ui_types=False,
            urls_namespace="mixed-d",
        )
    _assert_kind_clash(str(raised.value), iri, "unversioned", "'mixed-sums'")
    assert types._OPTIONS[iri] is computed
    assert _stored_required(iri) == ["other"]


@pytest.mark.django_db
def test_two_versions_cannot_store_and_compute_one_type(isolated_registries):
    iri = "tests://VersionsStoredAndComputed"
    try:
        scrud_django.ninja.api(
            label="kinds-v1", types=[_named_spec(iri, "reps", "name")], ui_types=False
        )
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label="kinds-v2",
                types=[_computed_spec(iri, "reps", "other")],
                ui_types=False,
            )
        _assert_kind_clash(str(raised.value), iri, "'kinds-v1'", "'kinds-v2'")
        assert "kinds-v2" not in versions()
        assert _stored_required(iri) == ["name"]
        assert _stored_row(iri).uses_reversion is True
    finally:
        _reset_version("kinds-v1")
        _reset_version("kinds-v2")


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_computed_viewset_cannot_compute_a_stored_type(isolated_registries):
    from scrud_django.drf.computed import ComputedResourceViewSet

    class Summaries(ComputedResourceViewSet):
        def compute(self, request, key):
            return {"key": key}

    iri, label = "tests://DrfComputedOverStored", "drf-computed-over-stored"
    scrud_django.ninja.api(
        label=label, types=[_named_spec(iri, "drf-items", "name")], ui_types=False
    )
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            registration.computed_resource_type(
                iri,
                "drf-items",
                lambda: _schema_named(iri, "other"),
                lambda: {},
                viewset_class=Summaries,
            )
        _assert_kind_clash(str(raised.value), iri, f"'{label}'", "unversioned")
        assert iri not in types._OPTIONS
        assert _stored_required(iri) == ["name"]
        assert _stored_row(iri).uses_reversion is True
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_computed_registrations_of_one_type_with_other_documents_still_build(
    isolated_registries,
):
    # Follow-up `versioned-computed-row-churn`: not refused (yet).
    iri = "tests://ComputedTwice"
    try:
        scrud_django.ninja.api(
            types=[_computed_spec(iri, "twice", "name")],
            ui_types=False,
            urls_namespace="computed-twice-u",
        )
        scrud_django.ninja.api(
            label="twice-v1",
            types=[_computed_spec(iri, "twice", "title")],
            ui_types=False,
        )
        scrud_django.ninja.api(
            label="twice-v2",
            types=[_computed_spec(iri, "twice", "other")],
            ui_types=False,
        )
        assert {"twice-v1", "twice-v2"} <= set(versions())
    finally:
        _reset_version("twice-v1")
        _reset_version("twice-v2")


def _computed_spec_with(iri, slug, required, context_term):
    """A computed type's spec under `iri`, whose schema requires the field
    `required` and whose context defines `context_term`."""
    schema = _schema_named(iri, required)
    context = {context_term: "http://example.org/computed#"}
    return registration.computed_resource_type_spec(
        iri,
        slug,
        lambda: schema,
        lambda: context,
        compute=_computed_named,
    )


def _served_documents(label, iri):
    found = documents.documents_for(label, iri)
    return documents.resolved(found.schema), documents.resolved(found.context)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("other", "differing"),
    [(("title", "ex"), "schema_func"), (("name", "other"), "context_func")],
    ids=["schema_func", "context_func"],
)
def test_a_label_declared_again_with_a_computed_types_other_documents_is_refused(
    isolated_registries, other, differing
):
    # The label's documents of a computed type are its declaration's: built
    # again with another schema or context function, every URLconf routing
    # the label would serve the later one (its Links, its type-documents).
    iri, label, slug = "tests://RedeclaredComputed", "redeclared-computed", "redec"
    try:
        scrud_django.ninja.api(
            label=label,
            types=[_computed_spec_with(iri, slug, "name", "ex")],
            ui_types=False,
        )
        served = _served_documents(label, iri)
        assert served[0]["required"] == ["name"]
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[_computed_spec_with(iri, slug, *other)],
                ui_types=False,
            )
        message = str(raised.value)
        assert iri in message and f"'{label}'" in message, message
        assert f"different {differing};" in message, message
        # Refused before anything was registered: the first build's
        # documents stay served.
        assert _served_documents(label, iri) == served
        # Through `TypeSpec.register` too, and under another slug.
        with pytest.raises(ImproperlyConfigured):
            _computed_spec_with(iri, slug, *other).register(label=label)
        with pytest.raises(ImproperlyConfigured) as raised:
            _computed_spec_with(iri, "redec-other", "name", "ex").register(label=label)
        assert "different slug;" in str(raised.value), raised.value
        assert _served_documents(label, iri) == served
        assert slug_for(iri, label=label) == slug
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_label_declared_again_alike_with_a_computed_type_builds(
    isolated_registries,
):
    iri, label, slug = "tests://RedeclaredComputedAlike", "redeclared-alike", "alike"
    try:
        for _ in range(2):
            scrud_django.ninja.api(
                label=label,
                types=[_computed_spec_with(iri, slug, "name", "ex")],
                ui_types=False,
            )
        assert _served_documents(label, iri)[0]["required"] == ["name"]
        _computed_spec_with(iri, slug, "name", "ex").register(label=label)
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_labels_serving_a_computed_type_with_their_own_documents_build(
    isolated_registries,
):
    # Each label's documents of a computed type are its own: versions may
    # differ (follow-up `versioned-computed-row-churn` for its one row).
    iri, slug = "tests://ComputedPerLabel", "per-label"
    first, second = "per-label-v1", "per-label-v2"
    try:
        scrud_django.ninja.api(
            label=first,
            types=[_computed_spec_with(iri, slug, "name", "ex")],
            ui_types=False,
        )
        scrud_django.ninja.api(
            label=second,
            types=[_computed_spec_with(iri, slug, "title", "other")],
            ui_types=False,
        )
        assert _served_documents(first, iri) == (
            _schema_named(iri, "name"),
            {"ex": "http://example.org/computed#"},
        )
        assert _served_documents(second, iri) == (
            _schema_named(iri, "title"),
            {"other": "http://example.org/computed#"},
        )
        # A label forgotten (a test's reset) may be declared otherwise.
        _reset_version(first)
        scrud_django.ninja.api(
            label=first,
            types=[_computed_spec_with(iri, slug, "title", "ex")],
            ui_types=False,
        )
        assert _served_documents(first, iri)[0]["required"] == ["title"]
    finally:
        _reset_version(first)
        _reset_version(second)


def _documenting(iri, required, documenting):
    """A router factory that registers the type `iri`'s documents, a
    schema requiring `required`, while `documenting` holds a true value."""
    import ninja

    def factory(ctx):
        if documenting:
            ctx.register_documents(iri, schema=_schema_named(iri, required))
        return ninja.Router()

    return factory


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("kind", "prefix"),
    [
        ("computed", "spec-docs/"),
        ("computed", "spec-docs-other/"),
        ("stored", "spec-docs-other/"),
    ],
)
def test_a_router_factory_cannot_register_a_type_specs_documents(
    isolated_registries, kind, prefix
):
    # A type the version serves through a TypeSpec has its spec's
    # documents: a factory registering others would replace them under
    # every URLconf routing the version.
    iri, label, slug = "tests://SpecDocuments", "spec-documents", "spec-docs"
    if kind == "computed":
        spec = _computed_spec_with(iri, slug, "name", "ex")
    else:
        spec = _named_spec(iri, slug, "name")
    documenting = []
    try:
        scrud_django.ninja.api(
            label=label,
            types=[spec],
            routers={prefix: _documenting(iri, "title", documenting)},
            ui_types=False,
        )
        before = documents.documents_for(label, iri)
        if kind == "computed":
            assert documents.resolved(before.schema)["required"] == ["name"]
        else:
            assert before is None
        documenting.append(True)
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[spec],
                routers={prefix: _documenting(iri, "title", documenting)},
                ui_types=False,
            )
        message = str(raised.value)
        assert iri in message and f"'{label}'" in message, message
        assert "spec" in message, message
        # The first build's documents stay served.
        assert documents.documents_for(label, iri) == before
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_type_spec_cannot_take_a_router_factorys_documents(isolated_registries):
    # Whichever comes first: an IRI an own-model router factory registered
    # documents for in a version is refused as a type spec of it there.
    iri, label = "tests://FactoryDocuments", "factory-documents"
    try:
        scrud_django.ninja.api(
            label=label,
            types=[],
            routers={"own-docs/": _documenting(iri, "name", [True])},
            ui_types=False,
        )
        served = documents.documents_for(label, iri)
        assert documents.resolved(served.schema)["required"] == ["name"]
        assert served.slug == "own-docs"
        for spec in (
            _computed_spec_with(iri, "own-docs", "title", "ex"),
            _named_spec(iri, "own-docs", "title"),
        ):
            with pytest.raises(ImproperlyConfigured) as raised:
                registration.check_representations([spec], label=label)
            assert "router" in str(raised.value), raised.value
            with pytest.raises(ImproperlyConfigured):
                spec.register(label=label)
        assert documents.documents_for(label, iri) == served
        assert (label, iri) not in types._VERSIONED_OPTIONS
        # An IRI that is not a plain str is refused (hashed, it would miss
        # the claims).

        class _Iri(str):
            __hash__ = object.__hash__

        with pytest.raises(ImproperlyConfigured, match="not a non-empty str"):
            scrud_django.ninja.api(
                label="factory-documents-not-plain",
                types=[],
                routers={"own-docs/": _documenting(_Iri(iri), "name", [True])},
                ui_types=False,
            )
        # The factory, built again, still registers its documents; another
        # label may serve the IRI through a spec.
        scrud_django.ninja.api(
            label=label,
            types=[],
            routers={"own-docs/": _documenting(iri, "name", [True])},
            ui_types=False,
        )
        scrud_django.ninja.api(
            label="factory-documents-spec",
            types=[_computed_spec_with(iri, "own-docs", "title", "ex")],
            ui_types=False,
        )
    finally:
        _reset_version(label)
        _reset_version("factory-documents-spec")
        _reset_version("factory-documents-not-plain")


@pytest.mark.django_db
@pytest.mark.parametrize("other", ["cross-v1", None])
@pytest.mark.parametrize("prefix", ["own/", "other/"])
def test_a_router_factory_registers_documents_only_for_its_own_version(
    isolated_registries, monkeypatch, other, prefix
):
    # A factory api() builds for one version is handed that version's
    # context: registering documents through another API's context would
    # replace that API's (under this factory's prefix as its slug), and
    # claim the type there, refusing that API's later type spec of it.
    import ninja

    # scoped-rbac's registry, which an unversioned context registers in.
    monkeypatch.setattr(semantic, "_generated_schemas", {})
    monkeypatch.setattr(semantic, "served_by", {})
    iri = "tests.CrossOwn"

    def own(ctx):
        ctx.register_documents(iri, schema=_schema_named(iri, "own"))
        return ninja.Router()

    def foreign(ctx):
        namespace = "scrud-cross-v1" if other else "scrud"
        ApiContext(other, namespace).register_documents(
            iri, schema=_schema_named(iri, "hijacked")
        )
        return ninja.Router()

    try:
        scrud_django.ninja.api(
            label="cross-v1", types=[], routers={"own/": own}, ui_types=False
        )
        before = documents.documents_for("cross-v1", iri)
        assert documents.resolved(before.schema)["required"] == ["own"]
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label="cross-v2",
                types=[],
                routers={prefix: foreign},
                ui_types=False,
            )
        message = str(raised.value)
        assert iri in message and "'cross-v2'" in message, message
        assert repr(other) in message, message
        # Nothing of the other API's changed: its documents (the same
        # prefix would replace them; another, serve them twice), and no
        # claim for the refused factory's version.
        assert documents.documents_for("cross-v1", iri) == before
        assert documents.documents_for_slug("cross-v1", "own") == before
        assert documents.documents_for_slug("cross-v1", "other") is None
        assert ("cross-v2", iri) not in registration._ROUTER_DOCUMENTS
        with pytest.raises(KeyError):
            semantic.schema_for(iri)
        # The own factory, built again, still registers its documents.
        scrud_django.ninja.api(
            label="cross-v1", types=[], routers={"own/": own}, ui_types=False
        )
        assert documents.documents_for("cross-v1", iri) == before
    finally:
        _reset_version("cross-v1")
        _reset_version("cross-v2")


@pytest.mark.django_db
def test_a_failed_unversioned_claim_leaves_a_concurrent_one_standing(
    isolated_registries, monkeypatch
):
    import threading

    iri = "tests://ConcurrentClaims"
    inside = threading.Event()
    claimed = threading.Event()
    real = registration._register_type
    main = threading.current_thread()

    def blocking(*args, **kwargs):
        if threading.current_thread() is not main:
            # The first registration fails once the second has claimed the
            # type (and registered it).
            inside.set()
            assert claimed.wait(10)
            raise RuntimeError("the first registration fails")
        return real(*args, **kwargs)

    monkeypatch.setattr(registration, "_register_type", blocking)
    failed = []

    def first():
        try:
            _named_spec(iri, "claims", "name").register()
        except RuntimeError as error:
            failed.append(error)

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert inside.wait(10)
        _named_spec(iri, "claims", "name").register()
    finally:
        claimed.set()
        thread.join(10)
    assert len(failed) == 1, failed
    entry = registration._REPRESENTATIONS[iri]
    assert list(entry.registrants) == [None]
    # The registration that stands keeps the type's representation: a
    # version with another schema is refused.
    with pytest.raises(ImproperlyConfigured):
        registration.check_representations(
            [_named_spec(iri, "claims", "title")], label="claims-v1"
        )


_BUILT_IN_SCHEMA = _schema_named("tests://BuiltInMethodSchema", "name")


@pytest.mark.django_db
def test_a_built_in_method_schema_func_built_again_is_the_same(isolated_registries):
    iri, label = "tests://BuiltInMethodSchema", "built-in-method"

    def spec(schema_func):
        return registration.json_resource_type_spec(
            iri, "built-ins", schema_func=schema_func
        )

    # A URLconf imported again: unversioned twice, then a version.
    for _ in range(2):
        scrud_django.ninja.api(
            types=[spec(_BUILT_IN_SCHEMA.copy)],
            ui_types=False,
            urls_namespace="built-in-method-u",
        )
    try:
        scrud_django.ninja.api(
            label=label, types=[spec(_BUILT_IN_SCHEMA.copy)], ui_types=False
        )
        assert label in versions()
        # The same method of another (equal) dict is another function.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label="built-in-method-other",
                types=[spec(dict(_BUILT_IN_SCHEMA).copy)],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)
        _reset_version("built-in-method-other")


_PARTIAL_SCHEMA = _schema_named("tests://PartialBuiltInSchema", "name")


@pytest.mark.django_db
def test_a_partial_of_a_built_in_method_built_again_is_the_same(isolated_registries):
    iri, label = "tests://PartialBuiltInSchema", "partial-built-in"

    def spec():
        # A URLconf imported again builds its partial again.
        return registration.json_resource_type_spec(
            iri,
            "partial-built-ins",
            schema_func=functools.partial(_PARTIAL_SCHEMA.copy),
        )

    for _ in range(2):
        scrud_django.ninja.api(
            types=[spec()], ui_types=False, urls_namespace="partial-built-in-u"
        )
    try:
        scrud_django.ninja.api(label=label, types=[spec()], ui_types=False)
        assert label in versions()
        # A partial of the same method of another (equal) dict is another
        # function.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label="partial-built-in-other",
                types=[
                    registration.json_resource_type_spec(
                        iri,
                        "partial-built-ins",
                        schema_func=functools.partial(dict(_PARTIAL_SCHEMA).copy),
                    )
                ],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)
        _reset_version("partial-built-in-other")


def _schema_whatever(iri, marker):
    """A schema that requires ``name``, whatever `marker` is."""
    return _schema_named(iri, "name")


def _self_referring():
    loop = []
    loop.append(loop)
    return loop


@pytest.mark.django_db
def test_a_partial_referring_to_itself_is_another_representation(
    isolated_registries,
):
    iri, label = "tests://SelfReferringPartial", "self-referring-partial"

    def spec():
        return _hooked_spec(
            iri,
            "self-referring",
            functools.partial(_schema_whatever, iri, _self_referring()),
        )

    scrud_django.ninja.api(label=label, types=[spec()], ui_types=False)
    try:
        # Not the same (fails closed), rather than a RecursionError escaping
        # the URLconf's import.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(label=label, types=[spec()], ui_types=False)
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)


class _Ambiguous:
    """An argument whose ``__eq__`` raises (as a numpy array's does)."""

    __hash__ = object.__hash__

    def __eq__(self, other):
        raise ValueError("ambiguous")


@pytest.mark.django_db
def test_a_partial_whose_argument_raises_on_comparison_is_another_representation(
    isolated_registries,
):
    iri, label = "tests://AmbiguousPartial", "ambiguous-partial"

    def spec():
        return _hooked_spec(
            iri,
            "ambiguous",
            functools.partial(_schema_whatever, iri, _Ambiguous()),
        )

    scrud_django.ninja.api(label=label, types=[spec()], ui_types=False)
    try:
        # Not the same (fails closed), rather than the ValueError escaping
        # the URLconf's import.
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(label=label, types=[spec()], ui_types=False)
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_partial_with_an_equal_but_other_typed_argument_is_refused(
    isolated_registries,
):
    iri, label = "tests://PartialOtherTypedArgument", "partial-other-typed"
    scrud_django.ninja.api(
        label=label,
        types=[_hooked_spec(iri, "typed", functools.partial(_schema_whatever, iri, 1))],
        ui_types=False,
    )
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[
                    _hooked_spec(
                        iri, "typed", functools.partial(_schema_whatever, iri, True)
                    )
                ],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)


def _plain_schema():
    return _schema_named("tests://PartialAgainstFunction", "name")


@pytest.mark.django_db
def test_a_partial_and_a_plain_function_are_two_representations(
    isolated_registries,
):
    iri = "tests://PartialAgainstFunction"
    for label, first, second in (
        ("partial-first", functools.partial(_plain_schema), _plain_schema),
        ("function-first", _plain_schema, functools.partial(_plain_schema)),
    ):
        scrud_django.ninja.api(
            label=label, types=[_hooked_spec(iri, "mixed", first)], ui_types=False
        )
        try:
            with pytest.raises(ImproperlyConfigured) as raised:
                scrud_django.ninja.api(
                    label=label,
                    types=[_hooked_spec(iri, "mixed", second)],
                    ui_types=False,
                )
            assert "schema_func" in str(raised.value)
        finally:
            _reset_version(label)


class _AgreeableSchema:
    """A callable schema_func object equal to any agreeable object, of
    either class."""

    def __call__(self):
        return _schema_named("tests://AgreeableSchemas", "name")

    def __eq__(self, other):
        return isinstance(other, _AgreeableSchema | _OtherAgreeableSchema)

    __hash__ = None


class _OtherAgreeableSchema:
    """Another class of `_AgreeableSchema`'s behaviour (not a subclass)."""

    __call__ = _AgreeableSchema.__call__
    __eq__ = _AgreeableSchema.__eq__
    __hash__ = None


@pytest.mark.django_db
def test_equal_callable_objects_of_two_classes_are_two_representations(
    isolated_registries,
):
    iri, label = "tests://AgreeableSchemas", "agreeable-schemas"
    assert _AgreeableSchema() == _OtherAgreeableSchema()
    assert _OtherAgreeableSchema() == _AgreeableSchema()
    scrud_django.ninja.api(
        label=label,
        types=[_hooked_spec(iri, "agreeable", _AgreeableSchema())],
        ui_types=False,
    )
    try:
        # Of its own class, equal: the same.
        scrud_django.ninja.api(
            label=label,
            types=[_hooked_spec(iri, "agreeable", _AgreeableSchema())],
            ui_types=False,
        )
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[_hooked_spec(iri, "agreeable", _OtherAgreeableSchema())],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)


def _register_service_schema():
    return _schema_named("tests://RegisterService", "name")


def _register_service_spec(iri, slug, **arguments):
    return registration.json_resource_type_spec(
        iri, slug, schema_func=_register_service_schema, **arguments
    )


@pytest.mark.django_db
def test_a_version_may_leave_a_type_out_of_its_catalog(isolated_registries):
    iri, label = "tests://RegisterService", "register-service-off"
    scrud_django.ninja.api(
        types=[_register_service_spec(iri, "in-catalog")],
        ui_types=False,
        urls_namespace="register-service-u",
    )
    try:
        # `register_service` touches no ResourceType field: it is no part
        # of the type's representation.
        scrud_django.ninja.api(
            label=label,
            types=[_register_service_spec(iri, "in-catalog", register_service=False)],
            ui_types=False,
        )
        assert label in versions()
        # Each API's catalog as it asked: the unversioned one lists the
        # type, the version's does not.
        assert iri in services.services
        assert iri not in services.versioned.get(label, {})
        # And the other way round, unversioned after a version.
        other_iri = "tests://RegisterServiceOtherWay"
        scrud_django.ninja.api(
            label="register-service-on",
            types=[_register_service_spec(other_iri, "other-way")],
            ui_types=False,
        )
        scrud_django.ninja.api(
            types=[
                _register_service_spec(other_iri, "other-way", register_service=False)
            ],
            ui_types=False,
            urls_namespace="register-service-other-u",
        )
        assert other_iri in services.versioned["register-service-on"]
        assert other_iri not in services.services
    finally:
        _reset_version(label)
        _reset_version("register-service-on")


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_type_left_out_of_the_catalog_beside_a_ninja_spec(isolated_registries):
    iri, label = "tests://DrfRegisterService", "drf-register-service"
    registration.json_resource_type(
        iri,
        "drf-out-of-catalog",
        schema_func=_register_service_schema,
        register_service=False,
    )
    try:
        assert iri not in services.services
        scrud_django.ninja.api(
            types=[_register_service_spec(iri, "drf-out-of-catalog")],
            ui_types=False,
            urls_namespace="drf-register-service-u",
        )
        # The unversioned ninja API lists the type, as it asked.
        assert iri in services.services
        scrud_django.ninja.api(
            label=label,
            types=[_register_service_spec(iri, "drf-out-of-catalog")],
            ui_types=False,
        )
        assert label in versions()
        assert iri in services.versioned[label]
    finally:
        _reset_version(label)


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_type_left_out_of_the_catalog_after_a_ninja_version(
    isolated_registries,
):
    iri, label = "tests://DrfRegisterServiceLater", "drf-register-service-later"
    scrud_django.ninja.api(
        label=label,
        types=[_register_service_spec(iri, "drf-out-of-catalog-later")],
        ui_types=False,
    )
    try:
        assert iri in services.versioned[label]
        assert iri not in services.services
        registration.json_resource_type(
            iri,
            "drf-out-of-catalog-later",
            schema_func=_register_service_schema,
            register_service=False,
        )
        # Each catalog as its API asked: the version's lists the type, the
        # unversioned one does not.
        assert iri in services.versioned[label]
        assert iri not in services.services
    finally:
        _reset_version(label)


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_type_left_out_of_the_catalog_after_an_unversioned_ninja_spec(
    isolated_registries,
):
    iri, slug = "tests://DrfRegisterServiceAfterNinja", "drf-out-after-ninja"
    scrud_django.ninja.api(
        types=[_register_service_spec(iri, slug)],
        ui_types=False,
        urls_namespace="drf-register-service-after-u",
    )
    entry = services.services[iri]
    unversioned, versioned = (
        dict(services.services),
        {label: dict(entries) for label, entries in services.versioned.items()},
    )
    registration.json_resource_type(
        iri, slug, schema_func=_register_service_schema, register_service=False
    )
    # The DRF registration adds nothing, and takes nothing away: the
    # unversioned catalog (which the two share) keeps the ninja API's
    # entry, as it was, and the versions' catalogs are untouched.
    assert services.services == unversioned
    assert services.services[iri] is entry
    assert services.versioned == versioned
    assert not any(iri in entries for entries in services.versioned.values())


def _failing_factory(ctx):
    raise RuntimeError("the router factory fails")


@pytest.mark.django_db
def test_a_failed_unversioned_build_leaves_no_claim(isolated_registries):
    iri = "tests://FailedUnversionedBuild"
    with pytest.raises(RuntimeError, match="the router factory fails"):
        scrud_django.ninja.api(
            types=[_named_spec(iri, "failed-builds", "name")],
            routers={"boom/": _failing_factory},
            ui_types=False,
            urls_namespace="failed-unversioned-a",
        )
    assert iri not in registration._REPRESENTATIONS
    # Corrected, with another schema: built.
    scrud_django.ninja.api(
        types=[_named_spec(iri, "failed-builds", "title")],
        ui_types=False,
        urls_namespace="failed-unversioned-b",
    )
    assert _stored_required(iri) == ["title"]


@pytest.mark.django_db
def test_a_failed_unversioned_build_keeps_an_earlier_builds_claim(
    isolated_registries,
):
    iri, label = "tests://FailedAfterBuilt", "failed-after-built"
    scrud_django.ninja.api(
        types=[_named_spec(iri, "built-first", "name")],
        ui_types=False,
        urls_namespace="failed-after-built-a",
    )
    with pytest.raises(RuntimeError, match="the router factory fails"):
        scrud_django.ninja.api(
            types=[_named_spec(iri, "built-first", "name")],
            routers={"boom/": _failing_factory},
            ui_types=False,
            urls_namespace="failed-after-built-b",
        )
    entry = registration._REPRESENTATIONS[iri]
    assert list(entry.registrants) == [None]
    assert entry.claims[None] == 1
    # The earlier build's claim stands: another schema is refused.
    try:
        with pytest.raises(ImproperlyConfigured):
            scrud_django.ninja.api(
                label=label,
                types=[_named_spec(iri, "built-first", "title")],
                ui_types=False,
            )
    finally:
        _reset_version(label)
    assert _stored_required(iri) == ["name"]


def _failing_schema():
    raise RuntimeError("its schema fails")


@pytest.mark.django_db
def test_a_build_failing_partway_through_its_types_leaves_no_claim(
    isolated_registries,
):
    first_iri = "tests://PartwayFirst"
    second_iri = "tests://PartwaySecond"
    with pytest.raises(RuntimeError, match="its schema fails"):
        scrud_django.ninja.api(
            types=[
                _named_spec(first_iri, "partway-first", "name"),
                # Registered after the first, failing once claimed.
                registration.json_resource_type_spec(
                    second_iri, "partway-second", schema_func=_failing_schema
                ),
            ],
            ui_types=False,
            urls_namespace="partway-a",
        )
    assert first_iri not in registration._REPRESENTATIONS
    assert second_iri not in registration._REPRESENTATIONS
    # Corrected, with another representation of the first type: built.
    scrud_django.ninja.api(
        types=[
            _named_spec(first_iri, "partway-first", "title"),
            _named_spec(second_iri, "partway-second", "name"),
        ],
        ui_types=False,
        urls_namespace="partway-b",
    )
    assert _stored_required(first_iri) == ["title"]
    assert _stored_required(second_iri) == ["name"]


def _failing_urls(slug):
    raise RuntimeError("its routes fail")


@pytest.mark.django_db
def test_a_failed_registration_withdraws_its_claim(isolated_registries):
    for iri, label in (
        ("tests://FailedRegistration", None),
        ("tests://FailedVersionedRegistration", "failed-registration"),
    ):
        try:
            with pytest.raises(RuntimeError, match="its routes fail"):
                _named_spec(iri, "failing", "name").register(
                    urls_func=_failing_urls, label=label
                )
            assert iri not in registration._REPRESENTATIONS
            # Another representation registers.
            _named_spec(iri, "failing", "title").register(label=label)
            assert _stored_required(iri) == ["title"]
            assert list(registration._REPRESENTATIONS[iri].registrants) == [label]
        finally:
            if label is not None:
                _reset_version(label)


@pytest.mark.django_db
def test_an_unversioned_api_refused_registers_none_of_its_types(
    isolated_registries,
):
    ok_iri = "tests://RefusedBesideOk"
    conflicting_iri = "tests://RefusedConflicting"
    scrud_django.ninja.api(
        types=[_named_spec(conflicting_iri, "conflicting", "name")],
        ui_types=False,
        urls_namespace="refused-beside-ok-a",
    )
    with pytest.raises(ImproperlyConfigured):
        scrud_django.ninja.api(
            types=[
                _named_spec(ok_iri, "ok", "name"),
                _named_spec(conflicting_iri, "conflicting", "title"),
            ],
            ui_types=False,
            urls_namespace="refused-beside-ok-b",
        )
    assert ok_iri not in types._OPTIONS
    assert ok_iri not in registration._REPRESENTATIONS
    assert not ResourceType.objects.filter(type_uri=ok_iri).exists()
    assert _stored_required(conflicting_iri) == ["name"]


@pytest.mark.django_db
def test_a_failed_build_forgets_its_documents(isolated_registries):
    iri, label = "tests://FailedBuildDocuments", "failed-build-documents"

    def documenting(ctx):
        ctx.register_documents(iri, schema={"type": "object"})
        raise RuntimeError("after its documents")

    try:
        with pytest.raises(RuntimeError, match="after its documents"):
            scrud_django.ninja.api(
                label=label,
                types=[],
                routers={"documented/": documenting},
                ui_types=False,
            )
        assert label not in documents.versions_documents(iri)
    finally:
        _reset_version(label)


class _RaisingContext:
    """A callable context_func object whose ``__eq__`` raises (as a numpy
    array's does), against anything."""

    __hash__ = object.__hash__

    def __call__(self):
        return {"@context": {"name": "tests://name"}}

    def __eq__(self, other):
        raise ValueError("ambiguous")


@pytest.mark.django_db
def test_an_argument_whose_eq_raises_against_none_is_another_representation(
    isolated_registries,
):
    iri = "tests://RaisingAgainstAbsent"
    with_context = registration.json_resource_type_spec(
        iri, "raising", context_func=_RaisingContext()
    )
    without = registration.json_resource_type_spec(iri, "raising")
    for label, first, second in (
        ("raising-first", with_context, without),
        ("raising-second", without, with_context),
    ):
        scrud_django.ninja.api(label=label, types=[first], ui_types=False)
        try:
            # Not the same (fails closed), rather than the ValueError
            # escaping the URLconf's import.
            with pytest.raises(ImproperlyConfigured) as raised:
                scrud_django.ninja.api(label=label, types=[second], ui_types=False)
            assert "context_func" in str(raised.value)
        finally:
            _reset_version(label)
    assert registration.representation_differences(with_context, without) == [
        "context_func"
    ]


class _RaisingValue:
    """An argument that is not callable, whose ``__eq__`` raises."""

    __hash__ = object.__hash__

    def __eq__(self, other):
        raise ValueError("ambiguous")


@pytest.mark.parametrize(
    "first, second",
    [
        (_RaisingValue(), None),
        (None, _RaisingValue()),
        (_RaisingValue(), _RaisingValue()),
        (_RaisingContext(), _RaisingContext()),
    ],
    ids=["value-none", "none-value", "values", "callables"],
)
def test_arguments_whose_comparison_raises_are_two_representations(first, second):
    iri = "tests://RaisingArguments"
    # Never an error out of the comparison: not the same.
    assert registration.representation_differences(
        registration.json_resource_type_spec(iri, "raising", schema_resource=first),
        registration.json_resource_type_spec(iri, "raising", schema_resource=second),
    ) == ["schema_resource"]


class _AlwaysEqualContext:
    """A callable context_func object equal to anything, ``None`` included."""

    __hash__ = object.__hash__

    def __call__(self):
        return {"@context": {"name": "tests://name"}}

    def __eq__(self, other):
        return True


@pytest.mark.django_db
def test_a_function_and_no_function_are_two_representations_whatever_eq_says(
    isolated_registries,
):
    iri = "tests://AlwaysEqualAgainstAbsent"
    with_context = registration.json_resource_type_spec(
        iri, "always-equal", context_func=_AlwaysEqualContext()
    )
    without = registration.json_resource_type_spec(iri, "always-equal")
    assert _AlwaysEqualContext() == None  # noqa: E711
    assert registration.representation_differences(with_context, without) == [
        "context_func"
    ]
    assert registration.representation_differences(without, with_context) == [
        "context_func"
    ]


def _schema_with_marker(iri, marker=None):
    """A schema that requires ``name``, whatever `marker` is."""
    return _schema_named(iri, "name")


@pytest.mark.django_db
def test_a_partial_with_an_equal_but_other_typed_keyword_is_refused(
    isolated_registries,
):
    # Its keywords are compared type-strictly (`_same_value`), not with
    # ``==``, where ``1 == True``.
    iri, label = "tests://PartialOtherTypedKeyword", "partial-other-typed-keyword"
    scrud_django.ninja.api(
        label=label,
        types=[
            _hooked_spec(
                iri, "typed", functools.partial(_schema_with_marker, iri, marker=1)
            )
        ],
        ui_types=False,
    )
    try:
        with pytest.raises(ImproperlyConfigured) as raised:
            scrud_django.ninja.api(
                label=label,
                types=[
                    _hooked_spec(
                        iri,
                        "typed",
                        functools.partial(_schema_with_marker, iri, marker=True),
                    )
                ],
                ui_types=False,
            )
        assert "schema_func" in str(raised.value)
    finally:
        _reset_version(label)


class _Partial(functools.partial):
    """A ``functools.partial`` subclass, which may call otherwise."""


@pytest.mark.django_db
def test_a_partial_subclass_and_a_plain_partial_are_two_representations(
    isolated_registries,
):
    iri = "tests://PartialSubclass"
    for label, first, second in (
        (
            "partial-subclass-first",
            _Partial(_schema_with_marker, iri),
            functools.partial(_schema_with_marker, iri),
        ),
        (
            "plain-partial-first",
            functools.partial(_schema_with_marker, iri),
            _Partial(_schema_with_marker, iri),
        ),
    ):
        scrud_django.ninja.api(
            label=label, types=[_hooked_spec(iri, "subclassed", first)], ui_types=False
        )
        try:
            with pytest.raises(ImproperlyConfigured) as raised:
                scrud_django.ninja.api(
                    label=label,
                    types=[_hooked_spec(iri, "subclassed", second)],
                    ui_types=False,
                )
            assert "schema_func" in str(raised.value)
        finally:
            _reset_version(label)


def _interrupting_factory(ctx):
    raise KeyboardInterrupt


def _interrupting_urls(slug):
    raise KeyboardInterrupt


@pytest.mark.django_db
def test_an_interrupted_unversioned_build_leaves_no_claim(isolated_registries):
    # Any exception, not only an ``Exception``, withdraws the build's claims.
    iri = "tests://InterruptedBuild"
    with pytest.raises(KeyboardInterrupt):
        scrud_django.ninja.api(
            types=[_named_spec(iri, "interrupted", "name")],
            routers={"stop/": _interrupting_factory},
            ui_types=False,
            urls_namespace="interrupted-build",
        )
    assert iri not in registration._REPRESENTATIONS


@pytest.mark.django_db
def test_an_interrupted_registration_withdraws_its_claim(isolated_registries):
    iri = "tests://InterruptedRegistration"
    with pytest.raises(KeyboardInterrupt):
        _named_spec(iri, "interrupted", "name").register(urls_func=_interrupting_urls)
    assert iri not in registration._REPRESENTATIONS


@pytest.mark.django_db
def test_an_interrupted_first_build_of_a_version_leaves_nothing(isolated_registries):
    iri, label = "tests://InterruptedVersion", "interrupted-version"
    try:
        with pytest.raises(KeyboardInterrupt):
            scrud_django.ninja.api(
                label=label,
                types=[_named_spec(iri, "interrupted", "name")],
                routers={"stop/": _interrupting_factory},
                ui_types=False,
            )
        assert label not in versions()
        assert iri not in registration._REPRESENTATIONS
    finally:
        _reset_version(label)


@pytest.fixture
def isolated_pending(isolated_registries, monkeypatch):
    """`isolated_registries`, with the pending registrations (by slug and by
    IRI, and the deferrals behind them) and the database probes empty for
    the test and restored after it."""
    monkeypatch.setattr(registration, "_PENDING_REGISTRATIONS", {})
    monkeypatch.setattr(registration, "_PENDING_IRIS", {})
    monkeypatch.setattr(registration, "_DEFERRALS", [])
    monkeypatch.setattr(registration, "_PROBED", {})


def _deferring_rows_of(monkeypatch, iri, times=1):
    """`TypeSpec._register_row` raising a database error for the type
    `iri`, its first `times` calls (the database unreachable while it
    registers): the registration is left pending."""
    real = registration.TypeSpec._register_row
    left = [times]

    def register_row(self, force=False, *, versioned=False):
        if self.resource_type_uri == iri and left[0]:
            left[0] -= 1
            raise OperationalError("could not connect to server: Connection refused")
        return real(self, force, versioned=versioned)

    monkeypatch.setattr(registration.TypeSpec, "_register_row", register_row)


@pytest.mark.django_db
def test_a_failed_builds_pending_registration_does_not_revert_a_corrected_one(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, slug = "tests://PendingFailedBuild", "pending-failed-build"
    # The failed build's row write hits a database error: left pending.
    _deferring_rows_of(monkeypatch, iri)
    with pytest.raises(RuntimeError, match="the router factory fails"):
        scrud_django.ninja.api(
            types=[_named_spec(iri, slug, "name")],
            routers={"boom/": _failing_factory},
            ui_types=False,
            urls_namespace="pending-failed-build-a",
        )
    # Its pending registration went with its claim.
    assert slug not in registration._PENDING_REGISTRATIONS
    scrud_django.ninja.api(
        types=[_named_spec(iri, slug, "title")],
        ui_types=False,
        urls_namespace="pending-failed-build-b",
    )
    assert _stored_required(iri) == ["title"]
    # The next read writes nothing of the failed build back.
    with django_capture_on_commit_callbacks(execute=True):
        registration.get_resource_type_for(slug)
    assert _stored_required(iri) == ["title"]


@pytest.mark.django_db
def test_a_failed_versions_pending_registration_does_not_revert_a_corrected_one(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, slug, label = (
        "tests://PendingFailedVersion",
        "pending-failed-version",
        "pending-failed-version",
    )
    _deferring_rows_of(monkeypatch, iri)
    try:
        with pytest.raises(RuntimeError, match="the router factory fails"):
            scrud_django.ninja.api(
                label=label,
                types=[_named_spec(iri, slug, "name")],
                routers={"boom/": _failing_factory},
                ui_types=False,
            )
        # The label's first build failed, and is forgotten whole: its
        # pending registration with it.
        assert iri not in registration._PENDING_IRIS
        scrud_django.ninja.api(
            label=label, types=[_named_spec(iri, slug, "title")], ui_types=False
        )
        assert _stored_required(iri) == ["title"]
        with django_capture_on_commit_callbacks(execute=True):
            registration.retry_registration_of(iri)
        assert _stored_required(iri) == ["title"]
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_versions_pending_built_in_registration_is_retried_by_its_slug(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    """A version registers a built-in type while the database is
    unreachable: its registration is pending by IRI, and the type's first
    read in the version, by its slug (a collection document's, a UI page's),
    registers it rather than answer 404."""
    (spec,) = [
        spec
        for spec in registration.built_in_type_specs()
        if spec.slug == "workflow-policies"
    ]
    iri = spec.resource_type_uri
    # The retry registers it again (force): its module-level cache is
    # restored after the test, with the row the test's rollback restores.
    for name in ("WORKFLOW_POLICY_RESOURCE_TYPE_", "WORKFLOW_POLICY_REGISTRATION_"):
        monkeypatch.setattr(registration, name, getattr(registration, name))
    # Not stored yet (in the test's transaction): its policies, then its row.
    Resource.objects.filter(resource_type__type_uri=iri).delete()
    ResourceType.objects.filter(type_uri=iri).delete()
    _deferring_rows_of(monkeypatch, iri)
    spec.register(urls_func=lambda s: [s], label="r1")
    assert list(registration._PENDING_IRIS) == [iri]
    assert not ResourceType.objects.filter(type_uri=iri).exists()
    with serving_as("r1"), django_capture_on_commit_callbacks(execute=True):
        registered = registration.get_resource_type_for("workflow-policies")
    assert registered.type_uri == iri
    assert ResourceType.objects.filter(type_uri=iri).exists()
    assert iri not in registration._PENDING_IRIS


@pytest.mark.django_db
@pytest.mark.parametrize("label", [None, "pending-failed-registration"])
def test_a_failed_registrations_pending_row_does_not_revert_a_corrected_one(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks, label
):
    iri, slug = "tests://PendingFailedRegistration", "pending-failed-registration"
    _deferring_rows_of(monkeypatch, iri)
    try:
        # Its row write deferred, then its routes fail.
        with pytest.raises(RuntimeError, match="its routes fail"):
            _named_spec(iri, slug, "name").register(
                urls_func=_failing_urls, label=label
            )
        assert slug not in registration._PENDING_REGISTRATIONS
        assert iri not in registration._PENDING_IRIS
        _named_spec(iri, slug, "title").register(label=label)
        assert _stored_required(iri) == ["title"]
        with django_capture_on_commit_callbacks(execute=True):
            if label is None:
                registration.get_resource_type_for(slug)
            else:
                registration.retry_registration_of(iri)
        assert _stored_required(iri) == ["title"]
    finally:
        if label is not None:
            _reset_version(label)


@pytest.mark.django_db
def test_a_failed_registration_leaves_a_standing_ones_pending_row(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, slug = "tests://PendingStanding", "pending-standing"
    # Both registrations' row writes are deferred; the second, of the same
    # representation, then fails.
    _deferring_rows_of(monkeypatch, iri, times=2)
    _named_spec(iri, slug, "name").register()
    standing = registration._PENDING_REGISTRATIONS[slug]
    with pytest.raises(RuntimeError, match="its routes fail"):
        _named_spec(iri, slug, "name").register(urls_func=_failing_urls)
    # The standing registration is pending still: its row is written on the
    # next read.
    assert registration._PENDING_REGISTRATIONS[slug] is standing
    with django_capture_on_commit_callbacks(execute=True):
        registered = registration.get_resource_type_for(slug)
    assert registered.type_uri == iri
    assert _stored_required(iri) == ["name"]
    assert slug not in registration._PENDING_REGISTRATIONS


@pytest.mark.django_db
def test_a_forgotten_versions_pending_row_gives_way_to_a_standing_versions(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri = "tests://PendingStandingVersions"
    first, later = "pending-first-version", "pending-later-version"
    _deferring_rows_of(monkeypatch, iri, times=2)
    spec = _named_spec(iri, "first-slug", "name")
    try:
        spec.register(label=first)
        spec.with_slug("later-slug").register(label=later)
        # The first version's registration is pending (its slug is the
        # row's), until that version is forgotten: then the later one's.
        _reset_version(first)
        assert iri in registration._PENDING_IRIS
        with django_capture_on_commit_callbacks(execute=True):
            registered = registration.get_resource_type_for_iri(iri)
        assert registered.slug == "later-slug"
        assert iri not in registration._PENDING_IRIS
    finally:
        _reset_version(first)
        _reset_version(later)


class _Refused(Exception):
    """A write refused after it registered a type."""


@pytest.mark.django_db
def test_a_written_row_drops_the_types_pending_registrations_once_committed(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    from django.db import transaction

    iri, slug, label = "tests://PendingWritten", "pending-written", "pending-written"
    _deferring_rows_of(monkeypatch, iri, times=2)
    try:
        # Pending, by its slug and by its IRI.
        _named_spec(iri, slug, "name").register()
        _named_spec(iri, slug, "name").register(label=label)
        assert slug in registration._PENDING_REGISTRATIONS
        assert iri in registration._PENDING_IRIS
        # A registration writing the row in a transaction rolled back leaves
        # them pending: the row is not stored.
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            with pytest.raises(_Refused), transaction.atomic():
                _named_spec(iri, slug, "name").register()
                raise _Refused
        assert callbacks == []
        assert not ResourceType.objects.filter(type_uri=iri).exists()
        assert slug in registration._PENDING_REGISTRATIONS
        assert iri in registration._PENDING_IRIS
        # Committed, it drops them: the row is stored.
        with django_capture_on_commit_callbacks(execute=True):
            _named_spec(iri, slug, "name").register()
        assert _stored_required(iri) == ["name"]
        assert slug not in registration._PENDING_REGISTRATIONS
        assert iri not in registration._PENDING_IRIS
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_withdrawn_claim_leaves_a_pending_registration_not_its_own(
    isolated_pending, monkeypatch
):
    iri, slug = "tests://PendingNotItsOwn", "pending-not-its-own"
    _deferring_rows_of(monkeypatch, iri)

    def other():
        raise AssertionError("not run")

    def replaced_then_failing(slug):
        # Meanwhile, another registration is pending under the slug.
        registration._PENDING_REGISTRATIONS[slug] = other
        raise RuntimeError("its routes fail")

    with pytest.raises(RuntimeError, match="its routes fail"):
        _named_spec(iri, slug, "name").register(urls_func=replaced_then_failing)
    # The failed registration's claim takes only its own pending entry.
    assert registration._PENDING_REGISTRATIONS[slug] is other


@pytest.mark.django_db
def test_a_registration_no_longer_pending_never_comes_back(
    isolated_pending, monkeypatch
):
    iri, slug = "tests://PendingNoLonger", "pending-no-longer"
    _deferring_rows_of(monkeypatch, iri, times=2)
    _named_spec(iri, slug, "name").register()
    # Forgotten as pending (as a retry that commits forgets it).
    del registration._PENDING_REGISTRATIONS[slug]
    # A later registration, deferred, then failing, leaves nothing pending:
    # not the one forgotten before it.
    with pytest.raises(RuntimeError, match="its routes fail"):
        _named_spec(iri, slug, "name").register(urls_func=_failing_urls)
    assert slug not in registration._PENDING_REGISTRATIONS


@pytest.mark.django_db
def test_a_failed_registration_gives_its_slug_to_the_last_one_standing(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, slug = "tests://PendingThreeOnASlug", "pending-three-on-a-slug"
    # Three registrations' row writes are deferred; the third then fails.
    _deferring_rows_of(monkeypatch, iri, times=3)
    _named_spec(iri, slug, "name").register()
    first = registration._PENDING_REGISTRATIONS[slug]
    _named_spec(iri, slug, "name").register()
    second = registration._PENDING_REGISTRATIONS[slug]
    assert second is not first
    with pytest.raises(RuntimeError, match="its routes fail"):
        _named_spec(iri, slug, "name").register(urls_func=_failing_urls)
    # By slug, the last deferred of those standing is pending: the second.
    assert registration._PENDING_REGISTRATIONS[slug] is second
    with django_capture_on_commit_callbacks(execute=True):
        registration.get_resource_type_for(slug)
    assert _stored_required(iri) == ["name"]
    assert slug not in registration._PENDING_REGISTRATIONS


@pytest.mark.django_db
def test_a_forgotten_versions_pending_row_gives_way_to_the_next_version(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri = "tests://PendingThreeVersions"
    labels = ("pending-three-first", "pending-three-second", "pending-three-third")
    _deferring_rows_of(monkeypatch, iri, times=3)
    spec = _named_spec(iri, "three-first", "name")
    try:
        spec.register(label=labels[0])
        spec.with_slug("three-second").register(label=labels[1])
        spec.with_slug("three-third").register(label=labels[2])
        # By IRI, the first deferred of those standing is pending: once the
        # first version is forgotten, the second's (its slug the row's).
        _reset_version(labels[0])
        with django_capture_on_commit_callbacks(execute=True):
            registered = registration.get_resource_type_for_iri(iri)
        assert registered.slug == "three-second"
        assert iri not in registration._PENDING_IRIS
    finally:
        for label in labels:
            _reset_version(label)


@pytest.mark.django_db
def test_a_committed_row_keeps_the_types_pending_registration_under_another_slug(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri = "tests://PendingTwoSlugs"
    slug, other_slug = "pending-two-slugs", "pending-two-slugs-other"
    _deferring_rows_of(monkeypatch, iri, times=2)
    _named_spec(iri, slug, "name").register()
    _named_spec(iri, other_slug, "name").register()
    other = registration._PENDING_REGISTRATIONS[other_slug]
    with django_capture_on_commit_callbacks(execute=True):
        _named_spec(iri, slug, "name").register()
    # The row is stored with `slug`: its pending registration is dropped,
    # the one whose routes were built for the other slug is not.
    assert slug not in registration._PENDING_REGISTRATIONS
    assert registration._PENDING_REGISTRATIONS[other_slug] is other


@pytest.mark.django_db
def test_a_committed_row_keeps_another_types_pending_registration_on_its_slug(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, other_iri = "tests://PendingSharedSlug", "tests://PendingSharedSlugOther"
    slug = "pending-shared-slug"
    _deferring_rows_of(monkeypatch, other_iri)
    _named_spec(other_iri, slug, "name").register()
    other = registration._PENDING_REGISTRATIONS[slug]
    with django_capture_on_commit_callbacks(execute=True):
        _named_spec(iri, slug, "name").register()
    # Another type's row was written under the slug: the other type's
    # registration is still needed.
    assert registration._PENDING_REGISTRATIONS[slug] is other


@pytest.mark.django_db
def test_a_committed_retry_drops_its_types_other_pending_registrations_only(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, label = "tests://PendingRetrySiblings", "pending-retry-siblings"
    slug, other_slug = "pending-retry-siblings", "pending-retry-siblings-other"
    _deferring_rows_of(monkeypatch, iri, times=3)
    try:
        # Pending by its slug, by another slug and by its IRI.
        _named_spec(iri, slug, "name").register()
        _named_spec(iri, other_slug, "name").register()
        _named_spec(iri, slug, "name").register(label=label)
        other = registration._PENDING_REGISTRATIONS[other_slug]
        with django_capture_on_commit_callbacks(execute=True):
            registration.get_resource_type_for(slug)
        # The retry stored the row with `slug`: the registration pending by
        # the type's IRI goes with its own; the one under another slug stays.
        assert slug not in registration._PENDING_REGISTRATIONS
        assert iri not in registration._PENDING_IRIS
        assert registration._PENDING_REGISTRATIONS[other_slug] is other
    finally:
        _reset_version(label)


@pytest.mark.django_db
def test_a_committed_retry_keeps_what_was_deferred_on_its_slug_meanwhile(
    isolated_pending, monkeypatch, django_capture_on_commit_callbacks
):
    iri, other_iri = "tests://PendingRetryMeanwhile", "tests://PendingRetryOther"
    slug = "pending-retry-meanwhile"
    _deferring_rows_of(monkeypatch, iri)
    _deferring_rows_of(monkeypatch, other_iri)
    _named_spec(iri, slug, "name").register()
    with django_capture_on_commit_callbacks() as callbacks:
        registration.get_resource_type_for(slug)
    # Before the retry commits, another type's registration is deferred on
    # the slug: the retry, committed, does not take it.
    _named_spec(other_iri, slug, "name").register()
    other = registration._PENDING_REGISTRATIONS[slug]
    for callback in callbacks:
        callback()
    assert registration._PENDING_REGISTRATIONS[slug] is other


@pytest.mark.django_db
def test_hooks_whose_comparison_raises_are_another_representation(
    isolated_registries,
):
    iri = "tests://RaisingHooks"

    def spec(**hooks):
        return registration.json_resource_type_spec(
            iri, "raising-hooks", schema_func=_register_service_schema, **hooks
        )

    raising, plain = spec(content_filter=_RaisingValue()), spec()
    # Never an error out of the comparison: other hooks.
    assert registration.representation_differences(raising, plain) == ["options"]
    assert registration.representation_differences(plain, raising) == ["options"]
    for label, first, second in (
        ("raising-hooks-first", raising, plain),
        ("raising-hooks-second", plain, raising),
    ):
        scrud_django.ninja.api(label=label, types=[first], ui_types=False)
        try:
            with pytest.raises(ImproperlyConfigured) as raised:
                scrud_django.ninja.api(label=label, types=[second], ui_types=False)
            assert "options" in str(raised.value)
        finally:
            _reset_version(label)


@pytest.mark.django_db
def test_unversioned_hooks_whose_comparison_raises_are_replaced_with_a_warning(
    isolated_registries, caplog
):
    iri = "tests://RaisingHooksUnversioned"

    def spec(**hooks):
        return registration.json_resource_type_spec(
            iri, "raising-hooks-u", schema_func=_register_service_schema, **hooks
        )

    for number, (first, second) in enumerate(
        (
            (spec(content_filter=_RaisingValue()), spec()),
            (spec(), spec(content_filter=_RaisingValue())),
        )
    ):
        scrud_django.ninja.api(
            types=[first], ui_types=False, urls_namespace=f"raising-hooks-u{number}a"
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="scrud_django.core.types"):
            # Under the same slug, unversioned, other hooks replace them.
            scrud_django.ninja.api(
                types=[second],
                ui_types=False,
                urls_namespace=f"raising-hooks-u{number}b",
            )
        assert types._OPTIONS[iri] is second.options
        assert any(
            "replace different ones" in record.getMessage() for record in caplog.records
        ), caplog.records


def test_versioned_hooks_whose_comparison_raises_are_refused(monkeypatch):
    _empty_registries(monkeypatch)
    iri = "tests://RaisingHooksVersioned"
    raising, plain = TypeOptions(content_filter=_RaisingValue()), TypeOptions()
    for label, first, second in (
        ("raising-hooks-v1", raising, plain),
        ("raising-hooks-v2", plain, raising),
    ):
        register_type_options(iri, first, slug="raising-hooks-v", label=label)
        # Again within the version, with other hooks: refused.
        with pytest.raises(ImproperlyConfigured, match="again with other hooks"):
            register_type_options(iri, second, slug="raising-hooks-v", label=label)
        assert type_options(iri, label=label) is first
    # A version against the unversioned registration (of another type):
    # refused.
    other_iri = "tests://RaisingHooksAgainstUnversioned"
    register_type_options(other_iri, raising, slug="raising-hooks-u")
    with pytest.raises(ImproperlyConfigured, match="other hooks than its unversioned"):
        register_type_options(
            other_iri, plain, slug="raising-hooks-u", label="raising-hooks-v3"
        )


class _CodelessHook:
    """A callable object answering its name but raising for its code."""

    def __call__(self, request, resource_type, body, context):
        return True

    def __getattr__(self, name):
        if name == "__code__":
            raise ValueError("no code to show")
        if name == "__qualname__":
            return "_CodelessHook"
        raise AttributeError(name)


def test_hooks_whose_code_cannot_be_read_are_other_hooks(monkeypatch):
    _empty_registries(monkeypatch)
    iri, label = "tests://CodelessHooks", "codeless-hooks"
    first = TypeOptions(checks=(_CodelessHook(),))
    register_type_options(iri, first, slug="codeless", label=label)
    # Another such hook (by name and values the same, its code unreadable):
    # not the same, refused, not the ValueError.
    with pytest.raises(ImproperlyConfigured, match="again with other hooks"):
        register_type_options(
            iri, TypeOptions(checks=(_CodelessHook(),)), slug="codeless", label=label
        )
    assert type_options(iri, label=label) is first
    spec = registration.json_resource_type_spec(
        iri, "codeless", checks=(_CodelessHook(),)
    )
    other = registration.json_resource_type_spec(
        iri, "codeless", checks=(_CodelessHook(),)
    )
    assert registration.representation_differences(spec, other) == ["options"]


class _UncomparableCodeHook:
    """A callable object answering its name, and a ``__code__`` whose
    ``__eq__`` raises."""

    def __call__(self, request, resource_type, body, context):
        return True

    def __getattr__(self, name):
        if name == "__code__":
            return _RaisingValue()
        if name == "__qualname__":
            return "_UncomparableCodeHook"
        raise AttributeError(name)


def test_hooks_whose_code_cannot_be_compared_are_other_hooks(monkeypatch):
    _empty_registries(monkeypatch)
    iri, label = "tests://UncomparableCodeHooks", "uncomparable-code-hooks"
    first = TypeOptions(checks=(_UncomparableCodeHook(),))
    register_type_options(iri, first, slug="uncomparable", label=label)
    with pytest.raises(ImproperlyConfigured, match="again with other hooks"):
        register_type_options(
            iri,
            TypeOptions(checks=(_UncomparableCodeHook(),)),
            slug="uncomparable",
            label=label,
        )
    assert type_options(iri, label=label) is first
    # Against the unversioned registration (of another type) too.
    other_iri = "tests://UncomparableCodeHooksUnversioned"
    register_type_options(other_iri, first, slug="uncomparable-u")
    with pytest.raises(ImproperlyConfigured, match="other hooks than its unversioned"):
        register_type_options(
            other_iri,
            TypeOptions(checks=(_UncomparableCodeHook(),)),
            slug="uncomparable-u",
            label="uncomparable-code-hooks-v2",
        )
    spec, other = (
        registration.json_resource_type_spec(
            iri, "uncomparable", checks=(_UncomparableCodeHook(),)
        )
        for _ in range(2)
    )
    assert registration.representation_differences(spec, other) == ["options"]


class _AnyCodeHook(_UncomparableCodeHook):
    """A callable object answering a ``__code__`` equal to anything."""

    def __getattr__(self, name):
        if name == "__code__":
            return _AlwaysEqualContext()
        return super().__getattr__(name)


def test_hooks_whose_code_is_no_code_object_are_other_hooks():
    first, second = _AnyCodeHook(), _AnyCodeHook()
    assert first.__code__ == second.__code__
    # Not code: one only with itself.
    assert registration.representation_differences(
        registration.json_resource_type_spec("tests://AnyCode", "any", checks=(first,)),
        registration.json_resource_type_spec(
            "tests://AnyCode", "any", checks=(second,)
        ),
    ) == ["options"]


@pytest.mark.django_db
@pytest.mark.parametrize("label", ["v1\n", "V1", "v 1", "", "v\x85"])
def test_a_registration_helper_refuses_a_label_no_version_could_have(
    monkeypatch, label
):
    # A "v1\n" would register under a key no version can serve
    # (``serving_as`` refuses it): each helper refuses it first, with
    # ``serving_as``'s ValueError, registering nothing.
    from scrud_django.core import transitions
    from scrud_django.ninja.workflow import workflow_check

    from .models import Post

    monkeypatch.setattr(services, "versioned", {})
    monkeypatch.setattr(transitions, "_GOVERNED", {})
    monkeypatch.setattr(transitions, "_SERVED_BY", {})
    spec = registration.json_resource_type_spec(
        "tests://BadLabel", "bad-labels", schema_func=lambda: {}
    )
    for register in (
        lambda: spec.register(label=label),
        lambda: services.add_service(
            "tests://BadLabel", lambda request=None: "/x/", label=label
        ),
        lambda: registration.register_role_services(label=label),
        lambda: transitions.govern(
            Post,
            "tests://Post",
            state_of=lambda post: {},
            contexts_for=lambda post: [],
            label=label,
        ),
        lambda: workflow_check(
            "tests://Post", model=Post, state_of=lambda post: {}, label=label
        ),
        lambda: register_type_options(
            "tests://BadLabel", TypeOptions(), slug="bad-labels", label=label
        ),
    ):
        with pytest.raises(ValueError, match="label"):
            register()
    assert services.versioned == {}
    assert not any(iri == "tests://BadLabel" for _, iri in types._VERSIONED_OPTIONS), (
        types._VERSIONED_OPTIONS
    )
    assert not any(
        iri == "tests://BadLabel" for _, iri in types._VERSIONED_IRI_SLUGS
    ), types._VERSIONED_IRI_SLUGS
    assert transitions._GOVERNED == {} and transitions._SERVED_BY == {}
    assert "tests://BadLabel" not in registration._REPRESENTATIONS
    from scrud_django.models import ResourceType

    assert not ResourceType.objects.filter(type_uri="tests://BadLabel").exists()
