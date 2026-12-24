"""Grants naming a workflow flow decide writes (#70, spec §4, "The write
check"): a ``scrud_workflow`` grant with a ``policy`` allows a write when
the write's transition under that flow's adopted revision is one it lists
(``["*"]``: any) and its ``when`` holds, reading ``prior_states`` and
``transition`` under that flow; a context's type-bound policy still refuses
an invalid write; a plain grant is restricted by no workflow; the decision
records the writer's flow transitions in each context."""

import json
import pickle

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from scoped_rbac.models import RoleAssignment

from scrud_django.core import authz
from scrud_django.core.decisions import (
    ContextDecision,
    FlowTransition,
    WorkflowDecision,
    same_transitions,
)
from scrud_django.core.signals import scrud_post_save
from scrud_django.core.workflow import NoWorkflowPolicyDenied, Update, workflow_check
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_URI,
    TransitionData,
)

from .fixtures import user_with
from .front_ends import api_url
from .test_policy_revisions import admin, draft, put_policy

NOTE = "tests://Note"
PP = "tests://PartnerProfiles"
WFP = WORKFLOW_POLICY_TYPE_URI
WFPR = WORKFLOW_POLICY_REVISION_TYPE_URI
WORKFLOW_ERROR = "http://api.openteams.com/http-problem/workflow-transition-invalid"

URN = "urn:scrud:workflow:tests:review-and-approve"
QUICK_URN = "urn:scrud:workflow:tests:quick"

# "Review & approve": filling -> awaiting_approval -> approved.
REVIEW = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {
        "awaiting_approval": 'step == "awaiting_approval"',
        "approved": 'step == "approved"',
    },
    "transitions": {
        "submit": {"from": "filling", "to": "awaiting_approval"},
        "approve": {"from": "awaiting_approval", "to": "approved"},
    },
}
# Its first revision, without ``approve`` (`test_star_transitions_with_policy`).
REVIEW_SUBMIT_ONLY = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"awaiting_approval": 'step == "awaiting_approval"'},
    "transitions": {"submit": {"from": "filling", "to": "awaiting_approval"}},
}
# Another flow over the same content, with states of its own names.
QUICK = {
    "initial_states": {"open": 'step == "filling"'},
    "states": {
        "waiting": 'step == "awaiting_approval"',
        "closed": 'step == "approved"',
    },
    "transitions": {
        "park": {"from": "open", "to": "waiting"},
        "close": {"from": "open", "to": "closed"},
    },
}

# The types in the flows' domain, by kind: type IRI, slug and the content
# each needs.
TYPES = {
    "a": (NOTE, "workflow-notes", {}),
    "b": (PP, "partner-profiles", {"name": "acme-profile"}),
}


def a_flow(urn=URN, states=REVIEW, *, adopt=True, domain=(NOTE, PP), context="flows"):
    """A domain policy stored in `context` (any context serves every
    other), its revision 1 of `states` adopted (or not)."""
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {
            "rbac_context": context,
            "urn": urn,
            "name": "Review & approve",
            "domain": list(domain),
            "last_revision": 1,
            "adopted": 1 if adopt else None,
        },
        "workflow-policies",
    )
    ResourceRegistration.register(
        {"policy": str(policy.pk), "rbac_context": context, "revision": 1} | states,
        WORKFLOW_POLICY_REVISION_SLUG,
    )
    return policy


def a_type_bound_policy(type_iri, context, states=REVIEW):
    workflow_policy_resource_type()
    return ResourceRegistration.register(
        {"resource_type": type_iri, "rbac_context": context} | states,
        "workflow-policies",
    )


def an_instance(front_end, kind="a", context="acme", step="filling"):
    api_url(front_end, "workflow-notes-list")  # the test types' routes
    _, slug, base = TYPES[kind]
    return ResourceRegistration.register(
        {**base, "step": step, "rbac_context": context}, slug
    )


def flow_condition(transitions, policy=URN, when=None):
    condition = {
        "operator": "scrud_workflow",
        "policy": policy,
        "authorized_transitions": list(transitions),
    }
    if when is not None:
        condition["when"] = when
    return {"condition": condition}


def flow_grant(transitions, policy=URN, *, types=(NOTE, PP), when=None):
    """A role granting the flow's `transitions` on `types`, and reading them
    and the flows (``WorkflowPolicy`` and its revisions)."""
    return {
        "http.GET": [*types, WFP, WFPR],
        "http.PUT": {t: flow_condition(transitions, policy, when) for t in types},
    }


