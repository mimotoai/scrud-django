"""Deciding an action run when it is sent (#63, spec
``2026-12-12-action-policies-design`` §4, steps 1-5): the instance reread
(`load_instance`), still in the run's context and state
(`check_still_there`), the recipients its rule's ``to`` names that are
users, active, may GET it under the one API version the sender serves and,
with ``only_if_may_act``, have an exit out of its state
(`resolve_recipients`), and its link (`instance_href`).

A code family (`PREFIX`) whose types are stored with their definitions,
the two-state flow ``filling --submit--> awaiting`` stored for each in
"org", and the README's Participant grant (``when`` the requester is the
assignee of the stored state), as `tests.test_my_work` has them."""

import logging
import sys
from uuid import uuid4

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, override_settings
from django.urls import clear_url_caches, set_urlconf
from django.utils.timezone import now
from scoped_rbac import iris

from scrud_django import families as public
from scrud_django.core import types
from scrud_django.core.versions import versions
from scrud_django.models import Resource, ResourceType
from scrud_django.outbox.models import ActionRun
from scrud_django.outbox.requests import outbox_request
from scrud_django.outbox.resolution import (
    Recipient,
    Skip,
    check_still_there,
    instance_href,
    load_instance,
    resolve_recipients,
    serving_outbox_version,
    states_in_context,
)
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url, serve_ninja

PREFIX = "https://action-resolution.test/types/"
CHECKLIST = PREFIX + "Checklist"
CHECKLIST_SLUG = "action-resolution-checklists"
OVERLAPPING = PREFIX + "Overlapping"
OVERLAPPING_SLUG = "action-resolution-overlapping"
SCHEMA = {"type": "object"}
CONTEXT = {"@context": {"state": "https://action-resolution.test/terms/state"}}
BASE_URL = "https://outbox.example"

#: `tests.action_resolution_urls`: the API version ``action-v1`` serving
#: `GUARDED`, whose ``object_checks`` refuse a hidden object. Named here,
#: not imported: the sender loads it (``ensure_hooks_loaded``).
VERSIONED_URLCONF = "tests.action_resolution_urls"
VERSION_LABEL = "action-v1"
GUARDED = "https://action-resolution.test/types/Guarded"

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


@pytest.fixture(autouse=True)
def served(monkeypatch):
    """The code family `PREFIX`, forgotten after the test, served by the
    ninja test API (`tests.ninja_urls`)."""
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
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
    row = store_defined_type(type_uri, slug, SCHEMA, CONTEXT)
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
    return iris.user_iri(RequestFactory().get("/"), user)


def store(row, *, state="filling", context="org", **content):
    """A resource of the type `row` in `context`, in `state`, with
    `content` beside them."""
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


def resolve(run, resource):
    with serving_outbox_version():
        states = check_still_there(run, resource)
        return resolve_recipients(run, resource, states, outbox_request())


def users_of(recipients):
    return [recipient.user for recipient in recipients]


# Step 1: reread


@pytest.mark.django_db
def test_load_instance_rereads_the_resource():
    row = flow_type()
    resource = store(row)
    run = run_for(resource)
    resource.content["state"] = "awaiting"
    resource.save()
    loaded = load_instance(run, "default")
    assert loaded.pk == resource.pk
    assert loaded.content["state"] == "awaiting"


@pytest.mark.django_db
def test_deleted_instance_skips():
    row = flow_type()
    resource = store(row)
    run = run_for(resource)
    resource.delete()
    with pytest.raises(Skip) as raised:
        load_instance(run, "default")
    assert raised.value.reason == "deleted"


