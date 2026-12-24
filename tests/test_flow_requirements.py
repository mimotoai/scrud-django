"""A flow's transition requirements bind the writers its grants authorize
(#73, spec "How a write is decided", "Refusals"): a ``scrud_workflow``
grant naming a ``policy`` whose transition is authorized, but whose content
fails that transition's ``requires``, allows nothing, and when nothing else
allows the write it is refused with a 400 ``workflow-requirement-unmet``
naming the unmet requirements (one entry per flow), not the 403 of a writer
the flow does not authorize. may-act and my-work never evaluate them."""

import json
import logging

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory, override_settings
from django.utils.timezone import now
from scoped_rbac import access
from scoped_rbac.policy import Permission

from scrud_django import families as public
from scrud_django.core import authz
from scrud_django.core import workflow as core_workflow
from scrud_django.core.moves import Answer, Move, may_act_on
from scrud_django.core.workflow import NoWorkflowPolicyDenied
from scrud_django.exceptions import (
    HiddenWorkflowTransitionError,
    WorkflowRequirementUnmetError,
    WorkflowTransitionError,
)
from scrud_django.models import Resource
from scrud_django.workflow import TransitionData, WorkflowPolicy

from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url
from .test_flow_moves import CHECKLIST, CHECKLIST_SLUG, CONTEXT, PREFIX, SCHEMA
from .test_flow_writes import (
    NO_VALID_TRANSITION,
    NOTE,
    PP,
    QUICK,
    QUICK_URN,
    REVIEW,
    URN,
    WFP,
    WFPR,
    WORKFLOW_ERROR,
    a_flow,
    a_type_bound_policy,
    an_instance,
    assert_invalid,
    assert_put,
    check_update,
    decisions,  # noqa: F401 (a fixture)
    flow_condition,
    flow_grant,
    plain_put,
    put,
    step_of,
    tried,
    tried_invalid,
)

UNMET = "https://api.openteams.com/http-problem/workflow-requirement-unmet"

CHECKED = {
    "if": "checked == true",
    "message": "Check every item before submitting.",
    "name": "checked",
}
SIGNED = {"if": "signed == true", "message": "Sign before submitting."}
CHECKED_TO_APPROVE = {
    "if": "checked == true",
    "message": "Only a checked note can be approved.",
}


def _with_requires(states, **requires):
    """`states` with each transition named in `requires` carrying it."""
    transitions = dict(states["transitions"])
    for name, entries in requires.items():
        transitions[name] = dict(transitions[name], requires=entries)
    return dict(states, transitions=transitions)


# `REVIEW` whose submit requires a checked and signed note, and whose approve
# a checked one.
REVIEW_WITH_REQUIRES = _with_requires(
    REVIEW, submit=[CHECKED, SIGNED], approve=[CHECKED_TO_APPROVE]
)
# `QUICK` whose park requires a signed note.
QUICK_WITH_REQUIRES = _with_requires(
    QUICK, park=[{"if": "signed == true", "message": "Sign first."}]
)

# What the filler of a note may do: submit it, or edit it in place.
FILLER = ["submit", "__SAME_STATE__"]
# Reading the flows (stored in "flows"): the policies and their revisions.
READS_FLOWS = ({"http.GET": [WFP, WFPR]}, "flows")


def a_filler(*more):
    return user_with((flow_grant(FILLER), "acme"), READS_FLOWS, *more)


def submit_entry(*requirements):
    return {
        "policy": URN,
        "revision": 1,
        "transition": "submit",
        "requirements": list(requirements),
    }


CHECKED_DATA = {"name": "checked", "message": "Check every item before submitting."}
SIGNED_DATA = {"message": "Sign before submitting."}


def assert_unmet(response, unmet):
    body = response.json()
    assert body["type"] == UNMET, body
    assert body["title"] == "The move's requirements are not met"
    assert body["unmet"] == unmet
    assert body["detail"] == " ".join(
        requirement["message"]
        for entry in unmet
        for requirement in entry["requirements"]
    )


@pytest.mark.django_db
def test_unmet_requirement_is_400_with_messages(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    filler = a_filler()
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        filler,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    assert_unmet(response, [submit_entry(CHECKED_DATA)])
    assert step_of(resource) == "filling"

    # Both unmet: both named, in the order the flow lists them.
    response = assert_put(
        front_end,
        filler,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )
    assert_unmet(response, [submit_entry(CHECKED_DATA, SIGNED_DATA)])


@pytest.mark.django_db
def test_met_requirements_allow(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    filler = a_filler()
    resource = an_instance(front_end)
    assert_put(
        front_end,
        filler,
        resource,
        200,
        step="awaiting_approval",
        checked=True,
        signed=True,
    )
    assert step_of(resource) == "awaiting_approval"


@pytest.mark.django_db
def test_requirements_bind_named_transitions_only(front_end):
    """An edit in place (``__SAME_STATE__``) carries no requirements."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    filler = a_filler()
    resource = an_instance(front_end)
    assert_put(front_end, filler, resource, 200, step="filling", checked=False)


@pytest.mark.django_db
def test_missing_field_is_unmet_end_to_end(front_end, caplog):
    """Review Focus 1: a requirement reading a field the content lacks is
    unmet with its message, logged at WARNING naming the policy, its
    revision, the transition and the requirement; never a 500."""
    policy = a_flow(states=REVIEW_WITH_REQUIRES)
    filler = a_filler()
    resource = an_instance(front_end)
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        response = assert_put(
            front_end, filler, resource, 400, step="awaiting_approval", signed=True
        )
    assert "checked" not in Resource.objects.get(pk=resource.pk).content
    assert_unmet(response, [submit_entry(CHECKED_DATA)])
    records = [r for r in caplog.records if r.name == "scrud_django.workflow"]
    assert records
    for record in records:
        assert record.levelno == logging.WARNING
        message = record.getMessage()
        assert f"StoredPolicyReference(pk={policy.pk!r}, revision=1)" in message
        assert "'submit'" in message
        assert "'checked'" in message


@pytest.mark.django_db
def test_unauthorized_writer_still_gets_403(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    bystander = user_with((flow_grant(["approve"]), "acme"), READS_FLOWS)
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        bystander,
        resource,
        403,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    body = response.json()
    assert tried(URN, 1, "submit") in body["reasons"]
    assert "unmet" not in body
    assert body.get("type") != UNMET


@pytest.mark.django_db
def test_admin_star_is_bound(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    admin = user_with((flow_grant(["*"]), "acme"), READS_FLOWS)
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        admin,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    assert_unmet(response, [submit_entry(CHECKED_DATA)])
    assert_put(
        front_end,
        admin,
        resource,
        200,
        step="awaiting_approval",
        checked=True,
        signed=True,
    )
    # Approve's requirement binds too: the stored note is checked, the
    # proposed one is not.
    response = assert_put(
        front_end, admin, resource, 400, step="approved", checked=False
    )
    assert_unmet(
        response,
        [
            {
                "policy": URN,
                "revision": 1,
                "transition": "approve",
                "requirements": [{"message": "Only a checked note can be approved."}],
            }
        ],
    )


@pytest.mark.django_db
def test_plain_grant_is_not_bound(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with((plain_put(), "acme"))
    resource = an_instance(front_end)
    assert_put(
        front_end,
        writer,
        resource,
        200,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )


@pytest.mark.django_db
def test_any_grant_allowing_wins(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = a_filler((plain_put(), "acme"))
    resource = an_instance(front_end)
    assert_put(
        front_end,
        writer,
        resource,
        200,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )


@pytest.mark.django_db
def test_two_grants_one_flow_one_entry(front_end, monkeypatch):
    """Review Focus 5: two grants naming one flow (two conditions, as their
    ``when`` differs) are each evaluated, and ``unmet`` holds one entry."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        (flow_grant(["submit"], when="true"), "acme"),
        READS_FLOWS,
    )
    asked = []
    unmet_requirements = WorkflowPolicy.unmet_requirements

    def counting(self, transition, data):
        asked.append(transition)
        return unmet_requirements(self, transition, data)

    monkeypatch.setattr(WorkflowPolicy, "unmet_requirements", counting)
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    assert asked.count("submit") >= 2
    assert_unmet(response, [submit_entry(CHECKED_DATA)])


@pytest.mark.django_db
def test_two_flows_two_entries(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    a_flow(QUICK_URN, QUICK_WITH_REQUIRES)
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        (flow_grant(["park"], QUICK_URN), "acme"),
        READS_FLOWS,
    )
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )
    # Ordered by URN: "...:quick" before "...:review-and-approve".
    assert_unmet(
        response,
        [
            {
                "policy": QUICK_URN,
                "revision": 1,
                "transition": "park",
                "requirements": [{"message": "Sign first."}],
            },
            submit_entry(CHECKED_DATA, SIGNED_DATA),
        ],
    )

    # Met under one flow: that flow allows.
    assert_put(
        front_end,
        writer,
        resource,
        200,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )


@pytest.mark.django_db
def test_hidden_flow_entry(front_end):
    """Review Focus 4: a writer who may not read the flow's policy, or its
    revision, gets the messages and nothing naming the flow."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    for reads in ([], [WFP], [WFPR]):
        grants = [(flow_grant(FILLER), "acme")]
        if reads:
            grants.append(({"http.GET": reads}, "flows"))
        writer = user_with(*grants)
        resource = an_instance(front_end)
        response = assert_put(
            front_end,
            writer,
            resource,
            400,
            step="awaiting_approval",
            checked=False,
            signed=True,
        )
        assert_unmet(response, [{"requirements": [CHECKED_DATA]}])
        assert URN not in response.content.decode(), reads


@pytest.mark.django_db
def test_narrow_refusal_is_not_reported_as_unmet():
    """A grant that allows beside the flow grant (here on any type, evaluated
    after it) decides the policy's answer; when a type's own check (`narrow`)
    then refuses, the flow's unmet requirements are not why: the write is
    decided as before (the object and post-save checks decide)."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        ({"http.PUT": ["*"]}, "acme"),
        READS_FLOWS,
    )
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = {"step": "awaiting_approval", "rbac_context": "acme"}
    decision = check_update(writer, prior, proposed, narrow=[lambda *_: False])
    assert decision.checked


@pytest.fixture
def checklists(monkeypatch, front_end):
    """A family type the flows' domain covers by prefix, for my-work."""
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    return store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)