def plain_put(types=(NOTE, PP)):
    return {"http.GET": list(types), "http.PUT": list(types)}


def kind_of(resource):
    type_iri = resource.resource_type.type_uri
    return next(k for k, (t, _, _) in TYPES.items() if t == type_iri)


def put(front_end, user, resource, **changes):
    client = Client()
    client.force_login(user)
    _, slug, _ = TYPES[kind_of(resource)]
    body = dict(Resource.objects.get(pk=resource.pk).content, **changes)
    return client.put(
        api_url(front_end, f"{slug}-detail", args=[resource.pk]),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH="*",
        HTTP_ACCEPT="application/json",
    )


def step_of(resource):
    return Resource.objects.get(pk=resource.pk).content["step"]


@pytest.fixture
def decisions():
    """The decisions ``scrud_post_save`` sends, in order."""
    sent = []

    def receive(sender, **kwargs):
        sent.append(kwargs.get("decision"))

    scrud_post_save.connect(receive, weak=False)
    yield sent
    scrud_post_save.disconnect(receive)


def flows_in(decision, context):
    """The flow transitions `decision` records in `context`; ``()`` without
    an entry there."""
    entry = decision.get(context)
    return () if entry is None else entry.flows


# The message of the 400 of a write that is no valid transition under the
# flows that let the writer act from the prior state (#73).
NO_VALID_TRANSITION = (
    "The write is no valid transition under the workflow flows that let the user "
    "act here."
)


def assert_invalid(response, *reasons):
    """`response` is the 400 of a write that is no valid transition under
    flows that let the writer act from the prior state (#73), whose
    `reasons` name those flows (none: the writer may not read them)."""
    body = response.json()
    assert body["type"] == WORKFLOW_ERROR, body
    assert body["message"] == NO_VALID_TRANSITION, body
    assert (body["policy"], body["prior_state"], body["proposed_state"]) == (
        None,
        None,
        None,
    ), body
    assert body.get("reasons", []) == list(reasons), body
    assert "unmet" not in body


def assert_put(front_end, user, resource, status, **changes):
    before = step_of(resource)
    response = put(front_end, user, resource, **changes)
    assert response.status_code == status, response.content
    if status == 200:
        assert step_of(resource) == changes["step"]
    else:
        assert step_of(resource) == before
    return response


@pytest.mark.django_db
def test_flow_grant_governs_two_types_two_contexts(front_end):
    a_flow()
    participant = user_with(
        (flow_grant(["submit"]), "acme"), (flow_grant(["submit"]), "beta")
    )
    for kind in TYPES:
        for context in ("acme", "beta"):
            resource = an_instance(front_end, kind, context)
            assert_put(front_end, participant, resource, 200, step="awaiting_approval")

    submit_less = user_with((flow_grant(["approve"]), "acme"))
    for kind in TYPES:
        resource = an_instance(front_end, kind, "acme")
        assert_put(front_end, submit_less, resource, 403, step="awaiting_approval")
        # The flow grants nothing in a context it is not granted in.
        resource = an_instance(front_end, kind, "beta")
        assert_put(front_end, participant, resource, 200, step="awaiting_approval")
        resource = an_instance(front_end, kind, "gamma")
        assert_put(front_end, participant, resource, 403, step="awaiting_approval")


@pytest.mark.django_db
def test_no_flow_grant_in_gamma(front_end, decisions):
    a_flow()
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "gamma"))
    resource = an_instance(front_end, "a", "gamma", step="approved")
    assert_put(front_end, user, resource, 200, step="filling")
    assert flows_in(decisions[-1], "gamma") == ()
    assert decisions[-1].contexts == ()
    assert_put(front_end, user, resource, 200, step="no state at all")
    assert flows_in(decisions[-1], "gamma") == ()


@pytest.mark.django_db
def test_plain_grant_bypasses_flow(front_end, decisions):
    a_flow()
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    resource = an_instance(front_end, "a", "acme")
    # Skipping a state, then leaving every state, then back.
    assert_put(front_end, user, resource, 200, step="approved")
    assert_put(front_end, user, resource, 200, step="no state at all")
    assert_put(front_end, user, resource, 200, step="filling")
    # Invalid under the flow: no flow transition is recorded.
    assert decisions[-1].get("acme") is None