@pytest.mark.django_db
def test_deleted_type_skips():
    """The type's row gone (its resources first: they protect it), or a
    run whose pk now names a resource of another type: deleted."""
    row = flow_type()
    resource = store(row)
    run = run_for(resource)
    other = store(flow_type(OVERLAPPING, OVERLAPPING_SLUG, OVERLAPPING_FLOW))
    resource.delete()
    ResourceType.objects.filter(pk=row.pk).delete()
    with pytest.raises(Skip) as raised:
        load_instance(run, "default")
    assert raised.value.reason == "deleted"

    run.resource_pk = str(other.pk)
    with pytest.raises(Skip) as raised:
        load_instance(run, "default")
    assert raised.value.reason == "deleted"


# Step 2: still there


@pytest.mark.django_db
def test_still_there_answers_the_state():
    resource = store(flow_type())
    assert check_still_there(run_for(resource), resource) == {"filling"}


@pytest.mark.django_db
def test_context_left_skips():
    resource = store(flow_type(), context="legal")
    with pytest.raises(Skip) as raised:
        check_still_there(run_for(resource), resource)
    assert raised.value.reason == "context left"


@pytest.mark.django_db
def test_state_left_skips():
    resource = store(flow_type(), state="awaiting")
    with pytest.raises(Skip) as raised:
        check_still_there(run_for(resource, state="filling"), resource)
    assert raised.value.reason == "state left"


@pytest.mark.django_db
def test_no_workflow_skips():
    """No workflow policy in effect in the run's context now (the policy
    was deleted after the run was recorded)."""
    row = flow_type()
    resource = store(row)
    run = run_for(resource)
    Resource.objects.filter(
        resource_type__type_uri=workflow_policy_resource_type().type_uri
    ).delete()
    with pytest.raises(Skip) as raised:
        check_still_there(run, resource)
    assert raised.value.reason == "no workflow"
    with pytest.raises(Skip):
        states_in_context(resource, "org")


@pytest.mark.django_db
def test_ambiguous_content_counts_its_matching_states():
    row = flow_type(OVERLAPPING, OVERLAPPING_SLUG, OVERLAPPING_FLOW)
    resource = store(row, ready=True)
    assert states_in_context(resource, "org") == {"filling", "awaiting"}
    assert check_still_there(run_for(resource, state="filling"), resource) == {
        "filling",
        "awaiting",
    }
    assert check_still_there(run_for(resource, state="awaiting"), resource) == {
        "filling",
        "awaiting",
    }


@pytest.mark.django_db
def test_a_broken_policy_lookup_propagates():
    """Two stored policies for the type in the context: the lookup's
    ``ImproperlyConfigured`` is the sender's failed attempt, not a skip."""
    resource = store(flow_type())
    # Raw-saved, after the resource: the API refuses a second policy, and
    # the resource's own save would fail on it.
    Resource.objects.create(
        resource_type=workflow_policy_resource_type(),
        content={"resource_type": CHECKLIST, **FLOW, "rbac_context": "org"},
        etag=uuid4().hex,
        modified_at=now(),
    )
    with pytest.raises(ImproperlyConfigured):
        check_still_there(run_for(resource), resource)


@pytest.mark.django_db
def test_transition_rule_is_not_skipped_when_state_changed():
    """A transition happened: the run is not skipped when the instance has
    moved on, nor left the context; its states are those it is in now."""
    resource = store(flow_type(), state="filling")
    run = run_for(resource, on={"transition": "submit"}, state="awaiting")
    assert check_still_there(run, resource) == {"filling"}
    moved = store(resource.resource_type, context="legal")
    run = run_for(moved, on={"transition": "submit"}, state="awaiting")
    assert check_still_there(run, moved) == {"filling"}


# Steps 3-5: recipients


@pytest.mark.django_db
def test_recipient_from_assignees_is_resolved():
    row = flow_type()
    me = participant(CHECKLIST)
    resource = store(row, assignees={"filling": iri_of(me)})
    assert resolve(run_for(resource), resource) == [Recipient(me, iri_of(me))]


