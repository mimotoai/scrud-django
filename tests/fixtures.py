import contextlib
import dataclasses
import json
import os
import threading
import time
from http import server
from multiprocessing import Process
from uuid import uuid4

import pytest
from django.conf import settings
from django.db import connection, connections
from django.test import override_settings
from django.urls import reverse
from django.utils.http import quote_etag
from django.utils.timezone import now
from scoped_rbac.models import Role, RoleAssignment
from scoped_rbac.rbac_contexts import DEFAULT_CONTEXT

from scrud_django import collection_type_uri_for
from scrud_django.registration import ResourceRegistration
from scrud_django.ui.branches import UI_BRANCH_TYPE_URI
from scrud_django.ui.types import UI_COMPONENT_TYPE_URI, UI_STYLESHEET_TYPE_URI
from scrud_django.utils import http_date_for

from .factories import UserFactory
from .rbac_defaults import TYPE_URI_PARTNER_PROFILES
from .settings import NO_DRF


@contextlib.contextmanager
def ignoring_search_deprecation():
    """Build the deprecated haystack adapter without its warning, leaving the
    once-a-process flags (``search._WARNED``) as they were."""
    import warnings

    from scrud_django import search

    flags = set(search._WARNED)
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r"^scrud_django\.search(_indexes)?\.\w+ is deprecated",
                category=DeprecationWarning,
            )
            yield
    finally:
        search._WARNED.clear()
        search._WARNED.update(flags)


__all__ = [
    'ROOT_PATH',
    'DATA_PATH',
    'RESOURCE_ENDPOINT_PREFIX',
    'RESOURCE_ENDPOINT_DETAIL_NAME',
    'RESOURCE_ENDPOINT_LIST_NAME',
    'admin_login',
    'http_static_server',
    'last_modified_for',
    'login_no_roles',
    'login_other_context',
    'partner_profile_post_data',
    'partner_profiles',
    'regular_login',
    'role_allow_all',
    'role_todo_creator',
    'serialize_page',
    'serialize_resource_envelope',
    'serialize_resource',
    'todo_creator_login',
    'todo_item',
    'todo_list',
    'todo_owner_login',
    'todo_viewer_login',
    'todo_writer_login',
    'todo_reader_login',
    'ui_acme_stylesheet_login',
    'ui_alice_login',
    'ui_author_login',
    'ui_bob_login',
    'ui_reader_login',
    'ui_stylesheet_author_login',
    'unapply_a_scrud_migration',
]

UI_TYPE_URIS = (UI_COMPONENT_TYPE_URI, UI_STYLESHEET_TYPE_URI)

ROOT_PATH = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(ROOT_PATH, 'data')


# RESOURCE

RESOURCE_ENDPOINT_PREFIX = "partner-profiles"
RESOURCE_ENDPOINT_DETAIL_NAME = f"{RESOURCE_ENDPOINT_PREFIX}-detail"
RESOURCE_ENDPOINT_LIST_NAME = f"{RESOURCE_ENDPOINT_PREFIX}-list"


def isolate_representations(monkeypatch):
    """The representations and kind claims registered in the process
    (`scrud_django.registration._REPRESENTATIONS`, one per type IRI: a
    stored type's representation, or a computed type's claim), and the
    router factories' document claims (`_ROUTER_DOCUMENTS`), as they
    are, for a test registering its own type IRIs with representations
    of its own, test by test: what it registers is forgotten after it."""
    from scrud_django import registration

    monkeypatch.setattr(
        registration,
        "_REPRESENTATIONS",
        {
            iri: dataclasses.replace(
                entry,
                registrants=dict(entry.registrants),
                claims=dict(entry.claims),
                computed_specs=dict(entry.computed_specs),
            )
            for iri, entry in registration._REPRESENTATIONS.items()
        },
    )
    monkeypatch.setattr(
        registration, "_ROUTER_DOCUMENTS", set(registration._ROUTER_DOCUMENTS)
    )
    monkeypatch.setattr(registration, "_CODE_SCHEMAS", dict(registration._CODE_SCHEMAS))


def forget_pending_slugs(*slugs):
    """Forget the registrations pending by each of `slugs`
    (`scrud_django.registration._PENDING_REGISTRATIONS`) and the deferrals
    recorded behind them (`_DEFERRALS`), so that none is pending in their
    place in a later test."""
    from scrud_django import registration

    with registration._PENDING_LOCK:
        registration._DEFERRALS[:] = [
            deferral
            for deferral in registration._DEFERRALS
            if not (
                deferral.pending is registration._PENDING_REGISTRATIONS
                and deferral.key in slugs
            )
        ]
        for slug in slugs:
            registration._PENDING_REGISTRATIONS.pop(slug, None)