@pytest.mark.django_db
def test_type_bound_policy_still_refuses_invalid(front_end):
    a_flow()
    # A's type-bound policy in acme has no submit; the flow does.
    a_type_bound_policy(NOTE, "acme", REVIEW | {"transitions": {}})
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    resource = an_instance(front_end, "a", "acme")
    response = assert_put(front_end, user, resource, 400, step="awaiting_approval")
    assert response.json()["type"] == WORKFLOW_ERROR
    # The flow alone allows nothing there either.
    flow_only = user_with((flow_grant(["submit"]), "acme"))
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, flow_only, resource, 400, step="awaiting_approval")
    # B has no type-bound policy: the flow decides it.
    resource = an_instance(front_end, "b", "acme")
    assert_put(front_end, flow_only, resource, 200, step="awaiting_approval")


@pytest.mark.django_db
def test_two_flows_or(front_end, decisions):
    review = a_flow()
    quick = a_flow(QUICK_URN, QUICK)
    # Each grant's when reads its own flow's states: review's "filling" is
    # quick's "open".
    user = user_with(
        (flow_grant(["submit"], when='"filling" in prior_states'), "acme"),
        (flow_grant(["close"], QUICK_URN, when='"open" in prior_states'), "acme"),
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, user, resource, 200, step="awaiting_approval")
    # Every flow under which the write is valid, by URN: quick's "park"
    # too, though not granted.
    assert [f.urn for f in flows_in(decisions[-1], "acme")] == [QUICK_URN, URN]

    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, user, resource, 200, step="approved")
    (flow,) = flows_in(decisions[-1], "acme")
    assert (flow.urn, flow.transition.transition) == (QUICK_URN, "close")

    # In no state of either flow, from a state where the writer may act
    # under each: the 400 (#73), naming no flow they may not read.
    resource = an_instance(front_end, "a", "acme")
    response = assert_put(front_end, user, resource, 400, step="no state at all")
    assert_invalid(response)
    assert review.pk != quick.pk

    # A when reading the other flow's states allows nothing.
    crossed = user_with(
        (flow_grant(["submit"], when='"open" in prior_states'), "acme"),
        (flow_grant(["close"], QUICK_URN, when='"filling" in prior_states'), "acme"),
    )
    for step in ("awaiting_approval", "approved"):
        resource = an_instance(front_end, "a", "acme")
        assert_put(front_end, crossed, resource, 403, step=step)

    # transition reads the flow's own transition.
    named = user_with(
        (flow_grant(["*"], QUICK_URN, when='transition == "close"'), "acme")
    )
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, named, resource, 403, step="awaiting_approval")
    assert_put(front_end, named, resource, 200, step="approved")


@pytest.mark.django_db
def test_star_transitions_with_policy(front_end):
    policy = a_flow(states=REVIEW_SUBMIT_ONLY)
    user = user_with((flow_grant(["*"]), "acme"))
    resource = an_instance(front_end, "a", "acme", step="awaiting_approval")
    # "approved" is no state of revision 1; "*" lets the writer act from
    # "awaiting_approval" (__SAME_STATE__): the 400 (#73).
    response = assert_put(front_end, user, resource, 400, step="approved")
    assert_invalid(response)

    client = admin()
    response = draft(client, front_end, policy, 2, **REVIEW)
    assert response.status_code == 201, response.content
    response = put_policy(client, front_end, policy, adopted=2)
    assert response.status_code == 200, response.content
    assert_put(front_end, user, resource, 200, step="approved")
    # __SAME_STATE__ and __INITIALIZE__-free edits too.
    assert_put(front_end, user, resource, 200, step="approved")

    # Without a policy, "*" is a transition's name, as before.
    a_type_bound_policy(
        NOTE,
        "delta",
        REVIEW
        | {
            "transitions": {
                "*": {"from": "filling", "to": "awaiting_approval"},
                "approve": {"from": "awaiting_approval", "to": "approved"},
            }
        },
    )
    star = user_with(
        (
            {
                "http.GET": [NOTE],
                "http.PUT": {
                    NOTE: {
                        "condition": {
                            "operator": "scrud_workflow",
                            "authorized_transitions": ["*"],
                        }
                    }
                },
            },
            "delta",
        )
    )
    resource = an_instance(front_end, "a", "delta")
    assert_put(front_end, star, resource, 200, step="awaiting_approval")
    assert_put(front_end, star, resource, 400, step="approved")