@pytest.mark.django_db
def test_unknown_iri_and_inactive_user_are_dropped(caplog):
    row = flow_type()
    me = participant(CHECKLIST)
    gone = participant(CHECKLIST)
    gone.is_active = False
    gone.save()
    unknown = "urn:scoped-rbac:user:999999"
    resource = store(row)
    run = run_for(resource, to=f'["{unknown}", "{iri_of(gone)}", "{iri_of(me)}"]')
    with caplog.at_level(logging.INFO, logger="scrud_django.workflow_actions"):
        assert users_of(resolve(run, resource)) == [me]
    dropped = [
        r.getMessage()
        for r in caplog.records
        if r.name == "scrud_django.workflow_actions" and r.levelno == logging.INFO
    ]
    assert any(unknown in m and f"run {run.pk}" in m for m in dropped), dropped
    assert any(iri_of(gone) in m and f"run {run.pk}" in m for m in dropped), dropped


@pytest.mark.django_db
def test_duplicate_iri_resolves_once(monkeypatch):
    """An IRI listed twice, and two IRIs naming one user, give one
    recipient: the first IRI that named them."""
    row = flow_type()
    me = participant(CHECKLIST)
    mailbox = "mailto:me@example.org"
    default = iris.user_from_iri

    def user_from_iri(request, iri):
        return me if iri == mailbox else default(request, iri)

    monkeypatch.setattr(iris, "user_from_iri", user_from_iri)
    resource = store(row)
    run = run_for(resource, to=f'["{iri_of(me)}", "{mailbox}", "{iri_of(me)}"]')
    assert resolve(run, resource) == [Recipient(me, iri_of(me))]


@pytest.mark.django_db
def test_recipient_without_get_is_dropped(caplog):
    row = flow_type()
    reader = participant(CHECKLIST)
    blind = participant(CHECKLIST, get=False)
    resource = store(row)
    run = run_for(resource, to=f'["{iri_of(blind)}", "{iri_of(reader)}"]')
    with caplog.at_level(logging.INFO, logger="scrud_django.workflow_actions"):
        assert users_of(resolve(run, resource)) == [reader]
    assert any(
        iri_of(blind) in r.getMessage() and f"run {run.pk}" in r.getMessage()
        for r in caplog.records
        if r.name == "scrud_django.workflow_actions"
    )


@pytest.mark.django_db
def test_only_if_may_act_drops_a_user_without_an_exit():
    """The assignee of ``awaiting``, which has no exit: notified without
    ``only_if_may_act``, dropped with it."""
    row = flow_type()
    me = participant(CHECKLIST)
    resource = store(row, state="awaiting", assignees={"awaiting": iri_of(me)})
    assert users_of(resolve(run_for(resource, state="awaiting"), resource)) == [me]
    run = run_for(resource, state="awaiting", only_if_may_act=True)
    assert resolve(run, resource) == []


@pytest.mark.django_db
def test_only_if_may_act_keeps_an_exit_answered_yes():
    row = flow_type()
    me = participant(CHECKLIST)
    other = participant(CHECKLIST)
    resource = store(row, assignees={"filling": iri_of(me)})
    run = run_for(
        resource, to=f'["{iri_of(other)}", "{iri_of(me)}"]', only_if_may_act=True
    )
    assert users_of(resolve(run, resource)) == [me]


@pytest.mark.django_db
def test_only_if_may_act_keeps_a_depends_exit():
    """A ``http.PUT`` whose condition reads the body depends: kept, with
    and without ``BASE_URL`` (the asking request's host is lent only when
    there is one)."""
    row = flow_type()
    me = user_with(
        (
            {
                "http.GET": [CHECKLIST],
                "http.PUT": {CHECKLIST: {"condition": "owner == requester.iri"}},
            },
            "org",
        )
    )
    resource = store(row, owner=iri_of(me))
    run = run_for(resource, to=f'"{iri_of(me)}"', only_if_may_act=True)
    assert users_of(resolve(run, resource)) == [me]
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        assert users_of(resolve(run, resource)) == [me]