def my_work(user, front_end):
    client = Client()
    client.force_login(user)
    response = client.get(api_url(front_end, "my-work-detail", args=["mine"]))
    assert response.status_code == 200, response.content
    return response.json()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "states", [REVIEW, REVIEW_WITH_REQUIRES], ids=["plain", "requires"]
)
def test_may_act_ignores_requirements(front_end, checklists, states, caplog):
    """Review Focus 3: may-act and my-work have no proposed content, so they
    evaluate no requirement: a move that requires something answers exactly
    as one that does not (the stored note meets none of them)."""
    a_flow(states=states, domain=(NOTE, PP, PREFIX))
    filler = user_with(
        (flow_grant(FILLER, types=(NOTE, PP, CHECKLIST)), "acme"), READS_FLOWS
    )
    resource = an_instance(front_end)
    checklist = Resource.objects.create(
        resource_type=checklists,
        content={"rbac_context": "acme", "step": "filling"},
        etag="e1",
        modified_at=now(),
    )
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        moves = may_act_on(filler, Resource.objects.get(pk=resource.pk))
        work = my_work(filler, front_end)
    assert moves.states == ("filling",)
    assert moves.exits == (
        Move("submit", "filling", "awaiting_approval", Answer.YES, URN),
    )
    assert moves.in_place is Answer.YES
    href = "http://testserver" + api_url(
        front_end,
        "family-detail",
        kwargs={"type_slug": CHECKLIST_SLUG, "slug": checklist.pk},
    )
    assert work == {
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
    # No requirement was evaluated (one would be unmet, and logged).
    assert not [r for r in caplog.records if r.name == "scrud_django.workflow"]
    # The write itself does evaluate them.
    response = put(front_end, filler, resource, step="awaiting_approval")
    assert response.status_code == (400 if states is REVIEW_WITH_REQUIRES else 200)


def test_checking_flows_sets_no_findings():
    """Only the write check's own `finding_flows` block, inside its
    `checking_flows`, evaluates requirements: any other `checking_flows`
    block (may-act's), even one inside a write's check, has none."""
    findings = authz.FlowFindings(
        permission=Permission("http.PUT", NOTE), context="acme", content={}
    )
    with authz.checking_flows({}), authz.finding_flows(findings):
        assert authz._flow_findings.get() is findings
        with authz.checking_flows({}):
            assert authz._flow_findings.get() is None
        assert authz._flow_findings.get() is findings
    assert authz._flow_findings.get() is None


# No valid transition (#73, spec "Refusals"): content in no state of a flow
# a grant names, or a move that is no transition of it, is a 400
# workflow-transition-invalid for a writer who may act from the prior state
# under that flow (a grant naming it lists a candidate transition from the
# prior state, and its when holds for that candidate), else the 403.

# A flow over the same content with no "awaiting_approval" state: a submit
# under `REVIEW` is in no state of it.
OTHER_URN = "urn:scrud:workflow:tests:other"
OTHER = {
    "initial_states": {"open": 'step == "filling"'},
    "states": {"closed": 'step == "approved"'},
    "transitions": {"close": {"from": "open", "to": "closed"}},
}
NOBODY = 'requester.iri == "urn:scoped-rbac:user:0"'


@pytest.mark.django_db
def test_no_state_is_400_for_the_assignee(front_end):
    a_flow()
    filler = a_filler()
    resource = an_instance(front_end)
    response = assert_put(front_end, filler, resource, 400, step="nowhere")
    assert_invalid(response, tried_invalid(URN, 1))
    assert URN in response.json()["reasons"][0]
    assert "no valid transition" in response.json()["reasons"][0]


@pytest.mark.django_db
def test_no_transition_is_400_for_the_assignee(front_end):
    """A move that is no transition of the flow (filling -> approved skips
    a state) answers as content in no state does."""
    a_flow()
    filler = a_filler()
    resource = an_instance(front_end)
    response = assert_put(front_end, filler, resource, 400, step="approved")
    assert_invalid(response, tried_invalid(URN, 1))


@pytest.mark.django_db
def test_no_state_is_403_for_a_bystander(front_end):
    a_flow()
    bystander = user_with((flow_grant(["submit"], when=NOBODY), "acme"), READS_FLOWS)
    resource = an_instance(front_end)
    response = assert_put(front_end, bystander, resource, 403, step="nowhere")
    assert response.json().get("type") != WORKFLOW_ERROR
    # Nor may one whose grant lists no transition from the prior state.
    approver = user_with((flow_grant(["approve"]), "acme"), READS_FLOWS)
    assert_put(front_end, approver, resource, 403, step="nowhere")


def post_note(front_end, user, **content):
    client = Client()
    client.force_login(user)
    return client.post(
        api_url(front_end, "workflow-notes-list"),
        json.dumps({"rbac_context": "acme", **content}),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )


@pytest.mark.django_db
def test_create_in_no_initial_state_with_a_transition_branching_when(front_end):
    """Review Focus 2: the creator's ``when`` branches on the transition,
    and its other branch reads ``stored`` (null on a create): asked with the
    candidate ``__INITIALIZE__`` it holds, so content in no initial state is
    the 400 (asked with ``transition`` null it would err, and be the 403)."""
    a_flow()
    when = 'transition == "__INITIALIZE__" ? true : changed(stored, proposed, ["step"])'
    creator = user_with(
        (
            {
                "http.GET": [NOTE, WFP, WFPR],
                "http.POST": {NOTE: flow_condition(["__INITIALIZE__"], when=when)},
            },
            "acme",
        ),
        READS_FLOWS,
    )
    an_instance(front_end)  # the test types' routes
    before = Resource.objects.count()
    response = post_note(front_end, creator, step="nowhere")
    assert response.status_code == 400, response.content
    assert_invalid(response, tried_invalid(URN, 1))
    assert Resource.objects.count() == before
    response = post_note(front_end, creator, step="filling")
    assert response.status_code == 201, response.content


@pytest.mark.django_db
def test_erroring_when_candidate_does_not_count(front_end):
    """Review Focus 2: a ``when`` that errors for one candidate (``submit``)
    does not count it, and the next one (``__SAME_STATE__``) is still
    tried: no 500."""
    a_flow()
    writer = user_with(
        (
            flow_grant(
                ["submit", "__SAME_STATE__"],
                when='transition == "submit" ? stored.missing.field == 1 : true',
            ),
            "acme",
        ),
        READS_FLOWS,
    )
    resource = an_instance(front_end)
    response = assert_put(front_end, writer, resource, 400, step="nowhere")
    assert_invalid(response, tried_invalid(URN, 1))

    # Erring for every candidate it lists: the 403.
    erring = user_with(
        (flow_grant(["submit"], when="stored.missing.field == 1"), "acme"),
        READS_FLOWS,
    )
    assert_put(front_end, erring, resource, 403, step="nowhere")


def test_transitions_from():
    review = WorkflowPolicy(REVIEW)
    assert review.transitions_from("filling") == ("submit", "__SAME_STATE__")
    assert review.transitions_from("awaiting_approval") == (
        "approve",
        "__SAME_STATE__",
    )
    assert review.transitions_from("approved") == ("__SAME_STATE__",)
    assert review.transitions_from("nope") == ()
    restricted = WorkflowPolicy(dict(REVIEW, restrict_update=["filling"]))
    assert restricted.transitions_from("filling") == ("submit",)
    # An in-place transition is how a restrict_update state stays put.
    in_place = WorkflowPolicy(
        dict(
            REVIEW,
            restrict_update=["filling"],
            transitions=dict(
                REVIEW["transitions"], edit={"from": "filling", "to": "filling"}
            ),
        )
    )
    assert in_place.transitions_from("filling") == ("submit", "edit")
    # A transition leading from a state to itself is what staying there is:
    # no __SAME_STATE__ from it.
    looping = WorkflowPolicy(
        dict(
            REVIEW,
            transitions={
                "submit": {"from": "filling", "to": "awaiting_approval"},
                "rework": {
                    "from": ["awaiting_approval", "approved"],
                    "to": ["awaiting_approval", "approved"],
                },
            },
        )
    )
    assert looping.transitions_from("awaiting_approval") == ("rework",)


@pytest.mark.django_db
def test_unmet_beats_invalid(front_end):
    a_flow(states=REVIEW_WITH_REQUIRES)
    a_flow(OTHER_URN, OTHER)
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        (flow_grant(["close"], OTHER_URN), "acme"),
        READS_FLOWS,
    )
    resource = an_instance(front_end)
    # Unmet under REVIEW; in no state of OTHER, whose close the writer may
    # make from "open".
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    assert_unmet(response, [submit_entry(CHECKED_DATA)])
    # Met under REVIEW: allowed.
    assert_put(
        front_end,
        writer,
        resource,
        200,
        step="awaiting_approval",
        checked=True,
        signed=True,
    )


@pytest.mark.django_db
def test_invalid_beats_unauthorized(front_end):
    """Under one flow the writer may not act at all, under the other the
    write is in no state though they may act from the prior one: the 400,
    naming only the flows that let the writer act."""
    a_flow()
    a_flow(OTHER_URN, OTHER)
    writer = user_with(
        (flow_grant(["approve"]), "acme"),
        (flow_grant(["close"], OTHER_URN), "acme"),
        READS_FLOWS,
    )
    resource = an_instance(front_end)
    response = assert_put(front_end, writer, resource, 400, step="awaiting_approval")
    assert_invalid(response, tried_invalid(OTHER_URN, 1))


@pytest.mark.django_db
def test_narrow_refusal_is_not_reported_as_invalid():
    """As for unmet requirements: a grant beside the flow grant allows, a
    narrow check refuses: the flow's invalid finding is not why."""
    a_flow()
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        ({"http.PUT": ["*"]}, "acme"),
        READS_FLOWS,
    )
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = {"step": "nowhere", "rbac_context": "acme"}
    decision = check_update(writer, prior, proposed, narrow=[lambda *_: False])
    assert decision.checked