def unapply_a_scrud_migration(alias="default"):
    """Record scrud_django's latest migration as not applied on database
    `alias`, inside the test's transaction (rolled back after it): the
    database then counts as not migrated (``scrud_migrations_pending``),
    as before ``migrate`` of an upgrade, though its tables are there."""
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder

    recorded = MigrationRecorder(connections[alias]).migration_qs.filter(
        app="scrud_django"
    )
    recorded.filter(pk=recorded.order_by("-name")[0].pk).delete()


def last_modified_for(resource):
    return http_date_for(resource.modified_at)


def serialize_page(resources, front_end="drf"):
    """A page of partner-profiles `resources` as `front_end` answers it."""
    return {
        'count': 1,
        'page_count': 1,
        'next': None,
        'previous': None,
        'content': [
            serialize_resource_envelope(resource, front_end) for resource in resources
        ],
    }


def serialize_resource_envelope(resource, front_end="drf"):
    """The envelope of the partner-profiles `resource` as `front_end` answers
    it."""
    from .front_ends import api_url

    return {
        'content': resource.content,
        'last_modified': last_modified_for(resource),
        'etag': quote_etag(resource.etag),
        'href': "http://testserver"
        + api_url(front_end, RESOURCE_ENDPOINT_DETAIL_NAME, args=[resource.id]),
    }


def serialize_resource(resource):
    return resource.content


def register_test_types():
    """Register the test types, whichever URLconf the test serves (the
    front_end fixture's included): with DRF by importing ``tests.urls``,
    whose registrations store them; without (``SCRUD_TEST_NO_DRF``) from the
    specs of those ninja serves (`tests.resource_types.ninja_type_specs`).
    A type already stored is not written again."""
    if NO_DRF:
        from .resource_types import ninja_type_specs

        for spec in ninja_type_specs():
            spec.register()
    else:
        reverse("todo-lists-list", urlconf="tests.urls")


@pytest.fixture
def role_allow_all(db):
    role = Role(
        definition=True,
        etag=uuid4().hex,
        modified_at=now(),
    )
    role.save()
    return role


@pytest.fixture
def role_todo_creator(db):
    role = Role(
        definition={
            "http.GET": ["tests://ToDo"],
            "http.POST": ["tests://ToDo"],
            "http.PUT": {
                "tests://ToDo": {
                    "condition": {
                        "operator": "scrud_workflow",
                        "authorized_transitions": ["cancel"],
                    }
                }
            },
        },
        etag=uuid4().hex,
        modified_at=now(),
    )
    role.save()
    return role


@pytest.fixture
def regular_login(db, role_allow_all):
    user = UserFactory()
    RoleAssignment(
        user=user,
        role=role_allow_all,
        rbac_context="",
        etag=uuid4().hex,
        modified_at=now(),
    ).save()
    return user


@pytest.fixture
def admin_login(db):
    return UserFactory(is_staff=True, is_superuser=True)


@pytest.fixture
def login_no_roles(db):
    return UserFactory()


@pytest.fixture
def login_other_context(db):
    """A user who may GET, PUT and DELETE partner profiles only in the context
    "other": past the view-level check, but unable to read a resource in ""."""
    role = Role(
        definition={
            method: [TYPE_URI_PARTNER_PROFILES]
            for method in ("http.GET", "http.PUT", "http.DELETE")
        },
        etag=uuid4().hex,
        modified_at=now(),
    )
    role.save()
    user = UserFactory()
    RoleAssignment(
        user=user,
        role=role,
        rbac_context="other",
        etag=uuid4().hex,
        modified_at=now(),
    ).save()
    return user


@pytest.fixture
def todo_creator_login(db, role_todo_creator):
    user = UserFactory()
    RoleAssignment(
        user=user,
        role=role_todo_creator,
        rbac_context=DEFAULT_CONTEXT,
        etag=uuid4().hex,
        modified_at=now(),
    ).save()
    return user


TYPE_URI_TODO_LIST = "tests://TodoList"