@pytest.mark.django_db
def test_superuser_is_asked_by_grants_only():
    """A superuser may GET anything, but is notified with
    ``only_if_may_act`` only on their own grants, as my-work lists them."""
    row = flow_type()
    boss = UserFactory(is_superuser=True)
    acting_boss = participant(CHECKLIST, superuser=True)
    resource = store(
        row, assignees={"filling": iri_of(acting_boss)}, owner=iri_of(boss)
    )
    to = f'["{iri_of(boss)}", "{iri_of(acting_boss)}"]'
    assert users_of(resolve(run_for(resource, to=to), resource)) == [
        boss,
        acting_boss,
    ]
    run = run_for(resource, to=to, only_if_may_act=True)
    assert users_of(resolve(run, resource)) == [acting_boss]


@pytest.mark.django_db
def test_get_follows_the_api_versions_object_checks(monkeypatch):
    """Under ``SCRUD_OUTBOX["API_VERSION"]`` the GET is asked as the
    version's detail route asks it: its type's ``object_checks`` refuse a
    hidden object, so its recipient is dropped, and let the other be read.
    The version and its hooks are loaded by `serving_outbox_version`
    (``ensure_hooks_loaded``), as in a sender process that never served a
    request: neither is loaded when the test starts."""
    monkeypatch.setattr(types, "_loaded", False)
    monkeypatch.delitem(sys.modules, VERSIONED_URLCONF, raising=False)
    assert VERSION_LABEL not in versions()
    with override_settings(
        ROOT_URLCONF=VERSIONED_URLCONF, SCRUD_OUTBOX={"API_VERSION": VERSION_LABEL}
    ):
        clear_url_caches()
        set_urlconf(None)
        try:
            with serving_outbox_version():
                row = ResourceType.objects.get(type_uri=GUARDED)
                reader = user_with(({"http.GET": [GUARDED]}, "org"))

                def recipients(hidden):
                    resource = Resource.objects.create(
                        resource_type=row,
                        content={"rbac_context": "org", "hidden": hidden},
                        etag=uuid4().hex,
                        modified_at=now(),
                    )
                    run = run_for(resource, to=f'"{iri_of(reader)}"')
                    return users_of(
                        resolve_recipients(run, resource, frozenset(), outbox_request())
                    )

                assert recipients(hidden=False) == [reader]
                assert recipients(hidden=True) == []
        finally:
            clear_url_caches()
            set_urlconf(None)


# The link and the version


@pytest.mark.django_db
def test_href_is_the_instances_detail_url():
    row = flow_type()
    resource = store(row)
    path = api_url(
        "ninja", "family-detail", kwargs={"type_slug": row.slug, "slug": resource.pk}
    )
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        with serving_outbox_version():
            assert instance_href(resource, outbox_request()) == BASE_URL + path


@pytest.mark.django_db
def test_href_none_without_base_url():
    resource = store(flow_type())
    with serving_outbox_version():
        assert instance_href(resource, outbox_request()) is None


@pytest.mark.django_db
def test_href_none_without_a_route_logs_no_error(caplog):
    """An API that mounts no family router has no route for a family
    type: no link, and nothing logged at ERROR."""
    resource = store(flow_type())
    with override_settings(
        ROOT_URLCONF="tests.family_off_urls", SCRUD_OUTBOX={"BASE_URL": BASE_URL}
    ):
        clear_url_caches()
        set_urlconf(None)
        with caplog.at_level(logging.DEBUG), serving_outbox_version():
            assert instance_href(resource, outbox_request()) is None
    clear_url_caches()
    set_urlconf(None)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.django_db
def test_api_version_naming_no_version_raises():
    with override_settings(SCRUD_OUTBOX={"API_VERSION": "no-such-version"}):
        with pytest.raises(ImproperlyConfigured, match="no-such-version"):
            with serving_outbox_version():
                pass
