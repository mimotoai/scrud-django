"""Adopting a revision of a ``WorkflowPolicy`` (#62, spec
``2026-12-11-workflow-policy-revisions-design`` §4): the one policy lookup,
``workflow_policies_for``, answers a revisioned policy by its adopted
revision (nothing adopted: the settings default), so the write check,
``may_act``, ``actionable`` and my work all follow it; its errors name the
revision, and show its states only to a writer who may read both the policy
and the revision.

Each test runs on both front ends: a code family (`PREFIX`) whose type
`CHECKLIST` is stored with its definition, governed in "org" by a
revisioned policy whose revisions an administrator drafts and adopts
through the API."""

import json
from uuid import uuid4

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import Client, override_settings
from django.utils.http import quote_etag
from django.utils.timezone import now

from scrud_django import families as public
from scrud_django.core.moves import Answer, actionable, may_act_on
from scrud_django.core.signals import scrud_post_save
from scrud_django.exceptions import HiddenWorkflowTransitionError
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
    workflow_policy_revision_resource_type,
)
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_URI,
    workflow_policies_for,
    workflow_policy_for,
)

from .factories import UserFactory
from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url

PREFIX = "https://policy-adoption.test/types/"
CHECKLIST = PREFIX + "Checklist"
CHECKLIST_SLUG = "policy-adoption-checklists"
SCHEMA = {"type": "object"}
CONTEXT = {"@context": {"state": "https://policy-adoption.test/terms/state"}}
TRANSITION_INVALID = "http://api.openteams.com/http-problem/workflow-transition-invalid"

# Revision 1: ``draft --submit--> review``, and back by ``withdraw``.
REVISION_1 = {
    "initial_states": {"draft": 'state == "draft"'},
    "states": {"review": 'state == "review"'},
    "transitions": {
        "submit": {"from": "draft", "to": "review"},
        "withdraw": {"from": "review", "to": "draft"},
    },
}
# Revision 2: ``submit`` renamed ``send``; ``withdraw`` removed.
REVISION_2 = {
    "initial_states": {"draft": 'state == "draft"'},
    "states": {"review": 'state == "review"'},
    "transitions": {"send": {"from": "draft", "to": "review"}},
}


@pytest.fixture(autouse=True)
def families(monkeypatch, front_end):
    """The code family `PREFIX`, forgotten after the test; the URLconf of
    `front_end` serving it."""
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    return front_end


def admin():
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    return client


def logged_in(user):
    client = Client()
    client.force_login(user)
    return client


