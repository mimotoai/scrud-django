"""Deciding an action run when it is sent (#63, spec
``2026-12-12-action-policies-design`` §4, steps 1-5): the instance reread
(`load_instance`), still in the run's context and state
(`check_still_there`), the recipients its rule's ``to`` names that are
users, active, may GET it under the one API version the sender serves and,
with ``only_if_may_act``, have an exit out of its state
(`resolve_recipients`), and its link (`instance_href`).

The family types, flows, grants and runs are `tests.fixtures`' action
helpers (`flow_type`, `participant`, `store`, `run_for`)."""

import logging
import sys
from contextlib import contextmanager
from uuid import uuid4

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.urls import clear_url_caches, set_urlconf
from django.utils.timezone import now
from scoped_rbac import iris

from scrud_django.core import types
from scrud_django.core.versions import versions
from scrud_django.models import Resource, ResourceType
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
from scrud_django.registration import workflow_policy_resource_type

from .factories import UserFactory
from .fixtures import (
    CHECKLIST,
    FLOW,
    OVERLAPPING,
    OVERLAPPING_FLOW,
    OVERLAPPING_SLUG,
    flow_type,
    iri_of,
    participant,
    run_for,
    serving_action_family,
    store,
    user_with,
)
from .front_ends import api_url

BASE_URL = "https://outbox.example"

#: `tests.action_resolution_urls`: the API version ``action-v1`` serving
#: `GUARDED`, whose ``object_checks`` refuse a hidden object. Named here,
#: not imported: the sender loads it (``ensure_hooks_loaded``).
VERSIONED_URLCONF = "tests.action_resolution_urls"
VERSION_LABEL = "action-v1"
GUARDED = "https://action-resolution.test/types/Guarded"


