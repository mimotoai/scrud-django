"""A flow's transition requirements bind the writers its grants authorize
(#73, spec "How a write is decided", "Refusals"): a ``scrud_workflow``
grant naming a ``policy`` whose transition is authorized, but whose content
fails that transition's ``requires``, allows nothing, and when nothing else
allows the write it is refused with a 400 ``workflow-requirement-unmet``
naming the unmet requirements (one entry per flow), not the 403 of a writer
the flow does not authorize. may-act and my-work never evaluate them."""

import logging

import pytest
from django.test import Client
from django.utils.timezone import now

from scrud_django import families as public
from scrud_django.core import authz
from scrud_django.core.moves import Answer, Move, may_act_on
from scrud_django.models import Resource
from scrud_django.workflow import WorkflowPolicy

from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url
from .test_flow_moves import CHECKLIST, CHECKLIST_SLUG, CONTEXT, PREFIX, SCHEMA
from .test_flow_writes import (
    NOTE,
    PP,
    QUICK,
    QUICK_URN,
    REVIEW,
    URN,
    WFP,
    WFPR,
    a_flow,
    an_instance,
    assert_put,
    check_update,
    flow_grant,
    plain_put,
    put,
    step_of,
    tried,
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
    findings = authz.FlowFindings(content={})
    with authz.checking_flows({}), authz.finding_flows(findings):
        assert authz._flow_findings.get() is findings
        with authz.checking_flows({}):
            assert authz._flow_findings.get() is None
        assert authz._flow_findings.get() is findings
    assert authz._flow_findings.get() is None