@pytest.mark.django_db
def test_unresolvable_policy_allows_nothing(front_end):
    a_flow()
    a_flow("urn:scrud:workflow:tests:unadopted", adopt=False)
    a_flow("urn:scrud:workflow:tests:profiles-only", domain=(PP,))
    type_bound = a_type_bound_policy(PP, "elsewhere")
    for reference in (
        "urn:scrud:workflow:tests:nope",
        "urn:scrud:workflow:tests:unadopted",
        "urn:scrud:workflow:tests:profiles-only",
        type_bound.urn,
        "/not/a/policy/",
        None,
        7,
    ):
        user = user_with((flow_grant(["*"], reference, types=(NOTE,)), "acme"))
        resource = an_instance(front_end, "a", "acme")
        assert_put(front_end, user, resource, 403, step="awaiting_approval")


@pytest.mark.django_db
def test_decision_records_flow_transitions(front_end, decisions):
    a_flow()
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, user, resource, 200, step="awaiting_approval")
    entry = decisions[-1].get("acme")
    assert entry.flows == (
        FlowTransition(
            urn=URN,
            revision=1,
            transition=TransitionData("awaiting_approval", "filling", "submit"),
            entered=frozenset({"awaiting_approval"}),
        ),
    )
    # A context only flows decide in has no type-bound decision.
    assert (entry.policy, entry.transition, entry.error) == (None, None, None)
    assert entry.flows_only
    assert pickle.loads(pickle.dumps(entry)) == entry
    assert decisions[-1].transitions == {}
    assert decisions[-1].transition_data is None

    # Invalid under the flow (the plain grant allows it): nothing recorded.
    assert_put(front_end, user, resource, 200, step="no state at all")
    assert decisions[-1].get("acme") is None

    # Beside a type-bound policy, its entry carries the flows.
    a_type_bound_policy(NOTE, "delta")
    in_delta = user_with((flow_grant(["submit"]), "delta"), (plain_put(), "delta"))
    resource = an_instance(front_end, "a", "delta")
    assert_put(front_end, in_delta, resource, 200, step="awaiting_approval")
    entry = decisions[-1].get("delta")
    assert entry.transition.transition == "submit"
    assert [(f.urn, f.transition.transition) for f in entry.flows] == [(URN, "submit")]

    # A superuser is outside every flow.
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, root, resource, 200, step="awaiting_approval")
    assert decisions[-1].get("acme") is None


def check_update(user, prior, proposed, narrow=()):
    """The core workflow check (both front ends' and own models') of
    `user`'s PUT of `proposed` over the stored `prior` of type A."""
    request = RequestFactory().put("/")
    request.user = user
    return workflow_check(
        request,
        type_iri=NOTE,
        write=Update(
            prior=prior, proposed=proposed, readable=lambda: True, stored_pk=None
        ),
        narrow=narrow,
    )


@pytest.mark.django_db
def test_flows_differ_per_context():
    """Review Focus 4: content in two contexts where the writer's roles name
    different flows is decided per context."""
    a_flow()
    a_flow(QUICK_URN, QUICK)
    prior = {"step": "filling", "rbac_context": ["acme", "beta"]}
    proposed = dict(prior, step="awaiting_approval")
    user = user_with(
        (flow_grant(["submit"]), "acme"), (flow_grant(["park"], QUICK_URN), "beta")
    )
    decision = check_update(user, prior, proposed)
    assert [(f.urn, f.transition.transition) for f in flows_in(decision, "acme")] == [
        (URN, "submit")
    ]
    assert [(f.urn, f.transition.transition) for f in flows_in(decision, "beta")] == [
        (QUICK_URN, "park")
    ]

    # Swapped: acme's flow allows, beta's (review's approve) does not.
    swapped = user_with(
        (flow_grant(["park"], QUICK_URN), "acme"),
        (flow_grant(["approve"]), "beta"),
        ({"http.GET": [WFP, WFPR]}, "flows"),
    )
    with pytest.raises(NoWorkflowPolicyDenied) as refused:
        check_update(swapped, prior, proposed)
    assert tried(URN, 1, "submit") in refused.value.reasons
    assert all(QUICK_URN not in reason for reason in refused.value.reasons)
    # A flow is the writer's only where a grant of theirs names it (acme,
    # where they hold none, is the object check's to refuse).
    beta_only = user_with((flow_grant(["submit"]), "beta"))
    decision = check_update(beta_only, prior, proposed)
    assert flows_in(decision, "acme") == ()
    assert [f.urn for f in flows_in(decision, "beta")] == [URN]