@pytest.mark.django_db
def test_nested_question_records_no_findings():
    """A question asked inside the write's check about another type (a
    narrow check asking ``allowed`` of it, here) on which the writer holds a
    grant naming the same flow records nothing for the write: not its unmet
    requirements, nor its finding that it may act from the prior state."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with(
        # On the note the flow lets the writer do nothing here; a plain
        # grant allows, so the narrow check is asked.
        (
            {
                "http.GET": [NOTE, WFP, WFPR],
                "http.PUT": {NOTE: flow_condition(FILLER, when=NOBODY)},
            },
            "acme",
        ),
        (plain_put((NOTE,)), "acme"),
        # On the profile the flow lets them submit, and edit in place.
        (flow_grant(FILLER, types=(PP,)), "acme"),
        READS_FLOWS,
    )
    seen = []

    def narrow(request, body, context):
        core_workflow.allowed(request, PP, context, None, body)
        findings = authz._flow_findings.get()
        seen.append((dict(findings.unmet), dict(findings.invalid)))
        return False

    prior = {"step": "filling", "rbac_context": "acme"}
    for step in ("awaiting_approval", "nowhere"):
        proposed = {"step": step, "rbac_context": "acme", "checked": False}
        check_update(writer, prior, proposed, narrow=[narrow])
    assert seen
    assert all(found == ({}, {}) for found in seen), seen


@pytest.mark.django_db
def test_findings_are_the_writes_question_alone():
    """`authz._flow_allows` records only for the question the findings were
    made for: the write's permission (action and type) in its context."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with(
        (flow_grant(FILLER), "acme"), (flow_grant(FILLER), "beta"), READS_FLOWS
    )
    request = RequestFactory().put("/")
    request.user = writer
    pk = Resource.objects.get(urn=URN).pk
    content = {"step": "awaiting_approval", "rbac_context": "acme"}

    def findings(priors=None):
        return authz.FlowFindings(
            permission=Permission("http.PUT", NOTE),
            context="acme",
            content=content,
            priors=priors or {},
        )

    for type_iri, context, recorded in (
        (NOTE, "acme", True),
        (PP, "acme", False),
        (NOTE, "beta", False),
    ):
        # The flow authorizes submit, whose requirements are unmet.
        unmet = findings()
        with authz.checking_flows({pk: "submit"}), authz.finding_flows(unmet):
            core_workflow.allowed(request, type_iri, context, None, content)
        assert bool(unmet.unmet) is recorded, (type_iri, context)
        # No valid transition, from "filling", where the writer may act.
        invalid = findings({pk: "filling"})
        with authz.checking_flows({pk: None}), authz.finding_flows(invalid):
            core_workflow.allowed(request, type_iri, context, None, content)
        assert bool(invalid.invalid) is recorded, (type_iri, context)


# The flow's transitions on the note, and reading the flows, but not the
# note itself.
NOT_READING_THE_NOTE = (
    {"http.GET": [WFP, WFPR], "http.PUT": {NOTE: flow_condition(FILLER)}},
    "acme",
)


@pytest.mark.django_db
def test_hidden_stored_resource_unmet_entry(front_end):
    """A writer who may read the flow but not the stored note gets the
    requirements and nothing naming the flow (#62's rule, for an update)."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with(NOT_READING_THE_NOTE, READS_FLOWS)
    resource = an_instance(front_end)
    response = assert_put(
        front_end, writer, resource, 400, step="awaiting_approval", signed=True
    )
    assert_unmet(response, [{"requirements": [CHECKED_DATA]}])
    assert URN not in response.content.decode()


@pytest.mark.django_db
def test_hidden_stored_resource_invalid(front_end):
    """Such a writer, whose write is in no state of the flow, gets the
    hidden workflow error: no policy, states or reasons."""
    a_flow()
    writer = user_with(NOT_READING_THE_NOTE, READS_FLOWS)
    resource = an_instance(front_end)
    response = assert_put(front_end, writer, resource, 400, step="nowhere")
    body = response.json()
    assert body["type"] == WORKFLOW_ERROR, body
    assert body["message"] == HiddenWorkflowTransitionError.MESSAGE, body
    assert (body["policy"], body["prior_state"], body["proposed_state"]) == (
        None,
        None,
        None,
    ), body
    assert "reasons" not in body
    assert URN not in response.content.decode()


# A type-bound policy's requirements (#73, spec "A context with a type-bound
# policy"): they bind every writer but a superuser, whichever grant
# authorized the transition; a flow grant's are reported beside them.

# What a writer reading the type-bound policies (stored in "acme") may do.
READS_TYPE_BOUND = ({"http.GET": [WFP]}, "acme")


def type_bound_entry(policy, *requirements):
    """The entry of the type-bound legacy `policy` (its stored resource, its
    URN the one minted when it was stored; ``None``: a settings default) on
    the note: no revision."""
    return {
        "policy": None if policy is None else policy.content["urn"],
        "revision": None,
        "transition": "submit",
        "requirements": list(requirements),
    }


@pytest.mark.django_db
def test_type_bound_requirements_bind_a_plain_grant(front_end):
    policy = a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    writer = user_with((plain_put(), "acme"), READS_TYPE_BOUND)
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    assert_unmet(response, [type_bound_entry(policy, CHECKED_DATA)])
    # Stored, it has a URN (minted, as none was given); legacy, no revision.
    assert response.json()["unmet"][0]["policy"].startswith("urn:scrud:workflow:")
    # Met: allowed.
    assert_put(
        front_end,
        writer,
        resource,
        200,
        step="awaiting_approval",
        checked=True,
        signed=True,
    )
    # An edit in place (``__SAME_STATE__``) carries no requirements.
    assert_put(front_end, writer, resource, 200, step="awaiting_approval")


@pytest.mark.django_db
def test_type_bound_entry_hidden_from_a_non_reader(front_end):
    """Review Focus 4: a writer who may not read the type-bound policy, or
    (an update) the stored note, gets the messages and nothing naming the
    policy, its revision or the transition."""
    a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    not_reading_the_note = ({"http.GET": [WFP], "http.PUT": [NOTE]}, "acme")
    for writer in (
        user_with((plain_put(), "acme")),
        user_with(not_reading_the_note),
    ):
        resource = an_instance(front_end)
        response = assert_put(
            front_end,
            writer,
            resource,
            400,
            step="awaiting_approval",
            checked=False,
            signed=False,
        )
        assert_unmet(response, [{"requirements": [CHECKED_DATA, SIGNED_DATA]}])


@pytest.mark.django_db
def test_type_bound_and_flow_requirements_both_apply(front_end):
    flow_signed = {"if": "signed == true", "message": "The flow wants a signature."}
    a_flow(states=_with_requires(REVIEW, submit=[flow_signed]))
    flow_entry = submit_entry({"message": "The flow wants a signature."})
    # In acme the type-bound policy has no requirements; in beta its submit
    # requires a checked note.
    a_type_bound_policy(NOTE, "acme")
    in_beta = a_type_bound_policy(
        NOTE, "beta", states=_with_requires(REVIEW, submit=[CHECKED])
    )
    writer = user_with(
        (flow_grant(FILLER), "acme"),
        (flow_grant(FILLER), "beta"),
        READS_FLOWS,
    )

    resource = an_instance(front_end)
    response = assert_put(
        front_end, writer, resource, 400, step="awaiting_approval", signed=False
    )
    assert_unmet(response, [flow_entry])
    assert_put(front_end, writer, resource, 200, step="awaiting_approval", signed=True)

    resource = an_instance(front_end, context="beta")
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )
    # The flow's entry first, then the type-bound policy's.
    assert_unmet(response, [flow_entry, type_bound_entry(in_beta, CHECKED_DATA)])
    # The flow's met, the type-bound policy's not: its entry alone.
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    assert_unmet(response, [type_bound_entry(in_beta, CHECKED_DATA)])
    assert_put(
        front_end,
        writer,
        resource,
        200,
        step="awaiting_approval",
        checked=True,
        signed=True,
    )


@pytest.mark.django_db
def test_settings_default_entry_names_no_policy(front_end):
    """A settings default has no URN and no revision: its entry names
    neither, and the transition."""
    defaults = {"DEFAULT_WORKFLOW_POLICIES": {NOTE: REVIEW_WITH_REQUIRES}}
    writer = user_with((plain_put(), "acme"))
    resource = an_instance(front_end)
    with override_settings(SCRUD_WORKFLOW=defaults):
        response = assert_put(
            front_end,
            writer,
            resource,
            400,
            step="awaiting_approval",
            checked=True,
            signed=False,
        )
    assert_unmet(response, [type_bound_entry(None, SIGNED_DATA)])


@pytest.mark.django_db
def test_type_bound_not_authorized_unchanged(front_end):
    """A writer the type-bound policy does not authorize, whose content
    fails its requirements, and with no flow's unmet: its 400 "isn't
    authorized", as before."""
    a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    approver = user_with((flow_grant(["approve"]), "acme"), READS_TYPE_BOUND)
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        approver,
        resource,
        400,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )
    body = response.json()
    assert body["type"] == WORKFLOW_ERROR, body
    assert body["message"] == (
        "The user isn't authorized to perform this state transition on this resource."
    ), body
    assert "unmet" not in body


