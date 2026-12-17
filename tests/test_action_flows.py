"""Events and action policies see the flow transitions a write records
(#70, spec ``2026-12-16-workflow-policies-by-role-design`` §4, "Events" and
"Action policies"): an ``OutboxEvent`` keeps its type-bound ``transitions``
and lists the writer's flow transitions under ``flow_transitions``; an
action policy's rules fire for a flow's transitions and the states entered
under it, each run's trigger naming the flow (``workflow``, its URN) and
its revision; at send time a run from a flow is judged under that flow's
adopted revision, and its recipients by their own grants.

The flows, types, grants and writes are `tests.test_flow_writes`' (the
"Review & approve" flow over ``tests://Note``)."""

import copy
import json

import pytest
from django.contrib.auth.models import User
from django.test import override_settings

from scrud_django.models import Resource
from scrud_django.outbox import send_actions
from scrud_django.outbox.models import ActionRun, OutboxEvent
from scrud_django.outbox.policies import ACTION_POLICY_SLUG
from scrud_django.outbox.resolution import (
    NO_WORKFLOW,
    STATE_LEFT,
    Skip,
    check_still_there,
    states_in_context,
)
from scrud_django.registration import ResourceRegistration

from . import action_kinds as recording
from .fixtures import iri_of, user_with
from .front_ends import serve_ninja
from .test_flow_writes import (
    NOTE,
    QUICK,
    QUICK_URN,
    URN,
    a_flow,
    a_type_bound_policy,
    an_instance,
    assert_put,
    flow_grant,
    plain_put,
)

KINDS = {"recording": recording.PATH}

RULE = {"to": "[]", "kind": "recording", "config": {}}


@pytest.fixture(autouse=True)
def outbox():
    """Notes' events recorded, the ``recording`` kind configured (and its
    record emptied before and after); no ``BASE_URL`` (no link)."""
    recording.reset()
    with override_settings(SCRUD_OUTBOX={"TYPES": [NOTE], "ACTION_KINDS": KINDS}):
        yield
    recording.reset()


def action_policy(context, *rules):
    """An ``ActionPolicy`` for notes in `context` with `rules` (each beside
    `RULE`)."""
    serve_ninja()
    return ResourceRegistration.register(
        {
            "rbac_context": context,
            "resource_type": NOTE,
            "rules": [{**copy.deepcopy(RULE), **rule} for rule in rules],
        },
        ACTION_POLICY_SLUG,
    )


def to(*users):
    """A rule's ``to`` naming each of `users` by IRI."""
    return json.dumps([iri_of(user) for user in users])


def reader(context="acme"):
    return user_with(({"http.GET": [NOTE]}, context))


def last_event():
    return OutboxEvent.objects.order_by("pk").last()


def runs():
    return list(ActionRun.objects.order_by("pk"))


def flow_trigger(actor, *, context="acme", state="awaiting_approval", **changes):
    """The trigger of review's ``submit`` (revision 1) in `context`."""
    return {
        "context": context,
        "state": state,
        "transition": "submit",
        "prior_state": "filling",
        "leaving": False,
        "actor": iri_of(actor),
        "workflow": URN,
        "revision": 1,
        **changes,
    }


def delivered():
    return [(run.pk, user.pk) for run, user in recording.DELIVERED]


@pytest.mark.django_db
def test_event_has_flow_transitions(front_end):
    a_flow()
    a_type_bound_policy(NOTE, "delta")
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        (plain_put(), "acme"),
        (flow_grant(["submit"]), "delta"),
        (plain_put(), "delta"),
    )
    submit_in = {
        "transition": "submit",
        "prior_state": "filling",
        "proposed_state": "awaiting_approval",
        "leaving": False,
    }

    # A context only the flow decides in: no type-bound entry.
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    event = last_event()
    assert event.transitions == []
    assert event.flow_transitions == [
        {"context": "acme", "workflow": URN, "revision": 1, **submit_in}
    ]

    # Beside a type-bound policy: its entry as before, the flow's beside it.
    resource = an_instance(front_end, "a", "delta")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    event = last_event()
    assert event.transitions == [{"context": "delta", **submit_in, "error": None}]
    assert event.flow_transitions == [
        {"context": "delta", "workflow": URN, "revision": 1, **submit_in}
    ]

    # Without a flow, as before: the type-bound entry and no flow transition.
    plain = user_with((plain_put(), "delta"))
    resource = an_instance(front_end, "a", "delta")
    assert_put(front_end, plain, resource, 200, step="awaiting_approval")
    event = last_event()
    assert event.transitions == [{"context": "delta", **submit_in, "error": None}]
    assert event.flow_transitions == []

    # Invalid under the flow (the plain grant allows it): no flow
    # transition, and no entry for the context.
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="no state at all")
    event = last_event()
    assert (event.transitions, event.flow_transitions) == ([], [])

    # A superuser is outside every flow: none recorded.
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, root, resource, 200, step="awaiting_approval")
    event = last_event()
    assert (event.transitions, event.flow_transitions) == ([], [])