def assign_role(definition, *rbac_contexts):
    """A new user assigned a new role with `definition` in each of
    `rbac_contexts`."""
    role = Role(definition=definition, etag=uuid4().hex, modified_at=now())
    role.save()
    user = UserFactory()
    for rbac_context in rbac_contexts:
        RoleAssignment(
            user=user,
            role=role,
            rbac_context=rbac_context,
            etag=uuid4().hex,
            modified_at=now(),
        ).save()
    return user


def user_with(*grants):
    """A user holding each ``(role definition, context)`` of `grants`, each
    a role of its own."""
    user = UserFactory()
    for definition, context in grants:
        role = Role(definition=definition, etag=uuid4().hex, modified_at=now())
        role.save()
        RoleAssignment(
            user=user,
            role=role,
            rbac_context=context,
            etag=uuid4().hex,
            modified_at=now(),
        ).save()
    return user


@pytest.fixture
def todo_owner_login(db):
    """May read, update and delete to-do lists in "project-a", create them
    there, and read the UI components and stylesheets."""
    readable = [
        TYPE_URI_TODO_LIST,
        collection_type_uri_for(TYPE_URI_TODO_LIST),
        *UI_TYPE_URIS,
    ]
    return assign_role(
        {
            "http.GET": readable,
            "http.PUT": [TYPE_URI_TODO_LIST],
            "http.DELETE": [TYPE_URI_TODO_LIST],
            "http.POST": [
                TYPE_URI_TODO_LIST,
                collection_type_uri_for(TYPE_URI_TODO_LIST),
            ],
        },
        "project-a",
    )


@pytest.fixture
def todo_reader_login(db):
    """May only read to-do lists in "project-a"."""
    return assign_role(
        {
            "http.GET": [
                TYPE_URI_TODO_LIST,
                collection_type_uri_for(TYPE_URI_TODO_LIST),
            ]
        },
        "project-a",
    )


@pytest.fixture
def todo_list(db):
    """A to-do list in "project-a" with two items, the second one done."""
    register_test_types()
    return ResourceRegistration.register(
        {
            "title": "Groceries",
            "rbac_context": "project-a",
            "items": [
                {"text": "Buy milk", "done": False},
                {"text": "Buy eggs", "done": True},
            ],
        },
        "todo-lists",
    )


@pytest.fixture
def ui_author_login(db):
    """May read and write UI components and stylesheets (in the default
    context, where components are stored)."""
    types = [uri for t in UI_TYPE_URIS for uri in (t, collection_type_uri_for(t))]
    return assign_role(
        {f"http.{m}": types for m in ("GET", "POST", "PUT", "DELETE")},
        DEFAULT_CONTEXT,
    )


@pytest.fixture
def ui_reader_login(db):
    """May read to-do lists in "project-a", but holds no grant on the UI
    components and stylesheets."""
    return assign_role(
        {
            "http.GET": [
                TYPE_URI_TODO_LIST,
                collection_type_uri_for(TYPE_URI_TODO_LIST),
            ]
        },
        "project-a",
    )


@pytest.fixture
def ui_stylesheet_author_login(db):
    """May write UI stylesheets (not components) in "project-a" only."""
    types = [UI_STYLESHEET_TYPE_URI, collection_type_uri_for(UI_STYLESHEET_TYPE_URI)]
    return assign_role(
        {f"http.{m}": types for m in ("GET", "POST", "PUT", "DELETE")}, "project-a"
    )


def assign_ui_role(type_uris, rbac_context):
    """A new user who may read and write resources of `type_uris` (and
    their collections) in `rbac_context` only."""
    types = [uri for t in type_uris for uri in (t, collection_type_uri_for(t))]
    return assign_role(
        {f"http.{m}": types for m in ("GET", "POST", "PUT", "DELETE")}, rbac_context
    )


@pytest.fixture
def ui_alice_login(db):
    """May read and write UI branches, components and stylesheets in "alice"
    only."""
    return assign_ui_role((UI_BRANCH_TYPE_URI, *UI_TYPE_URIS), "alice")


@pytest.fixture
def ui_bob_login(db):
    """May read and write UI branches, components and stylesheets in "bob"
    only."""
    return assign_ui_role((UI_BRANCH_TYPE_URI, *UI_TYPE_URIS), "bob")


@pytest.fixture
def ui_acme_stylesheet_login(db):
    """May write UI stylesheets (not components, not branches) in "acme"
    only."""
    return assign_ui_role((UI_STYLESHEET_TYPE_URI,), "acme")