@pytest.fixture(autouse=True)
def served(monkeypatch):
    """The code family `ACTION_PREFIX`, served by the ninja test API."""
    with serving_action_family(monkeypatch):
        yield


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
    moved on, nor left the context; with ``only_if_may_act`` (which asks of
    them) its states are those it is in now."""
    resource = store(flow_type(), state="filling")
    run = run_for(
        resource, on={"transition": "submit"}, state="awaiting", only_if_may_act=True
    )
    assert check_still_there(run, resource) == {"filling"}
    moved = store(resource.resource_type, context="legal")
    run = run_for(
        moved, on={"transition": "submit"}, state="awaiting", only_if_may_act=True
    )
    assert check_still_there(run, moved) == {"filling"}


@pytest.mark.django_db
def test_transition_rule_without_only_if_may_act_looks_up_no_policy(monkeypatch):
    """A transition rule without ``only_if_may_act`` asks of no state: no
    workflow policy is looked up, so a broken one (two policies for the
    type in the context) neither fails it nor keeps its recipients from
    being resolved; with ``only_if_may_act`` the lookup's
    ``ImproperlyConfigured`` still propagates."""
    from scrud_django.outbox import resolution

    row = flow_type()
    me = participant(CHECKLIST)
    resource = store(row, assignees={"awaiting": iri_of(me)})
    Resource.objects.create(
        resource_type=workflow_policy_resource_type(),
        content={"resource_type": CHECKLIST, **FLOW, "rbac_context": "org"},
        etag=uuid4().hex,
        modified_at=now(),
    )
    looked_up = []
    real = resolution.workflow_policies_for

    def workflow_policies_for(*args, **kwargs):
        looked_up.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(resolution, "workflow_policies_for", workflow_policies_for)
    run = run_for(resource, on={"transition": "submit"}, state="awaiting")
    assert check_still_there(run, resource) == frozenset()
    assert looked_up == []
    with serving_outbox_version():
        recipients = resolve_recipients(run, resource, frozenset(), outbox_request())
    assert users_of(recipients) == [me]
    acting = run_for(
        resource, on={"transition": "submit"}, state="awaiting", only_if_may_act=True
    )
    with pytest.raises(ImproperlyConfigured):
        check_still_there(acting, resource)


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
def test_a_recipient_expression_error_names_the_run(caplog):
    """``to`` failing over the content (a missing key) sends to no one,
    and its WARNING names the run (spec §4 step 3)."""
    resource = store(flow_type())
    run = run_for(resource, to="content.nobody['x']")
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"):
        assert resolve(run, resource) == []
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert f"action run {run.pk}" in warning.getMessage()


@pytest.mark.django_db
def test_one_recipients_error_is_kept_to_them_when_errors_are_asked(monkeypatch):
    """With ``errors``, a recipient whose resolution raises is left out and
    named in ``errors``, the others still decided; without, it propagates;
    an ``ImproperlyConfigured`` propagates either way."""
    row = flow_type()
    first, second = participant(CHECKLIST), participant(CHECKLIST)
    resource = store(row)
    run = run_for(resource, to=f'["{iri_of(first)}", "{iri_of(second)}"]')
    default = iris.user_from_iri
    raised = [RuntimeError("the directory is down")]

    def user_from_iri(request, iri):
        if iri == iri_of(first):
            raise raised[0]
        return default(request, iri)

    monkeypatch.setattr(iris, "user_from_iri", user_from_iri)
    errors = []
    with serving_outbox_version():
        found = resolve_recipients(
            run, resource, frozenset(), outbox_request(), errors=errors
        )
        assert users_of(found) == [second]
        assert errors == [f"{iri_of(first)}: the directory is down"]
        with pytest.raises(RuntimeError):
            resolve_recipients(run, resource, frozenset(), outbox_request())
        raised[0] = ImproperlyConfigured("misconfigured")
        with pytest.raises(ImproperlyConfigured):
            resolve_recipients(run, resource, frozenset(), outbox_request(), errors=[])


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


@contextmanager
def versioned_api(monkeypatch):
    """`VERSIONED_URLCONF` as ``ROOT_URLCONF``, built afresh in the block
    (neither the version nor the hooks loaded when it starts) and forgotten
    after: the label reset (`_reset_version`) and the module dropped from
    ``sys.modules`` before and after, the URL caches cleared after however
    the block ends. So a test using it passes alone, repeated and in any
    order, whatever imported the URLconf before."""
    from scrud_django.ninja.api import _reset_version

    def forget():
        sys.modules.pop(VERSIONED_URLCONF, None)
        _reset_version(VERSION_LABEL)

    monkeypatch.setattr(types, "_loaded", False)
    forget()
    try:
        with override_settings(ROOT_URLCONF=VERSIONED_URLCONF):
            clear_url_caches()
            set_urlconf(None)
            yield
    finally:
        clear_url_caches()
        set_urlconf(None)
        forget()


def guarded(hidden=False):
    """A `GUARDED` resource in "org"."""
    return Resource.objects.create(
        resource_type=ResourceType.objects.get(type_uri=GUARDED),
        content={"rbac_context": "org", "hidden": hidden},
        etag=uuid4().hex,
        modified_at=now(),
    )


@pytest.mark.django_db
def test_get_follows_the_api_versions_object_checks(monkeypatch):
    """Under ``SCRUD_OUTBOX["API_VERSION"]`` the GET is asked as the
    version's detail route asks it: its type's ``object_checks`` refuse a
    hidden object, so its recipient is dropped, and let the other be read.
    The version and its hooks are loaded by `serving_outbox_version`
    (``ensure_hooks_loaded``), as in a sender process that never served a
    request: neither is loaded when the test starts (`versioned_api`)."""
    with versioned_api(monkeypatch):
        assert VERSION_LABEL not in versions()
        with (
            override_settings(SCRUD_OUTBOX={"API_VERSION": VERSION_LABEL}),
            serving_outbox_version(),
        ):
            reader = user_with(({"http.GET": [GUARDED]}, "org"))

            def recipients(hidden):
                resource = guarded(hidden)
                run = run_for(resource, to=f'"{iri_of(reader)}"')
                return users_of(
                    resolve_recipients(run, resource, frozenset(), outbox_request())
                )

            assert recipients(hidden=False) == [reader]
            assert recipients(hidden=True) == []
    assert VERSION_LABEL not in versions()


@pytest.mark.django_db
def test_the_emailed_link_is_the_api_versions_detail_url(monkeypatch):
    """Sent under ``SCRUD_OUTBOX["API_VERSION"]``, the email's ``href`` is
    the instance's detail URL in that version (its namespace, its slug),
    on ``BASE_URL``'s host."""
    from django.core import mail

    from scrud_django.outbox import send_actions

    with versioned_api(monkeypatch):
        with override_settings(
            SCRUD_OUTBOX={"API_VERSION": VERSION_LABEL, "BASE_URL": BASE_URL}
        ):
            with serving_outbox_version():
                reader = user_with(({"http.GET": [GUARDED]}, "org"))
                resource = guarded()
            run = run_for(
                resource,
                on={"transition": "submit"},
                to=f'"{iri_of(reader)}"',
                config={"subject": "s", "body": "{{ href }}"},
            )
            assert send_actions() == 1
    (sent,) = mail.outbox
    assert sent.to == [reader.email]
    assert sent.body == f"{BASE_URL}/{VERSION_LABEL}/action-guarded/{resource.pk}/"
    run.refresh_from_db()
    assert run.status == "done"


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
    try:
        with override_settings(
            ROOT_URLCONF="tests.family_off_urls", SCRUD_OUTBOX={"BASE_URL": BASE_URL}
        ):
            clear_url_caches()
            set_urlconf(None)
            with caplog.at_level(logging.DEBUG), serving_outbox_version():
                assert instance_href(resource, outbox_request()) is None
    finally:
        clear_url_caches()
        set_urlconf(None)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.django_db
def test_api_version_naming_no_version_raises():
    with override_settings(SCRUD_OUTBOX={"API_VERSION": "no-such-version"}):
        with pytest.raises(ImproperlyConfigured, match="no-such-version"):
            with serving_outbox_version():
                pass
