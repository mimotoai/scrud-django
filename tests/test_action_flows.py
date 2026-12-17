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

from scrud_django.core.moves import Answer, may_act_on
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
from scrud_django.workflow import WORKFLOW_POLICY_REVISION_SLUG

from . import action_kinds as recording
from .fixtures import iri_of, user_with
from .front_ends import serve_ninja
from .test_flow_writes import (
    NOTE,
    QUICK,
    QUICK_URN,
    REVIEW_SUBMIT_ONLY,
    URN,
    a_flow,
    a_type_bound_policy,
    an_instance,
    assert_put,
    flow_grant,
    leave_acme_for_beta,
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


OTHER_URN = "urn:scrud:workflow:tests:other"
# Another flow sharing review's "awaiting_approval", whose only exit from it
# is "reject".
OTHER = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {
        "awaiting_approval": 'step == "awaiting_approval"',
        "rejected": 'step == "rejected"',
    },
    "transitions": {
        "submit": {"from": "filling", "to": "awaiting_approval"},
        "reject": {"from": "awaiting_approval", "to": "rejected"},
    },
}


def type_bound_grant(*transitions):
    """A plain ``scrud_workflow`` grant (no ``policy``) of `transitions`
    on notes, and reading them."""
    return {
        "http.GET": [NOTE],
        "http.PUT": {
            NOTE: {
                "condition": {
                    "operator": "scrud_workflow",
                    "authorized_transitions": list(transitions),
                }
            }
        },
    }


@pytest.mark.django_db
def test_only_if_may_act_counts_the_runs_own_flow(front_end):
    """A flow's run goes to a recipient who may make a move of that flow
    out of the state, not one of another flow's state of the same name."""
    a_flow()
    a_flow(OTHER_URN, OTHER)
    writer = user_with((flow_grant(["submit"]), "acme"))
    approver = user_with((flow_grant(["approve"]), "acme"))
    rejecter = user_with((flow_grant(["reject"], OTHER_URN), "acme"))
    action_policy(
        "acme",
        {
            "on": {"transition": "submit"},
            "to": to(rejecter, approver),
            "only_if_may_act": True,
        },
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = runs()
    assert run.trigger["workflow"] == URN
    assert send_actions() == 1
    assert delivered() == [(run.pk, approver.pk)]


@pytest.mark.django_db
def test_only_if_may_act_counts_type_bound_moves_for_a_type_bound_run(front_end):
    """A type-bound run goes to a recipient with a type-bound move out of
    the state (as before #70), not to one whose only exit from a state of
    the same name is a flow's. The type-bound policy here has no exit from
    "awaiting_approval"; the other flow's "reject" is one (answered
    depends: the type-bound policy decides the write by its body)."""
    a_flow(OTHER_URN, OTHER)
    a_type_bound_policy(NOTE, "delta", REVIEW_SUBMIT_ONLY)
    writer = user_with((plain_put(), "delta"))
    rejecter = user_with((flow_grant(["reject"], OTHER_URN), "delta"))
    action_policy(
        "delta",
        {
            "on": {"enter": "awaiting_approval"},
            "to": to(rejecter),
            "only_if_may_act": True,
        },
    )
    resource = an_instance(front_end, "a", "delta")
    ActionRun.objects.all().delete()  # the create's
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = runs()
    assert "workflow" not in run.trigger
    stored = Resource.objects.get(pk=resource.pk)
    (exit_,) = may_act_on(rejecter, stored, grants_only=True).exits
    assert (exit_.name, exit_.from_state, exit_.policy) == (
        "reject",
        "awaiting_approval",
        OTHER_URN,
    )
    assert exit_.answer is not Answer.NO
    assert send_actions() == 1
    run.refresh_from_db()
    assert run.status == "done"
    assert delivered() == []


@pytest.mark.django_db
def test_flow_run_state_left_when_adopted_revision_moves_on(front_end):
    """A flow's enter run is judged under the revision adopted now: one
    without the state entered leaves it."""
    policy = a_flow()
    writer = user_with((flow_grant(["submit"]), "acme"))
    recipient = reader()
    action_policy("acme", {"on": {"enter": "awaiting_approval"}, "to": to(recipient)})
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")
    (run,) = runs()

    # Revision 2 has no "awaiting_approval": submit goes straight on.
    policy = Resource.objects.get(pk=policy.pk)
    policy.content = dict(policy.content, last_revision=2)
    policy.save()
    ResourceRegistration.register(
        {
            "policy": str(policy.pk),
            "rbac_context": "flows",
            "revision": 2,
            "initial_states": {"filling": 'step == "filling"'},
            "states": {"approved": 'step == "approved"'},
            "transitions": {"submit": {"from": "filling", "to": "approved"}},
        },
        WORKFLOW_POLICY_REVISION_SLUG,
    )
    policy.content = dict(policy.content, adopted=2)
    policy.save()

    with pytest.raises(Skip) as raised:
        check_still_there(run, Resource.objects.get(pk=resource.pk))
    assert raised.value.reason == STATE_LEFT
    assert send_actions() == 1
    run.refresh_from_db()
    assert (run.status, run.reason) == ("skipped", STATE_LEFT)
    assert delivered() == []


@pytest.mark.django_db
def test_w018_is_silent_where_a_role_names_a_covering_flow(front_end):
    """An action policy for notes in a context no type-bound policy governs
    fires for a flow's transitions there: ``scrud_django.W018`` warns only
    while no role assigned there names a flow covering the type."""
    from scrud_django.outbox.checks import check_stored_action_policies

    a_flow()
    stored = action_policy("acme", {"on": {"enter": "awaiting_approval"}})

    def w018():
        found = check_stored_action_policies(None, databases=["default"])
        return [f for f in found if f.id == "scrud_django.W018"]

    (found,) = w018()
    assert str(stored.pk) in found.msg
    user_with((flow_grant(["submit"]), "acme"))
    assert w018() == []


@pytest.mark.django_db
def test_leaving_a_flows_only_context_fires_only_when_allowed(front_end):
    """Final review Important 1 (Ruling F-a): a write leaving a context where
    only the writer's flows apply, refused there for want of a grant of
    the leaving transition, runs no action for it; allowed, it does."""
    a_flow()
    action_policy("acme", {"on": {"transition": "approve"}})
    in_beta = (plain_put(), "beta")
    submit_only = user_with((flow_grant(["submit"]), "acme"), in_beta)
    leave_acme_for_beta(front_end, submit_only, 403)
    assert runs() == []
    assert last_event().action == "CREATE"

    approver = user_with((flow_grant(["approve"]), "acme"), in_beta)
    leave_acme_for_beta(front_end, approver, 200)
    (run,) = runs()
    assert run.trigger == flow_trigger(
        approver,
        state=None,
        transition="approve",
        prior_state="awaiting_approval",
        leaving=True,
    )
