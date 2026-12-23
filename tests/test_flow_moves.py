"""The moves a user may make answer through their flows (#70, spec §4,
"``may_act``, ``may_act_on``, ``actionable``, my-work"): a flow move is
answered as the PUT making it is decided, the grants naming the flow
evaluated with its transition under that flow; each `Move` (and my-work
exit) names the flow it comes from by URN (``policy``), ``None`` for a
type-bound or settings-default move."""

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory
from django.utils.timezone import now

from scrud_django import families as public
from scrud_django.core.flows import may_name_flows, requester_flows
from scrud_django.core.moves import Answer, Move, Moves, actionable, may_act, may_act_on
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url
from .test_flow_writes import (
    NOTE,
    QUICK,
    QUICK_URN,
    REVIEW,
    TYPES,
    URN,
    a_flow,
    a_type_bound_policy,
    an_instance,
    assert_invalid,
    assert_put,
    flow_condition,
    flow_grant,
    plain_put,
)
from .test_my_work import iri_of

SUBMIT = ("submit", "filling", "awaiting_approval")

FAST_URN = "urn:scrud:workflow:tests:fast"
# A flow whose "submit" goes straight to "approved".
FAST = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"approved": 'step == "approved"'},
    "transitions": {"submit": {"from": "filling", "to": "approved"}},
}


def flow_move(name, from_state, to_state, answer, policy=URN):
    return Move(name, from_state, to_state, answer, policy)


def moves_of(user, resource) -> Moves:
    """`may_act_on`, and `may_act` of the same content, which agree."""
    stored = Resource.objects.get(pk=resource.pk)
    found = may_act_on(user, stored)
    assert (
        may_act(
            user,
            type_iri=stored.resource_type.type_uri,
            content=stored.content,
            pk=stored.pk,
        )
        == found
    )
    return found


def actionable_of(user, *resources):
    return [
        resource.pk
        for resource, _ in actionable(
            user, Resource.objects.filter(pk__in=[r.pk for r in resources])
        )
    ]


@pytest.mark.django_db
def test_flow_moves_agree_with_writes_two_types_two_contexts(front_end):
    """Task 5's ``test_flow_grant_governs_two_types_two_contexts``."""
    a_flow()
    participant = user_with(
        (flow_grant(["submit"]), "acme"), (flow_grant(["submit"]), "beta")
    )
    for kind in TYPES:
        for context in ("acme", "beta"):
            resource = an_instance(front_end, kind, context)
            moves = moves_of(participant, resource)
            assert moves.states == ("filling",)
            assert moves.exits == (flow_move(*SUBMIT, Answer.YES),)
            # An edit in place is __SAME_STATE__ under the flow, not granted.
            assert moves.in_place is Answer.NO
            assert actionable_of(participant, resource) == [resource.pk]
            assert_put(front_end, participant, resource, 200, step="awaiting_approval")
            resource = an_instance(front_end, kind, context)
            assert_put(front_end, participant, resource, 403, step="filling", x=1)

    submit_less = user_with((flow_grant(["approve"]), "acme"))
    for kind in TYPES:
        resource = an_instance(front_end, kind, "acme")
        moves = moves_of(submit_less, resource)
        assert moves.exits == (flow_move(*SUBMIT, Answer.NO),)
        assert actionable_of(submit_less, resource) == []
        assert_put(front_end, submit_less, resource, 403, step="awaiting_approval")
        # Awaiting approval, approve is theirs.
        waiting = an_instance(front_end, kind, "acme", step="awaiting_approval")
        assert moves_of(submit_less, waiting).exits == (
            flow_move("approve", "awaiting_approval", "approved", Answer.YES),
        )
        assert_put(front_end, submit_less, waiting, 200, step="approved")

        # No flow where no grant names one: nothing to move along.
        resource = an_instance(front_end, kind, "gamma")
        assert moves_of(participant, resource) == Moves((), (), None)
        assert actionable_of(participant, resource) == []
        assert_put(front_end, participant, resource, 403, step="awaiting_approval")


@pytest.mark.django_db
def test_flow_moves_agree_with_writes_no_flow_grant_in_gamma(front_end):
    """Task 5's ``test_no_flow_grant_in_gamma``: no flow, no policy, no
    moves, as before."""
    a_flow()
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "gamma"))
    resource = an_instance(front_end, "a", "gamma", step="approved")
    assert moves_of(user, resource) == Moves((), (), None)
    assert actionable_of(user, resource) == []
    assert_put(front_end, user, resource, 200, step="filling")