@pytest.mark.django_db
def test_type_bound_no_state_unchanged(front_end):
    """Content in no state of the type-bound policy is its own 400, raised
    before anyone is authorized: for a plain writer, a flow's filler and a
    bystander alike, never the requirements' nor the flows' invalid one."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    policy = a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    for writer in (
        user_with((plain_put(), "acme"), READS_TYPE_BOUND),
        a_filler(READS_TYPE_BOUND),
        user_with((flow_grant(["approve"]), "acme"), READS_TYPE_BOUND),
    ):
        resource = an_instance(front_end)
        response = assert_put(
            front_end, writer, resource, 400, step="nowhere", checked=False
        )
        body = response.json()
        assert body["type"] == WORKFLOW_ERROR, body
        assert body["message"] != NO_VALID_TRANSITION, body
        assert "unmet" not in body
        # The type-bound policy's own error, naming it (the writer may read
        # it and the note): the content is in none of its states.
        assert body["message"] == "The request does not match a valid state", body
        assert body["policy"].endswith(f"/{policy.pk}/"), body
        assert (body["prior_state"], body["proposed_state"]) == (None, None), body
        assert "reasons" not in body


@pytest.mark.django_db
def test_superuser_skips_requirements(front_end, decisions):  # noqa: F811
    a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)
    resource = an_instance(front_end)
    assert_put(
        front_end,
        root,
        resource,
        200,
        step="awaiting_approval",
        checked=False,
        signed=False,
    )
    entry = decisions[-1].get("acme")
    assert entry.transition.transition == "submit"
    assert entry.overridden is None


@pytest.mark.django_db
def test_narrow_refusal_under_a_type_bound_policy():
    """A grant beside the flow grant allows, a narrow check refuses: the
    type-bound refusal, not the requirements' 400, though the flow's and
    the type-bound policy's requirements are unmet."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    policy = a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    writer = user_with(
        (flow_grant(["submit"]), "acme"),
        ({"http.PUT": ["*"]}, "acme"),
        READS_FLOWS,
    )
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = {"step": "awaiting_approval", "rbac_context": "acme"}
    with pytest.raises(WorkflowTransitionError) as refused:
        check_update(writer, prior, proposed, narrow=[lambda *_: False])
    assert not isinstance(refused.value, WorkflowRequirementUnmetError)
    assert "isn't authorized" in str(refused.value.detail)
    # Without the narrow check the plain grant allows, and the type-bound
    # policy's requirements refuse: its entry alone, the flow's unmet
    # requirements not reported (the plain grant is outside the flow).
    with pytest.raises(WorkflowRequirementUnmetError) as refused:
        check_update(writer, prior, proposed)
    assert [entry.data() for entry in refused.value.unmet] == [
        type_bound_entry(policy, CHECKED_DATA, SIGNED_DATA)
    ]


@pytest.mark.drf
@pytest.mark.django_db
def test_drf_validator_never_asks_a_superuser_requirements():
    """``WorkflowValidator.authorize`` (the DRF adapter's, kept for code
    calling it) asks a type-bound policy's requirements of anyone but a
    superuser, as the core's write check does (ruling R8)."""
    from types import SimpleNamespace

    from scrud_django.drf.validators import WorkflowValidator

    policy = WorkflowPolicy({"resource_type": NOTE} | REVIEW_WITH_REQUIRES)
    submit = TransitionData("awaiting_approval", "filling", "submit")
    proposed = {"step": "awaiting_approval", "rbac_context": "acme", "checked": False}

    def authorize(user):
        request = RequestFactory().put("/")
        request.user = user
        context = SimpleNamespace(
            context={"request": request}, resource_type=SimpleNamespace(type_uri=NOTE)
        )
        WorkflowValidator().authorize(policy, submit, "acme", context, proposed)

    with pytest.raises(WorkflowRequirementUnmetError):
        authorize(user_with((plain_put(), "acme")))
    root = User.objects.create(username="root", is_superuser=True, is_staff=True)
    authorize(root)