TYPE_URI_TODO = "tests://ToDo"


@pytest.fixture
def todo_item(db):
    """A workflow-governed to-do in the default context, "not started"."""
    register_test_types()
    return ResourceRegistration.register(
        {
            "title": "Buy milk",
            "status": "not started",
            "priority": "medium",
            "assignee": "http://somewhere.example/someone",
        },
        "todos",
    )


@pytest.fixture
def todo_viewer_login(db):
    """May only read to-dos in the default context."""
    return assign_role({"http.GET": [TYPE_URI_TODO]}, DEFAULT_CONTEXT)


@pytest.fixture
def todo_writer_login(db):
    """May PUT to-dos whose status stays "not started" or becomes anything,
    but not read them: the condition's message must stay hidden."""
    return assign_role(
        {
            "http.PUT": {
                TYPE_URI_TODO: {
                    "condition": 'status != "done"',
                    "message": "Done is not for you",
                }
            }
        },
        DEFAULT_CONTEXT,
    )


def http_process_server():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    os.chdir(path)
    server_address = ('localhost', 8123)
    httpd = server.HTTPServer(server_address, server.SimpleHTTPRequestHandler)
    httpd.serve_forever()


@pytest.fixture
def http_static_server():
    p = Process(target=http_process_server, args=())
    p.start()

    yield

    p.join(timeout=1)
    p.kill()


@pytest.fixture
def partner_profile_post_data():
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        'static',
        'post_partner_profile.json',
    )
    with open(path) as f:
        return json.loads(f.read())


@pytest.fixture
def partner_profiles(db, partner_profile_post_data):
    register_test_types()
    return ResourceRegistration.register(
        content=partner_profile_post_data, register_type='partner-profiles'
    )


TWO_WRITERS = pytest.mark.skipif(
    connection.vendor == "sqlite", reason="SQLite runs one writer at a time"
)