@pytest.mark.django_db
def test_flow_moves_agree_with_writes_plain_grant_bypasses_flow(front_end):
    """Task 5's ``test_plain_grant_bypasses_flow``."""
    a_flow()
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    resource = an_instance(front_end, "a", "acme")
    moves = moves_of(user, resource)
    assert moves.states == ("filling",)
    assert moves.exits == (flow_move(*SUBMIT, Answer.YES),)
    assert moves.in_place is Answer.YES
    assert actionable_of(user, resource) == [resource.pk]
    # The plain grant alone allows the flow's moves too.
    plain = user_with((plain_put(), "acme"), (flow_grant(["approve"]), "acme"))
    assert moves_of(plain, resource).exits == (flow_move(*SUBMIT, Answer.YES),)
    assert_put(front_end, plain, resource, 200, step="awaiting_approval")
    assert_put(front_end, user, resource, 200, step="no state at all")
    # In no state of the flow: no flow state, no move, any edit the plain
    # grant's.
    assert moves_of(user, resource) == Moves((), (), Answer.YES)


@pytest.mark.django_db
def test_flow_move_depends_on_a_when_reading_proposed(front_end):
    a_flow()
    user = user_with((flow_grant(["submit"], when="proposed.ok == true"), "acme"))
    resource = an_instance(front_end, "a", "acme")
    assert moves_of(user, resource).exits == (flow_move(*SUBMIT, Answer.DEPENDS),)
    assert actionable_of(user, resource) == [resource.pk]
    assert_put(front_end, user, resource, 403, step="awaiting_approval", ok=False)
    assert_put(front_end, user, resource, 200, step="awaiting_approval", ok=True)

    # A when reading the flow's own prior_states is decided.
    a_flow(QUICK_URN, QUICK)
    reads_states = user_with(
        (flow_grant(["submit"], when='"filling" in prior_states'), "acme"),
        (flow_grant(["park"], QUICK_URN, when='"filling" in prior_states'), "acme"),
    )
    resource = an_instance(front_end, "a", "acme")
    exits = moves_of(reads_states, resource).exits
    assert flow_move(*SUBMIT, Answer.YES) in exits
    # Quick's park may be review's submit too, as the body decides.
    assert flow_move("park", "open", "waiting", Answer.DEPENDS, QUICK_URN) in exits
    assert_put(front_end, reads_states, resource, 200, step="awaiting_approval")
    # Under quick, "filling" is "open": quick's grant alone allows nothing.
    quick_only = user_with(
        (flow_grant(["park"], QUICK_URN, when='"filling" in prior_states'), "acme")
    )
    resource = an_instance(front_end, "a", "acme")
    assert moves_of(quick_only, resource).exits == (
        flow_move("park", "open", "waiting", Answer.NO, QUICK_URN),
        flow_move("close", "open", "closed", Answer.NO, QUICK_URN),
    )
    assert_put(front_end, quick_only, resource, 403, step="awaiting_approval")


@pytest.mark.django_db
def test_flow_moves_under_a_type_bound_policy(front_end):
    """Task 5's ``test_type_bound_policy_still_refuses_invalid``: a flow
    move the type-bound policy refuses is no; one it allows the flow's grant
    may allow."""
    a_flow()
    a_type_bound_policy(NOTE, "acme", REVIEW | {"transitions": {}})
    user = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    resource = an_instance(front_end, "a", "acme")
    moves = moves_of(user, resource)
    assert moves.states == ("filling",)
    assert moves.exits == (flow_move(*SUBMIT, Answer.NO),)
    assert_put(front_end, user, resource, 400, step="awaiting_approval")
    # B has no type-bound policy: the flow decides it.
    flow_only = user_with((flow_grant(["submit"]), "acme"))
    resource = an_instance(front_end, "b", "acme")
    assert moves_of(flow_only, resource).exits == (flow_move(*SUBMIT, Answer.YES),)
    assert_put(front_end, flow_only, resource, 200, step="awaiting_approval")

    # A type-bound policy with submit: the flow's grant alone allows both
    # the type-bound move and the flow's.
    a_type_bound_policy(NOTE, "delta")
    in_delta = user_with((flow_grant(["submit"]), "delta"))
    resource = an_instance(front_end, "a", "delta")
    moves = moves_of(in_delta, resource)
    assert moves.exits == (
        Move(*SUBMIT, Answer.YES),
        flow_move(*SUBMIT, Answer.YES),
    )
    assert_put(front_end, in_delta, resource, 200, step="awaiting_approval")
    # A flow defining its states otherwise: the type-bound transition
    # depends on the body; quick's park is submit there.
    a_flow(QUICK_URN, QUICK)
    parks = user_with((flow_grant(["park"], QUICK_URN), "delta"))
    resource = an_instance(front_end, "a", "delta")
    moves = moves_of(parks, resource)
    assert moves.states == ("filling", "open")
    assert moves.exits == (
        Move(*SUBMIT, Answer.DEPENDS),
        flow_move("park", "open", "waiting", Answer.DEPENDS, QUICK_URN),
        flow_move("close", "open", "closed", Answer.NO, QUICK_URN),
    )
    assert_put(front_end, parks, resource, 200, step="awaiting_approval")