def refusing_narrow(asked):
    """A narrow check refusing, recording the transition it was asked
    (`authz.current_transition`) and the body it read."""

    def narrow(request, body, context):
        asked.append((authz.current_transition(), context, dict(body)))
        return False

    return narrow


@pytest.mark.django_db
def test_narrow_refusal_of_a_flow_writer_is_not_reported_as_unmet():
    """Only a flow grant, whose transition's requirements the content does
    not meet, and a narrow check that refuses: the writer is not authorized
    (authorization comes first), so they learn nothing of the flow's
    requirements; the write is decided as before (the workflow check leaves
    it to the object and post-save checks, where the narrow check refuses)."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with((flow_grant(["submit"]), "acme"), READS_FLOWS)
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = {"step": "awaiting_approval", "rbac_context": "acme"}
    asked = []
    decision = check_update(writer, prior, proposed, narrow=[refusing_narrow(asked)])
    assert decision.checked
    assert asked
    assert ("acme", proposed) in [(context, body) for _, context, body in asked]
    # Without the narrow check: the requirements' 400.
    with pytest.raises(WorkflowRequirementUnmetError):
        check_update(writer, prior, proposed)


@pytest.mark.django_db
def test_narrow_refusal_of_a_flow_writer_is_not_reported_as_invalid():
    """As for unmet requirements: only a flow grant letting the writer act
    from the prior state, content in no state of the flow, a narrow check
    that refuses: not the flows' invalid 400, the refusal as before."""
    a_flow()
    writer = user_with((flow_grant(["submit"]), "acme"), READS_FLOWS)
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = {"step": "nowhere", "rbac_context": "acme"}
    asked = []
    decision = check_update(writer, prior, proposed, narrow=[refusing_narrow(asked)])
    assert decision.checked
    assert asked
    assert ("acme", proposed) in [(context, body) for _, context, body in asked]
    # Without the narrow check: the flows' invalid 400.
    with pytest.raises(WorkflowTransitionError) as refused:
        check_update(writer, prior, proposed)
    assert str(refused.value.detail) == NO_VALID_TRANSITION


@pytest.mark.django_db
def test_narrow_refusal_of_a_flow_writer_under_a_type_bound_policy():
    """Only a flow grant, in a context a type-bound policy applies in, the
    flow's requirements unmet, a narrow check that refuses (asked with the
    type-bound transition): the type-bound "isn't authorized" 400, not the
    requirements'."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    a_type_bound_policy(NOTE, "acme")
    writer = user_with((flow_grant(["submit"]), "acme"), READS_FLOWS, READS_TYPE_BOUND)
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = {"step": "awaiting_approval", "rbac_context": "acme"}
    asked = []
    with pytest.raises(WorkflowTransitionError) as refused:
        check_update(writer, prior, proposed, narrow=[refusing_narrow(asked)])
    assert not isinstance(refused.value, WorkflowRequirementUnmetError)
    assert "isn't authorized" in str(refused.value.detail)
    assert ("submit", "acme", proposed) in asked
    # Without the narrow check: the flow's requirements' 400.
    with pytest.raises(WorkflowRequirementUnmetError):
        check_update(writer, prior, proposed)


@pytest.mark.django_db
def test_an_allowed_write_classifies_the_prior_no_more(monkeypatch):
    """The stored content's state under a flow, from which a writer may act
    (`authz.FlowFindings.prior_state`), is classified only to find why a
    write is refused: an allowed write classifies the prior under the flow
    no more often than finding its transition does
    (``decisions.context_transition``)."""
    from scrud_django.core.decisions import context_transition
    from scrud_django.core.flows import flow_for_reference

    a_flow(states=REVIEW_WITH_REQUIRES)
    filler = a_filler()
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = dict(prior, step="awaiting_approval", checked=True, signed=True)
    classified = []
    state = WorkflowPolicy.state

    def counting_state(self, data):
        if data == prior:
            classified.append(data)
        return state(self, data)

    monkeypatch.setattr(WorkflowPolicy, "state", counting_state)
    request = RequestFactory().put("/")
    request.user = filler
    flow = flow_for_reference(request, URN)
    context_transition(flow.policy, prior, proposed, entering=False)
    finding_the_transition = len(classified)
    assert finding_the_transition
    classified.clear()

    decision = check_update(filler, prior, proposed)
    assert decision.checked
    assert len(classified) == finding_the_transition
    # Refused as no valid transition, from the state it is in: classified
    # once more, to find the transitions the filler may make from it.
    nowhere = dict(prior, step="nowhere")
    classified.clear()
    with pytest.raises(WorkflowTransitionError):
        context_transition(flow.policy, prior, nowhere, entering=False)
    finding_no_transition = len(classified)
    classified.clear()
    with pytest.raises(WorkflowTransitionError) as refused:
        check_update(filler, prior, nowhere)
    assert str(refused.value.detail) == NO_VALID_TRANSITION
    assert len(classified) == finding_no_transition + 1


@pytest.mark.django_db
def test_revisioned_type_bound_entry_names_its_revision(front_end):
    """A revisioned type-bound policy's entry names its adopted revision's
    number (here 2, its revision 1 having no requirements)."""
    from scrud_django.registration import (
        ResourceRegistration,
        workflow_policy_resource_type,
    )
    from scrud_django.workflow import WORKFLOW_POLICY_REVISION_SLUG

    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {
            "resource_type": NOTE,
            "rbac_context": "acme",
            "name": "Typed review",
            "last_revision": 2,
            "adopted": 2,
        },
        "workflow-policies",
    )
    for number, states in enumerate((REVIEW, REVIEW_WITH_REQUIRES), start=1):
        ResourceRegistration.register(
            {"policy": str(policy.pk), "rbac_context": "acme", "revision": number}
            | states,
            WORKFLOW_POLICY_REVISION_SLUG,
        )
    writer = user_with((plain_put(), "acme"), ({"http.GET": [WFP, WFPR]}, "acme"))
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        writer,
        resource,
        400,
        step="awaiting_approval",
        checked=True,
        signed=False,
    )
    stored = Resource.objects.get(pk=policy.pk)
    assert_unmet(
        response,
        [
            {
                "policy": stored.content["urn"],
                "revision": 2,
                "transition": "submit",
                "requirements": [SIGNED_DATA],
            }
        ],
    )


# A type outside the flow's domain, on which a writer may hold a plain
# ``scrud_workflow`` grant (no ``policy``).
OTHER_TYPE = "urn:scrud:test:flow-requirements:other-type"


@pytest.mark.django_db
def test_narrow_asking_another_types_workflow_grant_is_asked_at_transition_level():
    """Ruling R11: in a flows-only context, a narrow check asking about
    another type's ``scrud_workflow`` grant is asked as it was before #73,
    at transition level (no transition there: that grant allows nothing),
    when the flow's requirements are unmet, not as the write's request
    check asks it (where every ``scrud_workflow`` grant allows). The writer
    it refuses then gets the 403 whether the requirements are met or not,
    never the requirements' 400."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    other_type_grant = {
        "http.PUT": {
            OTHER_TYPE: {
                "condition": {
                    "operator": "scrud_workflow",
                    "authorized_transitions": ["submit"],
                }
            }
        }
    }
    writer = user_with(
        (flow_grant(["submit"]), "acme"), (other_type_grant, "acme"), READS_FLOWS
    )
    asked = []

    def narrow(request, body, context):
        answer = access.policy_for(request).should_allow(
            Permission("http.PUT", OTHER_TYPE), context, resource=dict(body)
        )
        asked.append((authz.current_transition(), answer))
        return answer

    prior = {"step": "filling", "rbac_context": "acme"}
    submitted = {"step": "awaiting_approval", "rbac_context": "acme"}
    for proposed in (dict(submitted, checked=True, signed=True), submitted):
        asked.clear()
        with pytest.raises(NoWorkflowPolicyDenied):
            check_update(writer, prior, proposed, narrow=[narrow])
        # Asked at transition level (refusing), and as the request check
        # asks it (allowing), for the 403.
        assert (None, False) in asked, proposed