def run_together(first, second, *, delay):
    """Run `first` and, `delay` seconds later, `second`, in two threads (two
    connections); their results (or the exceptions they raised)."""
    results = {}

    def run(name, function, wait):
        time.sleep(wait)
        try:
            results[name] = function()
        except Exception as exc:  # noqa: BLE001 - reported to the test
            results[name] = exc
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=run, args=("first", first, 0)),
        threading.Thread(target=run, args=("second", second, delay)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results["first"], results["second"]


def uniform_errors_set(uniform):
    """scoped-rbac's ``UNIFORM_ERRORS`` set to `uniform`, as settings to
    override."""
    return override_settings(
        SCOPED_RBAC=dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    )


def isolate_code_families(monkeypatch):
    """The families declared in code (`scrud_django.families.type_family`),
    as they are, for a test declaring its own: what it declares is
    forgotten after it."""
    from scrud_django.core import families

    monkeypatch.setattr(families, "_code_families", dict(families._code_families))


def store_defined_type(type_uri, slug, schema, context, *, served=None):
    """The type `type_uri` stored (`registration.store_type`, revision 1,
    on `type_db`) with the ``TypeDefinition`` resource defining it, as a
    definition written through the API leaves them (its write hooks not
    run): only a type with a definition is served by its family (R10).
    `served` is the definition's ``served`` map (``{"*": "latest"}`` by
    default). Returns the type's row."""
    from scrud_django.core.families import SERVED_EVERYWHERE, TYPE_DEFINITION_TYPE_URI
    from scrud_django.models import Resource
    from scrud_django.registration import (
        get_resource_type_for_iri,
        store_type,
        type_db,
    )

    row = store_type(type_uri, slug, 1, schema, context, using=type_db())
    definition_type = get_resource_type_for_iri(TYPE_DEFINITION_TYPE_URI)
    content = {
        "type_uri": type_uri,
        "slug": slug,
        "revision": 1,
        "schema": schema,
        "context": context,
        "served": dict(SERVED_EVERYWHERE if served is None else served),
    }
    ResourceRegistration.register_instance(
        Resource(content=content, resource_type=definition_type)
    )
    return row


# Action policies (#63): a code family (`ACTION_PREFIX`) whose types are
# stored with their definitions, the two-state flow ``filling --submit-->
# awaiting`` stored for each in "org", and the README's Participant grant
# (``when`` the requester is the assignee of the stored state), as
# `tests.test_my_work` has them; shared by the action run tests.

ACTION_PREFIX = "https://action-resolution.test/types/"
CHECKLIST = ACTION_PREFIX + "Checklist"
CHECKLIST_SLUG = "action-resolution-checklists"
OVERLAPPING = ACTION_PREFIX + "Overlapping"
OVERLAPPING_SLUG = "action-resolution-overlapping"
FAMILY_SCHEMA = {"type": "object"}
FAMILY_CONTEXT = {"@context": {"state": "https://action-resolution.test/terms/state"}}

FLOW = {
    "initial_states": {"filling": 'state == "filling"'},
    "states": {"awaiting": 'state == "awaiting"'},
    "transitions": {"submit": {"from": "filling", "to": "awaiting"}},
}

#: A flow whose states overlap: content ready and filling is in both.
OVERLAPPING_FLOW = {
    "initial_states": {"filling": 'state == "filling"'},
    "states": {"awaiting": "ready == true"},
    "transitions": {"submit": {"from": "filling", "to": "awaiting"}},
}

ASSIGNEE_ACTS = (
    "prior_states.exists(s, s in stored.assignees"
    " && stored.assignees[s] == requester.iri)"
)

#: The README's Participant's ``http.PUT`` grant on a type.
PARTICIPANT_PUT = {
    "condition": {
        "operator": "scrud_workflow",
        "authorized_transitions": ["__SAME_STATE__", "submit"],
        "when": ASSIGNEE_ACTS,
    }
}

ASSIGNEE = 'content.assignees[trigger.state]'


@contextlib.contextmanager
def serving_action_family(monkeypatch):
    """The code family `ACTION_PREFIX`, forgotten after the block, served by
    the ninja test API (`tests.ninja_urls`)."""
    from django.urls import clear_url_caches, set_urlconf

    from scrud_django import families as public

    from .front_ends import serve_ninja

    isolate_code_families(monkeypatch)
    public.type_family(ACTION_PREFIX)
    with override_settings(ROOT_URLCONF="tests.ninja_urls"):
        clear_url_caches()
        set_urlconf(None)
        serve_ninja()
        try:
            yield
        finally:
            clear_url_caches()
            set_urlconf(None)


def flow_type(type_uri=CHECKLIST, slug=CHECKLIST_SLUG, flow=FLOW):
    """`type_uri` stored under its family with its definition, and `flow`
    stored for it in "org"."""
    from scrud_django.registration import workflow_policy_resource_type

    row = store_defined_type(type_uri, slug, FAMILY_SCHEMA, FAMILY_CONTEXT)
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {"resource_type": type_uri, **flow, "rbac_context": "org"},
        "workflow-policies",
    )
    return row


def participant(*type_uris, get=True, put=True, superuser=False):
    """A user holding, in "org", the README's Participant grant on each of
    `type_uris`: ``http.GET`` (unless not `get`) and the conditional
    ``http.PUT`` (unless not `put`)."""
    definition = {}
    if get:
        definition["http.GET"] = list(type_uris)
    if put:
        definition["http.PUT"] = {t: PARTICIPANT_PUT for t in type_uris}
    user = user_with((definition, "org")) if definition else UserFactory()
    if superuser:
        user.is_superuser = True
        user.save()
    return user


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    from django.test import RequestFactory
    from scoped_rbac import iris

    return iris.user_iri(RequestFactory().get("/"), user)


def store(row, *, state="filling", context="org", **content):
    """A resource of the type `row` in `context`, in `state`, with
    `content` beside them."""
    from scrud_django.models import Resource

    return Resource.objects.create(
        resource_type=row,
        content={"rbac_context": context, "state": state, **content},
        etag=uuid4().hex,
        modified_at=now(),
    )


def run_for(resource, *, on=None, to=ASSIGNEE, state="filling", **rule):
    """A recorded run of `resource` in "org": a rule ``on`` entering
    `state` (unless `on` says otherwise) sending to `to`, triggered by
    entering `state` by ``submit``."""
    from scrud_django.outbox.models import ActionRun

    return ActionRun.objects.create(
        type_uri=resource.resource_type.type_uri,
        resource_pk=str(resource.pk),
        context="org",
        policy_pk="1",
        rule={
            "on": {"enter": state} if on is None else on,
            "to": to,
            "kind": "email",
            "config": {"subject": "s", "body": "b"},
            **rule,
        },
        trigger={
            "context": "org",
            "state": state,
            "transition": "submit",
            "prior_state": None,
            "leaving": False,
            "actor": None,
        },
    )