@pytest.mark.django_db
def test_transition_rule_fires_from_flow(front_end):
    a_flow()
    a_type_bound_policy(NOTE, "delta")
    action_policy("acme", {"on": {"transition": "submit"}})
    action_policy("delta", {"on": {"transition": "submit"}})
    writer = user_with(
        (flow_grant(["submit"]), "acme"), (flow_grant(["submit"]), "delta")
    )

    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = runs()
    assert run.context == "acme"
    assert run.trigger == flow_trigger(writer)

    # Beside a type-bound policy: one run from each policy the transition
    # came from, the type-bound one's trigger as before.
    ActionRun.objects.all().delete()
    resource = an_instance(front_end, "a", "delta")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    type_bound, from_flow = runs()
    expected = flow_trigger(writer, context="delta")
    assert type_bound.trigger == {
        k: v for k, v in expected.items() if k not in ("workflow", "revision")
    }
    assert from_flow.trigger == expected

    # A transition of another name fires nothing.
    ActionRun.objects.all().delete()
    approver = user_with((flow_grant(["approve"]), "acme"))
    resource = an_instance(front_end, "a", "acme", step="awaiting_approval")
    assert_put(front_end, approver, resource, 200, step="approved")
    assert runs() == []


@pytest.mark.django_db
def test_enter_rule_fires_from_flow(front_end):
    a_flow()
    a_flow(QUICK_URN, QUICK)
    action_policy(
        "acme",
        {"on": {"enter": "awaiting_approval"}},
        {"on": {"enter": "*"}},
        {"on": {"enter": "filling"}},
    )
    writer = user_with(
        (flow_grant(["submit"]), "acme"), (flow_grant(["park"], QUICK_URN), "acme")
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    # By rule, then by flow (by URN: quick's first).
    assert [(r.rule["on"], r.trigger) for r in runs()] == [
        ({"enter": "awaiting_approval"}, flow_trigger(writer)),
        (
            {"enter": "*"},
            flow_trigger(writer, state="waiting", transition="park", prior_state="open")
            | {"workflow": QUICK_URN},
        ),
        ({"enter": "*"}, flow_trigger(writer)),
    ]


@pytest.mark.django_db
def test_flow_run_sent_without_type_bound_policy(front_end):
    a_flow()
    writer = user_with((flow_grant(["submit"]), "acme"))
    recipient = reader()
    # ``to`` may read the trigger's flow.
    names_flow = f'trigger.workflow == "{URN}" && trigger.revision == 1'
    action_policy(
        "acme",
        {
            "on": {"enter": "awaiting_approval"},
            "to": f"{names_flow} ? {to(recipient)} : []",
        },
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = runs()
    stored = Resource.objects.get(pk=resource.pk)
    # No type-bound policy is in effect there; the run's flow is.
    with pytest.raises(Skip) as raised:
        states_in_context(stored, "acme")
    assert raised.value.reason == NO_WORKFLOW
    assert states_in_context(stored, "acme", workflow=URN) == {"awaiting_approval"}
    assert check_still_there(run, stored) == {"awaiting_approval"}

    assert send_actions() == 1
    run.refresh_from_db()
    assert (run.status, run.reason) == ("done", "")
    assert delivered() == [(run.pk, recipient.pk)]


@pytest.mark.django_db
def test_flow_run_skipped_when_state_left(front_end):
    a_flow()
    # The type-bound policy in acme names the states otherwise ("waiting"
    # for "awaiting_approval"): the run is judged under its flow.
    a_type_bound_policy(
        NOTE,
        "acme",
        QUICK
        | {
            "transitions": {
                "park": {"from": "open", "to": "waiting"},
                "finish": {"from": "waiting", "to": "closed"},
            }
        },
    )
    writer = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    recipient = reader()
    action_policy("acme", {"on": {"enter": "awaiting_approval"}, "to": to(recipient)})
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = [r for r in runs() if r.trigger.get("workflow") == URN]
    assert check_still_there(run, Resource.objects.get(pk=resource.pk)) == {
        "awaiting_approval"
    }

    assert_put(front_end, writer, resource, 200, step="approved")
    ActionRun.objects.exclude(pk=run.pk).delete()
    with pytest.raises(Skip) as raised:
        check_still_there(run, Resource.objects.get(pk=resource.pk))
    assert raised.value.reason == STATE_LEFT
    assert send_actions() == 1
    run.refresh_from_db()
    assert (run.status, run.reason) == ("skipped", STATE_LEFT)
    assert delivered() == []


@pytest.mark.django_db
@pytest.mark.parametrize("gone", ["deleted", "unadopted", "out of its domain"])
def test_flow_run_skipped_when_flow_gone(front_end, gone):
    policy = a_flow()
    writer = user_with((flow_grant(["submit"]), "acme"))
    recipient = reader()
    action_policy(
        "acme",
        {"on": {"enter": "awaiting_approval"}, "to": to(recipient)},
        {
            "on": {"transition": "submit"},
            "to": to(recipient),
            "only_if_may_act": True,
        },
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    entering, moving = runs()

    policy = Resource.objects.get(pk=policy.pk)
    if gone == "deleted":
        policy.delete()
    else:
        content = dict(policy.content)
        if gone == "unadopted":
            content["adopted"] = None
        else:
            content["domain"] = ["tests://PartnerProfiles"]
        policy.content = content
        policy.save()

    stored = Resource.objects.get(pk=resource.pk)
    with pytest.raises(Skip) as raised:
        states_in_context(stored, "acme", workflow=URN)
    assert raised.value.reason == NO_WORKFLOW
    # A transition rule is not skipped (the transition happened); asked
    # whether a recipient may act, it has no state to act from.
    assert check_still_there(moving, stored) == frozenset()

    assert send_actions() == 2
    entering.refresh_from_db()
    moving.refresh_from_db()
    assert (entering.status, entering.reason) == ("skipped", NO_WORKFLOW)
    assert (moving.status, moving.reason) == ("done", "")
    assert delivered() == []


@pytest.mark.django_db
def test_superuser_write_fires_no_flow_rule(front_end):
    a_flow()
    a_type_bound_policy(NOTE, "delta")
    action_policy("acme", {"on": {"enter": "*"}}, {"on": {"transition": "submit"}})
    action_policy("delta", {"on": {"enter": "*"}}, {"on": {"transition": "submit"}})
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)

    resource = an_instance(front_end, "a", "acme")
    ActionRun.objects.all().delete()  # the create's, server code's
    assert_put(front_end, root, resource, 200, step="awaiting_approval")
    assert runs() == []

    resource = an_instance(front_end, "a", "delta")
    ActionRun.objects.all().delete()
    assert_put(front_end, root, resource, 200, step="awaiting_approval")
    assert [r.trigger for r in runs()] == [
        {
            "context": "delta",
            "state": "awaiting_approval",
            "transition": "submit",
            "prior_state": "filling",
            "leaving": False,
            "actor": iri_of(root),
        }
    ] * 2


@pytest.mark.django_db
def test_only_if_may_act_uses_recipient_grants(front_end):
    a_flow()
    writer = user_with((flow_grant(["submit"]), "acme"))
    approver = user_with((flow_grant(["approve"]), "acme"))
    submitter = user_with((flow_grant(["submit"]), "acme"))
    elsewhere = user_with(
        (flow_grant(["approve"]), "beta"), ({"http.GET": [NOTE]}, "acme")
    )
    looker = reader()
    action_policy(
        "acme",
        {
            "on": {"enter": "awaiting_approval"},
            "to": to(approver, submitter, elsewhere, looker),
            "only_if_may_act": True,
        },
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = runs()
    assert send_actions() == 1
    run.refresh_from_db()
    assert run.status == "done"
    # Only the approver may move it out of awaiting_approval under the flow.
    assert delivered() == [(run.pk, approver.pk)]