@pytest.mark.django_db
def test_leaving_a_context_with_unmet_requirements(front_end):
    """A write leaving a flows-only context is the flow's transition there
    (#70), and binds its requirements as any other: the approver's move out
    of ``acme`` by ``approve`` is the 400 naming approve's unmet
    requirement, the note left where it was; met, it moves."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    approver = user_with(
        (flow_grant(["approve"]), "acme"), (plain_put(), "beta"), READS_FLOWS
    )
    resource = an_instance(front_end, "a", "acme", step="awaiting_approval")
    response = put(
        front_end,
        approver,
        resource,
        step="approved",
        rbac_context="beta",
        checked=False,
    )
    assert response.status_code == 400, response.content
    assert_unmet(
        response,
        [
            {
                "policy": URN,
                "revision": 1,
                "transition": "approve",
                "requirements": [{"message": "Only a checked note can be approved."}],
            }
        ],
    )
    stored = Resource.objects.get(pk=resource.pk).content
    assert (stored["step"], stored["rbac_context"]) == ("awaiting_approval", "acme")

    response = put(
        front_end,
        approver,
        resource,
        step="approved",
        rbac_context="beta",
        checked=True,
    )
    assert response.status_code == 200, response.content
    stored = Resource.objects.get(pk=resource.pk).content
    assert (stored["step"], stored["rbac_context"]) == ("approved", "beta")


# A ``when`` that never holds.
NEVER = "false"


@pytest.mark.django_db
def test_a_refusing_when_is_the_403_not_the_requirements(front_end):
    """Authorization comes first (spec "How a write is decided", step 3
    before 4): a grant listing the write's transition whose ``when`` does
    not hold authorizes nothing, so the writer learns nothing of the
    transition's requirements, which the content fails: the 403, with no
    ``unmet`` and no requirement message anywhere in the body."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with(
        (flow_grant(["submit", "__SAME_STATE__"], when=NEVER), "acme"), READS_FLOWS
    )
    resource = an_instance(front_end)
    response = assert_put(
        front_end,
        writer,
        resource,
        403,
        step="awaiting_approval",
        checked=False,
        signed=True,
    )
    body = response.json()
    assert "unmet" not in body, body
    assert body.get("type") != UNMET, body
    text = response.content.decode()
    for message in (CHECKED["message"], SIGNED["message"]):
        assert message not in text, text


@pytest.mark.django_db
def test_a_refusing_when_records_no_unmet_requirements():
    """In the core, with no narrow check to ask the grants again (DRF's
    ``IsAuthorized`` would refuse on its own, masking the order): the
    operator asks a flow grant's ``when`` before its transition's
    requirements, so a ``when`` that does not hold records no finding, and
    the refusal is the 403 (`NoWorkflowPolicyDenied`), not the 400."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with((flow_grant(["submit"], when=NEVER), "acme"), READS_FLOWS)
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = dict(prior, step="awaiting_approval", checked=False, signed=True)
    with pytest.raises(NoWorkflowPolicyDenied):
        check_update(writer, prior, proposed)

    # The operator itself: the requirements are never asked.
    request = RequestFactory().put("/")
    request.user = writer
    pk = Resource.objects.get(urn=URN).pk
    findings = authz.FlowFindings(
        permission=Permission("http.PUT", NOTE), context="acme", content=proposed
    )
    with authz.checking_flows({pk: "submit"}), authz.finding_flows(findings):
        assert not core_workflow.allowed(request, NOTE, "acme", None, proposed)
    assert findings.unmet == {}


# `REVIEW` with a "flagged" state its "awaiting_approval" overlaps: a
# flagged note awaiting approval is in both.
AMBIGUOUS = dict(
    REVIEW,
    states=dict(REVIEW["states"], flagged="flag == true"),
    transitions=dict(REVIEW["transitions"], flag={"from": "filling", "to": "flagged"}),
)
AMBIGUOUS_REQUEST = (
    "the content meets the conditions of more than one of its states "
    "('awaiting_approval', 'flagged')."
)


@pytest.mark.django_db
def test_proposed_content_in_several_states_is_named(front_end):
    """Content in several states of a flow is no valid transition under it,
    and the 400 of a writer who may act from the prior state says why:
    its reason names the states the content is in, for a writer who may
    read the flow; one who may not learns nothing of it."""
    a_flow(states=AMBIGUOUS)
    filler = a_filler()
    resource = an_instance(front_end)
    response = assert_put(
        front_end, filler, resource, 400, step="awaiting_approval", flag=True
    )
    assert_invalid(
        response,
        f"The workflow {URN} (revision 1) saw no valid transition: "
        + AMBIGUOUS_REQUEST,
    )

    not_reading_the_flow = user_with((flow_grant(FILLER), "acme"))
    response = assert_put(
        front_end,
        not_reading_the_flow,
        resource,
        400,
        step="awaiting_approval",
        flag=True,
    )
    assert_invalid(response)
    assert "flagged" not in response.content.decode()


@pytest.mark.django_db
def test_stored_content_in_several_states_is_logged(front_end, caplog):
    """Stored content in several states of a flow has no state to act from:
    the write is refused (the 403), and the refusal is logged at WARNING
    naming the flow, its revision and the stored resource."""
    a_flow(states=AMBIGUOUS)
    admin = user_with((flow_grant(["*"]), "acme"), READS_FLOWS)
    resource = an_instance(front_end, step="awaiting_approval")
    resource.content = dict(resource.content, flag=True)
    resource.save()
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        response = assert_put(
            front_end, admin, resource, 403, step="approved", flag=False
        )
    assert "unmet" not in response.json()
    records = [
        r
        for r in caplog.records
        if r.name == "scrud_django.workflow" and r.levelno == logging.WARNING
    ]
    assert records, caplog.records
    message = records[0].getMessage()
    assert URN in message, message
    assert "revision 1" in message, message
    assert f"resource {resource.pk}" in message, message
    assert "'awaiting_approval', 'flagged'" in message, message


@pytest.mark.django_db
def test_hidden_entries_hold_no_identity():
    """A hidden entry, of a flow or of a type-bound policy the writer may
    not read, holds no policy, revision or transition at all, not merely
    leaves them out of its body."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    writer = user_with((flow_grant(FILLER), "acme"))
    prior = {"step": "filling", "rbac_context": "acme"}
    proposed = dict(prior, step="awaiting_approval", checked=False, signed=True)
    with pytest.raises(WorkflowRequirementUnmetError) as refused:
        check_update(writer, prior, proposed)
    [entry] = refused.value.unmet
    assert (entry.visible, entry.policy, entry.revision, entry.transition) == (
        False,
        None,
        None,
        None,
    )

    a_type_bound_policy(NOTE, "beta", states=REVIEW_WITH_REQUIRES)
    plain = user_with((plain_put(), "beta"))
    beta_prior = dict(prior, rbac_context="beta")
    with pytest.raises(WorkflowRequirementUnmetError) as refused:
        check_update(plain, beta_prior, dict(proposed, rbac_context="beta"))
    [entry] = refused.value.unmet
    assert (entry.visible, entry.policy, entry.revision, entry.transition) == (
        False,
        None,
        None,
        None,
    )