@pytest.mark.django_db
def test_two_flows_same_name_different_states(front_end):
    a_flow()
    a_flow(FAST_URN, FAST)
    user = user_with(
        (flow_grant(["submit"]), "acme"), (flow_grant(["submit"], FAST_URN), "acme")
    )
    resource = an_instance(front_end, "a", "acme")
    moves = moves_of(user, resource)
    assert moves.states == ("filling",)
    assert set(moves.exits) == {
        flow_move(*SUBMIT, Answer.YES),
        flow_move("submit", "filling", "approved", Answer.YES, FAST_URN),
    }
    assert len(moves.exits) == 2
    assert_put(front_end, user, resource, 200, step="approved")

    # Only fast's submit granted: review's submit may be fast's (the body
    # decides which state it is in under fast), so it depends.
    fast_only = user_with(
        (flow_grant(["submit"], FAST_URN), "acme"), (flow_grant(["approve"]), "acme")
    )
    resource = an_instance(front_end, "a", "acme")
    assert set(moves_of(fast_only, resource).exits) == {
        flow_move(*SUBMIT, Answer.DEPENDS),
        flow_move("submit", "filling", "approved", Answer.YES, FAST_URN),
    }
    # "awaiting_approval" is no state of fast, whose submit the writer may
    # make from "filling": the 400 (#73); review's submit is not theirs.
    response = assert_put(front_end, fast_only, resource, 400, step="awaiting_approval")
    assert_invalid(response)
    assert_put(front_end, fast_only, resource, 200, step="approved")


@pytest.mark.django_db
def test_superuser_has_no_flow_moves(front_end):
    a_flow()
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)
    resource = an_instance(front_end, "a", "acme")
    assert moves_of(root, resource) == Moves((), (), None)
    # Their grants alone (as my-work asks) do name the flow.
    root_with_grants = user_with((flow_grant(["submit"]), "acme"))
    root_with_grants.is_superuser = True
    root_with_grants.save()
    assert may_act_on(root_with_grants, resource) == Moves((), (), None)
    assert may_act_on(root_with_grants, resource, grants_only=True).exits == (
        flow_move(*SUBMIT, Answer.YES),
    )


@pytest.mark.django_db
def test_type_bound_moves_have_null_policy(front_end):
    a_type_bound_policy(NOTE, "acme")
    user = user_with((plain_put(), "acme"))
    resource = an_instance(front_end, "a", "acme")
    moves = moves_of(user, resource)
    assert moves == Moves(("filling",), (Move(*SUBMIT, Answer.YES),), Answer.YES)
    (move,) = moves.exits
    assert move.policy is None
    assert move == Move(*SUBMIT, Answer.YES, None)


# my-work over a family whose types a flow's domain covers by prefix.
PREFIX = "https://flow-moves.test/types/"
CHECKLIST = PREFIX + "Checklist"
CHECKLIST_SLUG = "flow-moves-checklists"
SCHEMA = {"type": "object"}
CONTEXT = {"@context": {"step": "https://flow-moves.test/terms/step"}}
ASSIGNEE_ACTS = "stored.assignee == requester.iri"


@pytest.fixture
def family(monkeypatch, front_end):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    return store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)


def my_work(user, front_end):
    client = Client()
    client.force_login(user)
    response = client.get(api_url(front_end, "my-work-detail", args=["mine"]))
    assert response.status_code == 200, response.content
    return response.json()


def assignee_grant():
    return {
        "http.GET": [CHECKLIST],
        "http.PUT": {
            CHECKLIST: {
                "condition": {
                    "operator": "scrud_workflow",
                    "policy": URN,
                    "authorized_transitions": ["submit"],
                    "when": ASSIGNEE_ACTS,
                }
            }
        },
    }