def revisioned_flow(front_end, *revisions):
    """`CHECKLIST` stored under its family, a revisioned policy for it in
    "org" adopting nothing, and each of `revisions` (state fields) drafted
    for it through the API, numbered from 1. Returns the policy."""
    row = store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {"resource_type": CHECKLIST, "rbac_context": "org", "name": "flow"},
        "workflow-policies",
    )
    client = admin()
    for number, fields in enumerate(revisions, start=1):
        response = client.post(
            api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
            json.dumps(
                {
                    "policy": str(policy.pk),
                    "rbac_context": "org",
                    "revision": number,
                    **fields,
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 201, response.content
    return row, policy


def policy_url(front_end, policy):
    return api_url(front_end, "workflow-policies-detail", args=[policy.pk])


def adopt(front_end, policy, number):
    """An administrator's PUT of `policy` adopting revision `number`."""
    stored = Resource.objects.get(pk=policy.pk)
    response = admin().put(
        policy_url(front_end, policy),
        json.dumps(dict(stored.content, adopted=number)),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )
    assert response.status_code == 200, response.content


def store(row, state="draft"):
    """A `CHECKLIST` in "org", in `state`."""
    return Resource.objects.create(
        resource_type=row,
        content={"rbac_context": "org", "state": state},
        etag=uuid4().hex,
        modified_at=now(),
    )


def granted(*transitions, read=()):
    """A user who may, in "org", GET `CHECKLIST` and PUT it making
    `transitions` (``scrud_workflow``), and GET each type of `read`."""
    return user_with(
        (
            {
                "http.GET": [CHECKLIST, *read],
                "http.PUT": {
                    CHECKLIST: {
                        "condition": {
                            "operator": "scrud_workflow",
                            "authorized_transitions": list(transitions),
                        }
                    }
                },
            },
            "org",
        )
    )


def item_url(front_end, resource):
    return api_url(
        front_end,
        "family-detail",
        kwargs={"type_slug": CHECKLIST_SLUG, "slug": resource.pk},
    )


def put_state(client, front_end, resource, state):
    stored = Resource.objects.get(pk=resource.pk)
    return client.put(
        item_url(front_end, resource),
        json.dumps({"rbac_context": "org", "state": state}),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def put_status(client, front_end, resource, state):
    """The status of `client`'s PUT moving `resource` to `state`, rolled
    back: the resource stays as it was, for the next question."""
    with transaction.atomic():
        response = put_state(client, front_end, resource, state)
        transaction.set_rollback(True)
    return response.status_code


def in_my_work(client, front_end, resource):
    """Whether ``my-work/mine/`` lists `resource` for `client`."""
    response = client.get(api_url(front_end, "my-work-detail", args=["mine"]))
    assert response.status_code == 200, response.content
    wanted = "http://testserver" + item_url(front_end, resource)
    return wanted in [item["href"] for item in response.json()["items"]]


def four_answers(user, front_end, resource):
    """What the PUT moving `resource` to "review", ``may_act``,
    ``actionable`` and my work answer `user` about it: the PUT's status,
    each exit's answer, whether ``actionable`` yields it, whether my work
    lists it."""
    client = logged_in(user)
    resource = Resource.objects.get(pk=resource.pk)
    return (
        put_status(client, front_end, resource, "review"),
        {move.name: move.answer for move in may_act_on(user, resource).exits},
        [found.pk for found, _ in actionable(user, [resource])] == [resource.pk],
        in_my_work(client, front_end, resource),
    )


@pytest.mark.django_db
def test_four_answers_follow_adoption(front_end):
    row, policy = revisioned_flow(front_end, REVISION_1, REVISION_2)
    adopt(front_end, policy, 1)
    resource = store(row)
    submitter, sender = granted("submit"), granted("send")

    assert four_answers(submitter, front_end, resource) == (
        200,
        {"submit": Answer.YES},
        True,
        True,
    )
    assert four_answers(sender, front_end, resource) == (
        400,
        {"submit": Answer.NO},
        False,
        False,
    )

    adopt(front_end, policy, 2)

    assert four_answers(submitter, front_end, resource) == (
        400,
        {"send": Answer.NO},
        False,
        False,
    )
    assert four_answers(sender, front_end, resource) == (
        200,
        {"send": Answer.YES},
        True,
        True,
    )


@pytest.fixture
def reported_saves():
    """The decision of each `CHECKLIST` ``scrud_post_save``, in order."""
    reported = []

    def record(sender, resource_type_uri=None, decision=None, **kwargs):
        if resource_type_uri == CHECKLIST:
            reported.append(decision)

    scrud_post_save.connect(record, weak=False, dispatch_uid="test-policy-adoption")
    try:
        yield reported
    finally:
        scrud_post_save.disconnect(dispatch_uid="test-policy-adoption")


@pytest.mark.django_db
def test_the_decision_names_the_adopted_revision(front_end, reported_saves):
    row, policy = revisioned_flow(front_end, REVISION_1, REVISION_2)
    adopt(front_end, policy, 2)
    resource = store(row)
    reported_saves.clear()  # the unchecked save storing it

    response = put_state(logged_in(granted("send")), front_end, resource, "review")

    assert response.status_code == 200, response.content
    ((context,),) = [decision.contexts for decision in reported_saves]
    assert context.transition.transition == "send"
    assert context.policy.resource.pk == policy.pk
    assert context.policy.revision_number == 2


@pytest.mark.django_db
def test_nothing_adopted_falls_back_to_the_default(front_end):
    default = {
        "initial_states": {"fresh": 'state == "fresh"'},
        "states": {},
        "transitions": {},
    }
    with override_settings(
        SCRUD_WORKFLOW={"DEFAULT_WORKFLOW_POLICIES": {CHECKLIST: default}}
    ):
        # Revision 1 would refuse "fresh"; it is drafted, not adopted.
        _, policy = revisioned_flow(front_end, REVISION_1)
        assert Resource.objects.get(pk=policy.pk).content.get("adopted") is None
        assert workflow_policy_for(CHECKLIST, "org").resource is None
        client = logged_in(user_with(({"http.POST": [CHECKLIST]}, "org")))
        url = api_url(front_end, "family-list", kwargs={"type_slug": CHECKLIST_SLUG})

        def post(state):
            return client.post(
                url,
                json.dumps({"rbac_context": "org", "state": state}),
                content_type="application/json",
            )

        assert post("fresh").status_code == 201
        refused = post("draft")
        assert refused.status_code == 400, refused.content
        assert refused.json()["policy"] == {"resource_type": CHECKLIST, "default": True}


def refused_send(front_end, *read):
    """The body of the refused PUT of a draft `CHECKLIST` to "review" under
    revision 2 adopted, by a writer granted ``withdraw`` only who may GET
    each type of `read`. Returns the body and the policy."""
    row, policy = revisioned_flow(front_end, REVISION_1, REVISION_2)
    adopt(front_end, policy, 2)
    resource = store(row)
    writer = granted("withdraw", read=read)

    response = put_state(logged_in(writer), front_end, resource, "review")

    assert response.status_code == 400, response.content
    return response.json(), policy


@pytest.mark.django_db
def test_errors_name_the_revision(front_end):
    body, policy = refused_send(
        front_end, WORKFLOW_POLICY_TYPE_URI, WORKFLOW_POLICY_REVISION_TYPE_URI
    )

    assert body["type"] == TRANSITION_INVALID
    assert body["policy"] == "http://testserver" + policy_url(front_end, policy)
    assert body["revision"] == 2
    assert (body["prior_state"], body["proposed_state"]) == ("draft", "review")
    assert body["message"] == (
        "The user isn't authorized to perform this state transition on this "
        "resource. (revision 2 of the workflow policy)"
    )


HIDDEN = {
    "type": TRANSITION_INVALID,
    "title": "Invalid workflow transition",
    "status": 400,
    "detail": HiddenWorkflowTransitionError.MESSAGE,
    "policy": None,
    "prior_state": None,
    "proposed_state": None,
    "message": HiddenWorkflowTransitionError.MESSAGE,
}


def problem(body):
    """`body` without the problem's links and instance, which name the
    request."""
    return {
        key: value
        for key, value in body.items()
        if key not in ("instance", "_links", "links")
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "read",
    [
        pytest.param((WORKFLOW_POLICY_TYPE_URI,), id="policy-only"),
        pytest.param((WORKFLOW_POLICY_REVISION_TYPE_URI,), id="revision-only"),
        pytest.param((), id="neither"),
    ],
)
def test_states_hidden_without_read_on_the_revision(front_end, read):
    body, _ = refused_send(front_end, *read)

    assert problem(body) == HIDDEN, body


@pytest.mark.django_db
def test_states_shown_with_read_on_both(front_end):
    body, _ = refused_send(
        front_end, WORKFLOW_POLICY_TYPE_URI, WORKFLOW_POLICY_REVISION_TYPE_URI
    )

    assert body["prior_state"] == "draft" and body["revision"] == 2, body


@pytest.mark.django_db
@pytest.mark.parametrize("past_the_api", ["no-such-revision", "other-context"])
def test_adopting_no_revision_of_its_own_is_improperly_configured(
    front_end, past_the_api
):
    """An ``adopted`` naming none of the policy's revisions in its context
    (stored past the API's check) raises ``ImproperlyConfigured`` when its
    context's turn comes, as several policies in one context do."""
    _, policy = revisioned_flow(front_end, REVISION_1)
    if past_the_api == "other-context":
        workflow_policy_revision_resource_type()
        ResourceRegistration.register(
            {"policy": str(policy.pk), "rbac_context": "elsewhere", "revision": 2}
            | REVISION_2,
            WORKFLOW_POLICY_REVISION_SLUG,
        )
    stored = Resource.objects.get(pk=policy.pk)
    ResourceRegistration.update(
        content=dict(stored.content, adopted=2),
        register_type="workflow-policies",
        slug=str(policy.pk),
    )

    found = workflow_policies_for(CHECKLIST, ["any", "org"])
    assert next(found) == ("any", None)
    with pytest.raises(ImproperlyConfigured, match=f"pk {policy.pk}.*adopts 2"):
        next(found)