@pytest.mark.drf
@pytest.mark.django_db
def test_drf_validator_authorize_hides_from_a_non_reader_of_the_stored_row():
    """``WorkflowValidator.authorize`` given the stored `instance` hides its
    type-bound entry from a writer who may not read that row (#62's rule,
    as `errors_hidden_unless_readable` reads it), and shows it to one who
    may; without an instance it decides as for a create."""
    from types import SimpleNamespace

    from scrud_django.drf.validators import WorkflowValidator

    stored = a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)
    policy = WorkflowPolicy(stored.content, resource=stored)
    submit = TransitionData("awaiting_approval", "filling", "submit")
    instance = an_instance("drf")
    proposed = dict(instance.content, step="awaiting_approval", checked=True)

    def unmet(user, **kwargs):
        request = RequestFactory().put("/")
        request.user = user
        context = SimpleNamespace(
            context={"request": request}, resource_type=SimpleNamespace(type_uri=NOTE)
        )
        with pytest.raises(WorkflowRequirementUnmetError) as refused:
            WorkflowValidator().authorize(
                policy, submit, "acme", context, proposed, **kwargs
            )
        [entry] = refused.value.unmet
        return entry.data()

    writes_only = user_with(({"http.GET": [WFP], "http.PUT": [NOTE]}, "acme"))
    reader = user_with((plain_put(), "acme"), READS_TYPE_BOUND)
    shown = type_bound_entry(stored, SIGNED_DATA)
    assert unmet(writes_only, instance=instance) == {"requirements": [SIGNED_DATA]}
    assert unmet(reader, instance=instance) == shown
    assert unmet(writes_only) == shown


# `REVIEW` whose "filling" may not be edited in place, with a "rework" from
# "filling" or "approved" back to "filling": from "filling" it leads back to
# "filling", which is no in-place transition, so it is no move from there.
RESTRICTED_REWORK = dict(
    REVIEW,
    restrict_update=["filling"],
    transitions=dict(
        REVIEW["transitions"],
        rework={"from": ["filling", "approved"], "to": ["filling"]},
    ),
)


def test_transitions_from_a_restricted_state():
    """From a ``restrict_update`` state, a transition leading back to it is
    a move only when it is the state's in-place transition (as
    `determine_transition` decides); one leading elsewhere too is a move
    there."""
    restricted = WorkflowPolicy(RESTRICTED_REWORK)
    assert restricted.transitions_from("filling") == ("submit",)
    assert restricted.transitions_from("approved") == ("rework", "__SAME_STATE__")
    elsewhere_too = WorkflowPolicy(
        dict(
            RESTRICTED_REWORK,
            transitions=dict(
                REVIEW["transitions"],
                rework={"from": ["filling", "approved"], "to": ["filling", "approved"]},
            ),
        )
    )
    assert elsewhere_too.transitions_from("filling") == ("submit", "rework")


@pytest.mark.django_db
def test_a_grant_of_no_move_from_a_restricted_state_is_the_403(front_end):
    """A writer whose grant lists only such a transition may make no move
    from the restricted state: content in no state is the 403, not the
    invalid 400."""
    a_flow(states=RESTRICTED_REWORK)
    reworker = user_with((flow_grant(["rework"]), "acme"), READS_FLOWS)
    resource = an_instance(front_end)
    response = assert_put(front_end, reworker, resource, 403, step="nowhere")
    assert response.json().get("type") != WORKFLOW_ERROR


@pytest.mark.django_db
def test_a_type_bound_context_is_decided_before_a_flows_only_one(front_end):
    """A move out of a flows-only context (``acme``, the flow's submit
    unmet) into one a type-bound policy applies in (``beta``), where the
    writer may not make the move: the type-bound context is decided first,
    so the refusal is its 400 "isn't authorized", not the requirements'."""
    a_flow(states=REVIEW_WITH_REQUIRES)
    # In beta, a type-bound policy's transitions, but not a create's.
    approve_only = {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": ["approve"],
        }
    }
    writer = a_filler(
        ({"http.GET": [NOTE, WFP], "http.PUT": {NOTE: approve_only}}, "beta")
    )

    def move(resource):
        return put(
            front_end,
            writer,
            resource,
            step="awaiting_approval",
            rbac_context="beta",
            checked=False,
            signed=True,
        )

    # Without a type-bound policy in beta: the flow's unmet requirement.
    resource = an_instance(front_end)
    response = move(resource)
    assert response.status_code == 400, response.content
    assert_unmet(response, [submit_entry(CHECKED_DATA)])

    # In beta, a type-bound policy whose initial state the content is in.
    a_type_bound_policy(
        NOTE,
        "beta",
        states={
            "initial_states": {"open": 'step == "awaiting_approval"'},
            "states": {},
            "transitions": {},
        },
    )
    response = move(resource)
    assert response.status_code == 400, response.content
    body = response.json()
    assert body["type"] == WORKFLOW_ERROR, body
    assert body["message"] == (
        "The user isn't authorized to perform this state transition on this resource."
    ), body
    assert "unmet" not in body
    stored = Resource.objects.get(pk=resource.pk).content
    assert (stored["step"], stored["rbac_context"]) == ("filling", "acme")