@pytest.mark.django_db
def test_my_work_lists_flow_instances(front_end, family):
    a_flow(domain=(PREFIX,))
    assignee = user_with((assignee_grant(), "acme"))
    other = user_with((assignee_grant(), "acme"))
    resource = Resource.objects.create(
        resource_type=family,
        content={
            "rbac_context": "acme",
            "step": "filling",
            "assignee": iri_of(assignee),
        },
        etag="e1",
        modified_at=now(),
    )
    href = "http://testserver" + api_url(
        front_end,
        "family-detail",
        kwargs={"type_slug": CHECKLIST_SLUG, "slug": resource.pk},
    )
    assert my_work(assignee, front_end) == {
        "items": [
            {
                "href": href,
                "type": CHECKLIST,
                "states": ["filling"],
                "exits": [
                    {
                        "name": "submit",
                        "to": "awaiting_approval",
                        "answer": "yes",
                        "policy": URN,
                    }
                ],
            }
        ],
        "complete": True,
    }
    assert my_work(other, front_end) == {"items": [], "complete": True}

    client = Client()
    client.force_login(assignee)
    body = dict(resource.content, step="awaiting_approval")
    response = client.put(
        href.removeprefix("http://testserver"),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH="*",
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_my_work_type_bound_exits_have_null_policy(front_end, family):
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {"resource_type": CHECKLIST, "rbac_context": "acme"} | REVIEW,
        "workflow-policies",
    )
    user = user_with(({"http.GET": [CHECKLIST], "http.PUT": [CHECKLIST]}, "acme"))
    Resource.objects.create(
        resource_type=family,
        content={"rbac_context": "acme", "step": "filling"},
        etag="e1",
        modified_at=now(),
    )
    (item,) = my_work(user, front_end)["items"]
    assert item["exits"] == [
        {"name": "submit", "to": "awaiting_approval", "answer": "yes", "policy": None}
    ]


@pytest.mark.django_db
def test_my_work_with_flows_reads_the_grants_once_each(front_end, family):
    """With a flow on the type, my work reads the requester's role
    assignments once more, for their flows, however many rows it reads."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    a_flow(domain=(PREFIX,))
    assignee = user_with((assignee_grant(), "acme"))
    for n in range(20):
        Resource.objects.create(
            resource_type=family,
            content={
                "rbac_context": "acme",
                "step": "filling",
                "assignee": iri_of(assignee),
            },
            etag=f"e{n}",
            modified_at=now(),
        )
    with CaptureQueriesContext(connection) as captured:
        answer = my_work(assignee, front_end)
    assert len(answer["items"]) == 20
    table = connection.ops.quote_name("scoped_rbac_roleassignment")
    reads = [q for q in captured.captured_queries if f"FROM {table}" in q["sql"]]
    assert len(reads) <= 3, [q["sql"] for q in reads]


def asking_for(user):
    request = RequestFactory().put("/")
    request.user = user
    return request


@pytest.mark.django_db
def test_may_name_flows_from_the_merged_policy():
    """`may_name_flows` is false only where `requester_flows` finds no
    flow, told from the merged policy: a grant naming a flow beside a plain
    one (merged into allow-all) still may."""
    a_flow()

    def both(user, context="acme"):
        request = asking_for(user)
        found = requester_flows(request, NOTE, [context], action="http.PUT")
        may = may_name_flows(request, NOTE, [context], action="http.PUT")
        return may, bool(found[context])

    plain = user_with((plain_put(), "acme"))
    assert both(plain) == (True, False)  # allow-all on the way: it may
    conditioned = user_with(
        (
            {
                "http.PUT": {
                    NOTE: {
                        "condition": {
                            "operator": "scrud_workflow",
                            "authorized_transitions": ["submit"],
                        }
                    }
                }
            },
            "acme",
        )
    )
    assert both(conditioned) == (False, False)
    named = user_with((flow_grant(["submit"]), "acme"))
    assert both(named) == (True, True)
    assert both(named, "beta") == (False, False)
    beside_plain = user_with((flow_grant(["submit"]), "acme"), (plain_put(), "acme"))
    assert both(beside_plain) == (True, True)
    everywhere = user_with((flow_grant(["submit"]), "*"))
    assert both(everywhere, "beta") == (True, True)
    any_type = user_with(({"http.PUT": {"*": flow_condition(["submit"])}}, "acme"))
    assert both(any_type) == (True, True)
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)
    assert both(root) == (True, False)