@pytest.mark.django_db
def test_flow_adopted_after_grant_written(front_end, decisions):
    """Review Focus 5: a grant naming a policy with nothing adopted allows
    nothing; once adopted, the next write uses the adopted revision, and
    once another is adopted, that one (no stale compiled policy)."""
    policy = a_flow(adopt=False)
    user = user_with((flow_grant(["submit"]), "acme"))
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, user, resource, 403, step="awaiting_approval")

    client = admin()
    response = put_policy(client, front_end, policy, adopted=1)
    assert response.status_code == 200, response.content
    assert_put(front_end, user, resource, 200, step="awaiting_approval")
    assert flows_in(decisions[-1], "acme")[0].revision == 1

    # Revision 2: submit goes straight to approved.
    response = draft(
        client,
        front_end,
        policy,
        2,
        initial_states={"filling": 'step == "filling"'},
        states={"approved": 'step == "approved"'},
        transitions={"submit": {"from": "filling", "to": "approved"}},
    )
    assert response.status_code == 201, response.content
    # The submitted note is in no state of revision 2 in "acme", where the
    # role names the flow: the adoption is refused (#70, spec §5) until it
    # is gone.
    response = put_policy(client, front_end, policy, adopted=2)
    assert response.status_code == 409, response.content
    assert [found["key"] for found in response.json()["stranded"]] == [str(resource.pk)]
    Resource.objects.get(pk=resource.pk).delete()
    response = put_policy(client, front_end, policy, adopted=2)
    assert response.status_code == 200, response.content
    resource = an_instance(front_end, "a", "acme")
    # "awaiting_approval" is no state of revision 2, and the writer may
    # submit from "filling": the 400 (#73).
    response = assert_put(front_end, user, resource, 400, step="awaiting_approval")
    assert_invalid(response)
    assert_put(front_end, user, resource, 200, step="approved")
    (flow,) = flows_in(decisions[-1], "acme")
    assert (flow.revision, flow.transition.proposed_state) == (2, "approved")


def tried(urn, revision, transition):
    return (
        f"The workflow {urn} (revision {revision}) saw the transition {transition!r}."
    )


def tried_invalid(urn, revision):
    return f"The workflow {urn} (revision {revision}) saw no valid transition."


@pytest.mark.django_db
def test_refusal_names_flows_tried(front_end):
    a_flow()
    a_flow(QUICK_URN, QUICK)
    reads_flows = ({"http.GET": [WFP, WFPR]}, "flows")
    user = user_with(
        (flow_grant(["approve"]), "acme"),
        (flow_grant(["close"], QUICK_URN), "acme"),
        reads_flows,
    )
    resource = an_instance(front_end, "a", "acme")
    response = assert_put(front_end, user, resource, 403, step="awaiting_approval")
    reasons = response.json()["reasons"]
    assert tried(URN, 1, "submit") in reasons
    assert tried(QUICK_URN, 1, "park") in reasons

    # In no state of either flow: the writer may close from "open" under
    # quick, so it is the 400 naming quick (#73) ...
    response = assert_put(front_end, user, resource, 400, step="no state at all")
    assert_invalid(response, tried_invalid(QUICK_URN, 1))
    # ... and the 403 naming both flows for one who may act from the prior
    # state under neither.
    neither = user_with(
        (flow_grant(["approve"]), "acme"),
        (flow_grant(["__INITIALIZE__"], QUICK_URN), "acme"),
        reads_flows,
    )
    response = assert_put(front_end, neither, resource, 403, step="no state at all")
    reasons = response.json()["reasons"]
    assert tried_invalid(URN, 1) in reasons
    assert tried_invalid(QUICK_URN, 1) in reasons

    # Under a type-bound policy too (its 400).
    a_type_bound_policy(NOTE, "delta")
    in_delta = user_with((flow_grant(["approve"]), "delta"), reads_flows)
    resource = an_instance(front_end, "a", "delta")
    response = assert_put(front_end, in_delta, resource, 400, step="awaiting_approval")
    assert tried(URN, 1, "submit") in response.json()["reasons"]

    # Hidden from a writer who may not read the policy, or its revision.
    for reads in ([], [WFP], [WFPR]):
        grants = [(flow_grant(["approve"]), "acme")]
        if reads:
            grants.append(({"http.GET": reads}, "flows"))
        hidden = user_with(*grants)
        resource = an_instance(front_end, "a", "acme")
        response = assert_put(
            front_end, hidden, resource, 403, step="awaiting_approval"
        )
        assert URN not in response.content.decode(), reads


@pytest.mark.django_db
def test_current_transition_stays_type_bound():
    """A permission class (a narrow check) reading ``current_transition()``
    sees ``None`` where only a flow applies: it stays type-bound."""
    a_flow()
    user = user_with((flow_grant(["submit"]), "acme"))
    seen = []

    def narrow(request, body, context):
        seen.append((context, authz.current_transition()))
        return True

    prior = {"step": "filling", "rbac_context": "acme"}
    decision = check_update(
        user, prior, dict(prior, step="awaiting_approval"), narrow=[narrow]
    )
    assert seen == [("acme", None)]
    assert [f.transition.transition for f in decision.get("acme").flows] == ["submit"]


SUBMIT = TransitionData("awaiting_approval", "filling", "submit")
A_FLOW = FlowTransition(URN, 1, SUBMIT, frozenset({"awaiting_approval"}))


def test_a_flows_only_decision_has_flows_and_nothing_else():
    entry = ContextDecision(
        context="acme",
        policy=None,
        transition=None,
        error=None,
        entering=False,
        flows=[A_FLOW],
    )
    assert entry.flows == (A_FLOW,)
    for wrong in (
        {"flows": ()},
        {"flows": (A_FLOW,), "transition": SUBMIT},
    ):
        with pytest.raises(ValueError):
            ContextDecision(
                **{
                    "context": "acme",
                    "policy": None,
                    "transition": None,
                    "error": None,
                    "entering": False,
                    **wrong,
                }
            )


def test_same_transitions_reads_the_type_bound_decisions_only():
    """A recompute of a save knows no writer, hence no flows: a checked
    decision's flows-only contexts are not compared."""

    def decision(*contexts):
        return WorkflowDecision(
            type_iri=NOTE,
            stored_pk=1,
            actor=None,
            checked=True,
            prior={},
            proposed={},
            contexts_after=("acme",),
            contexts=contexts,
        )

    flows_only = ContextDecision(
        context="acme",
        policy=None,
        transition=None,
        error=None,
        entering=False,
        flows=(A_FLOW,),
    )
    assert same_transitions(decision(flows_only), decision())
    assert same_transitions(decision(), decision(flows_only))


def leave_acme_for_beta(front_end, user, status):
    """`user`'s PUT approving a note awaiting approval in ``acme`` and moving
    it to ``beta``: the write leaves ``acme`` by review's ``approve``."""
    resource = an_instance(front_end, "a", "acme", step="awaiting_approval")
    response = put(front_end, user, resource, step="approved", rbac_context="beta")
    assert response.status_code == status, response.content
    stored = Resource.objects.get(pk=resource.pk).content
    if status == 200:
        assert (stored["step"], stored["rbac_context"]) == ("approved", "beta")
    else:
        assert (stored["step"], stored["rbac_context"]) == (
            "awaiting_approval",
            "acme",
        )
    return response


APPROVE_LEAVING = FlowTransition(
    urn=URN,
    revision=1,
    transition=TransitionData("approved", "awaiting_approval", "approve", leaving=True),
    entered=frozenset(),
)


@pytest.mark.django_db
def test_leaving_a_flows_only_context_is_governed_by_the_flow(front_end, decisions):
    """Final review Important 1 (Ruling F-a): a write leaving a context where
    only the writer's flows apply asks their grants there for the leaving
    transition, as a type-bound policy's would be."""
    a_flow()
    in_beta = (plain_put(), "beta")

    # A flow grant there not listing the leaving transition refuses it, and
    # nothing is decided, so no flow transition is recorded.
    submit_only = user_with((flow_grant(["submit"]), "acme"), in_beta)
    leave_acme_for_beta(front_end, submit_only, 403)
    assert [d for d in decisions if d.checked and d.type_iri == NOTE] == []

    # One listing it allows it, recorded as leaving acme.
    approver = user_with((flow_grant(["approve"]), "acme"), in_beta)
    leave_acme_for_beta(front_end, approver, 200)
    entry = decisions[-1].get("acme")
    assert (entry.policy, entry.leaving, entry.flows) == (
        None,
        True,
        (APPROVE_LEAVING,),
    )

    # A plain grant there allows it, whatever the flow grant lists.
    plain = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"), in_beta)
    leave_acme_for_beta(front_end, plain, 200)
    assert decisions[-1].get("acme").flows == (APPROVE_LEAVING,)

    # Without a PUT grant there (no flow there either), the object check
    # decides, as before (#4).
    reader_there = user_with(({"http.GET": [NOTE]}, "acme"), in_beta)
    leave_acme_for_beta(front_end, reader_there, 403)


def role_assignment_queries(queries):
    table = RoleAssignment._meta.db_table
    return [q["sql"] for q in queries if table in q["sql"]]


@pytest.mark.django_db
def test_write_without_flows_reads_no_grants_again(front_end):
    """Final review Important 2: a writer whose policy names no flow on the
    type (`flows.may_name_flows`, told from the merged policy the write's
    checks build anyway) is not read again for flows: a PUT under a
    type-bound ``scrud_workflow`` grant reads the role assignments as often
    as a GET of the same resource, once. (A plain grant still reads them
    again: merging may have dropped a flow beside it, follow-up
    ``flow-gathering-cost``.)"""
    a_type_bound_policy(NOTE, "delta")
    type_bound = {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": ["submit"],
        }
    }
    user = user_with(({"http.GET": [NOTE], "http.PUT": {NOTE: type_bound}}, "delta"))
    resource = an_instance(front_end, "a", "delta")
    client = Client()
    client.force_login(user)
    url = api_url(front_end, "workflow-notes-detail", args=[resource.pk])
    with CaptureQueriesContext(connection) as reading:
        response = client.get(url, HTTP_ACCEPT="application/json")
    assert response.status_code == 200, response.content
    with CaptureQueriesContext(connection) as writing:
        response = put(front_end, user, resource, step="awaiting_approval")
    assert response.status_code == 200, response.content
    read = role_assignment_queries(reading.captured_queries)
    written = role_assignment_queries(writing.captured_queries)
    assert len(read) == 1, read
    assert len(written) == len(read), written


@pytest.mark.django_db
def test_a_flow_without_urn_allows_nothing(front_end, decisions):
    """Final review Minor 2 (Ruling F-c): a domain policy stored past the
    API without a URN is no flow: a grant naming it by its route allows
    nothing, and records nothing."""
    unnamed = [
        a_flow(urn=None),
        a_flow(urn=None, states=QUICK),
    ]
    for policy in unnamed:
        assert Resource.objects.get(pk=policy.pk).urn is None
    references = [
        api_url(front_end, "workflow-policies-detail", args=[policy.pk])
        for policy in unnamed
    ]
    one = user_with((flow_grant(["*"], references[0]), "acme"))
    resource = an_instance(front_end, "a", "acme")
    assert_put(front_end, one, resource, 403, step="awaiting_approval")
    both = user_with(
        (flow_grant(["*"], references[0]), "acme"),
        (flow_grant(["*"], references[1]), "acme"),
        (plain_put(), "acme"),
    )
    assert_put(front_end, both, resource, 200, step="awaiting_approval")
    assert decisions[-1].get("acme") is None


@pytest.mark.django_db
def test_flow_grant_alone_beside_a_type_bound_policy(front_end, decisions):
    """Final review Minor 5: where a type-bound policy applies and the write
    is a valid transition under it, a flow grant alone allows the write
    when it lists the write's transition under the flow, and only then."""
    a_flow()
    a_type_bound_policy(NOTE, "delta")
    submitter = user_with((flow_grant(["submit"]), "delta"))
    resource = an_instance(front_end, "a", "delta")
    assert_put(front_end, submitter, resource, 200, step="awaiting_approval")
    entry = decisions[-1].get("delta")
    assert entry.transition.transition == "submit"
    assert [(f.urn, f.transition.transition) for f in entry.flows] == [(URN, "submit")]

    approver = user_with((flow_grant(["approve"]), "delta"))
    resource = an_instance(front_end, "a", "delta")
    response = assert_put(front_end, approver, resource, 400, step="awaiting_approval")
    assert response.json()["type"] == WORKFLOW_ERROR
