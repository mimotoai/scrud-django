"""The README's "Workflow flows shared through roles" example runs as
written: its two flows ("Simple" and "Review & approve") and their first
revisions are stored, drafted and adopted through the API as shown (each
revision's ``policy`` replaced by its flow's key), and its two roles
(Checklist admin, with ``["*"]``, and Filler) are assigned in two
organizations' contexts. The writes then go as the README says, and the section's
`workflow-requirement-unmet` body is what a reader of the flow is answered."""

import json
import re
from pathlib import Path

import pytest
from django.test import Client
from django.utils.http import quote_etag

from scrud_django import families as public
from scrud_django.core.moves import Answer, Move, may_act_on
from scrud_django.core.signals import scrud_post_save
from scrud_django.models import Resource
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_URI,
)

from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url
from .test_policy_adoption import admin

ROOT = Path(__file__).parent.parent
PREFIX = "https://checklists.example/types/"
TODO = PREFIX + "todo"
RELEASE = PREFIX + "release-checklist"
SIMPLE = "urn:scrud:workflow:checklists:simple"
REVIEW = "urn:scrud:workflow:checklists:review-and-approve"
STRANDED = "https://api.openteams.com/http-problem/workflow-policy-revision-stranded"
INVALID = "http://api.openteams.com/http-problem/workflow-transition-invalid"


def _problem():
    """The section's `workflow-requirement-unmet` body."""
    readme = (ROOT / "README.md").read_text()
    start = readme.index("\nA `workflow-requirement-unmet` problem, the same from")
    return json.loads(re.search(r"```json\n(.*?)```", readme[start:], re.S)[1])


def _example():
    """The JSON blocks of the section's example, in order: Simple, its
    revision, Review & approve, its revision, Checklist admin, Filler."""
    readme = (ROOT / "README.md").read_text()
    start = readme.index("\n#### Workflow flows shared through roles\n")
    section = readme[start : readme.index("\n### ", start + 1)]
    example = section[section.index("For example, a checklist app") :]
    return [
        json.loads(block) for block in re.findall(r"```json\n(.*?)```", example, re.S)
    ]


@pytest.fixture(autouse=True)
def checklists(monkeypatch, front_end):
    """The app's family, declared in code for the test, and its two types."""
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    schema = {"type": "object"}
    context = {"@context": {"step": "https://checklists.example/terms/step"}}
    return {
        TODO: store_defined_type(TODO, "readme-flows-todos", schema, context),
        RELEASE: store_defined_type(
            RELEASE, "readme-flows-release-checklists", schema, context
        ),
    }


@pytest.fixture
def decisions():
    sent = []

    def receive(sender, **kwargs):
        sent.append(kwargs.get("decision"))

    scrud_post_save.connect(receive, weak=False)
    yield sent
    scrud_post_save.disconnect(receive)


def store_flow(front_end, client, policy, revision):
    """`policy` POSTed, `revision` drafted for it, then adopted."""
    response = client.post(
        api_url(front_end, "workflow-policies-list"),
        json.dumps(policy),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    stored = Resource.objects.get(urn=policy["urn"])
    response = client.post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps(dict(revision, policy=str(stored.pk))),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    return adopt(front_end, client, stored, 1)


def adopt(front_end, client, policy, number):
    stored = Resource.objects.get(pk=policy.pk)
    return client.put(
        api_url(front_end, "workflow-policies-detail", args=[stored.pk]),
        json.dumps(dict(stored.content, adopted=number)),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def logged_in(user):
    client = Client()
    client.force_login(user)
    return client


def create(front_end, row, client, **content):
    response = client.post(
        api_url(front_end, "family-list", kwargs={"type_slug": row.slug}),
        json.dumps(content),
        content_type="application/json",
    )
    if response.status_code != 201:
        return response, None
    pk = response["Location"].rstrip("/").rsplit("/", 1)[-1]
    return response, Resource.objects.get(pk=pk)


def put(front_end, client, resource, **changes):
    stored = Resource.objects.get(pk=resource.pk)
    return client.put(
        api_url(
            front_end,
            "family-detail",
            kwargs={"type_slug": stored.resource_type.slug, "slug": stored.pk},
        ),
        json.dumps(dict(stored.content, **changes)),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


@pytest.mark.django_db
def test_the_readme_flows_example_runs(front_end, checklists, decisions):
    simple, simple_1, review, review_1, admin_role, filler_role = _example()
    assert (simple["name"], review["name"]) == ("Simple", "Review & approve")
    assert admin_role["http.PUT"][RELEASE]["condition"]["authorized_transitions"] == [
        "*"
    ]
    platform = admin()
    assert store_flow(front_end, platform, simple, simple_1).status_code == 200
    assert store_flow(front_end, platform, review, review_1).status_code == 200
    acme_admin = logged_in(user_with((admin_role, "acme")))
    globex_admin = logged_in(user_with((admin_role, "globex")))
    filler_user = user_with((filler_role, "acme"))
    filler = logged_in(filler_user)

    # Acme's filler creates a release checklist and submits it.
    response, checklist = create(
        front_end,
        checklists[RELEASE],
        filler,
        rbac_context="acme",
        step="filling",
        complete=False,
    )
    assert response.status_code == 201, response.content
    moves = may_act_on(filler_user, checklist)
    assert Move("submit", "filling", "awaiting_approval", Answer.YES, REVIEW) in (
        moves.exits
    )
    # Incomplete, the submit is refused for its requirement (#73). The filler
    # may not read the flow, so the entry names only the requirements.
    problem = _problem()
    (entry,) = problem["unmet"]
    response = put(front_end, filler, checklist, step="awaiting_approval")
    assert response.status_code == 400, response.content
    assert response.json() == dict(
        problem, unmet=[{"requirements": entry["requirements"]}]
    )
    # A filler who may read the flow and its revision is answered as shown.
    flow_reader = {
        "http.GET": [WORKFLOW_POLICY_TYPE_URI, WORKFLOW_POLICY_REVISION_TYPE_URI]
    }
    reader = logged_in(user_with((filler_role, "acme"), (flow_reader, "checklists")))
    response = put(front_end, reader, checklist, step="awaiting_approval")
    assert response.status_code == 400, response.content
    assert response.json() == problem
    response = put(
        front_end, filler, checklist, step="awaiting_approval", complete=True
    )
    assert response.status_code == 200, response.content
    (flow,) = decisions[-1].get("acme").flows
    assert (flow.urn, flow.revision, flow.transition.transition) == (
        REVIEW,
        1,
        "submit",
    )

    # They cannot approve it, nor skip from filling to approved: skipping is
    # no transition of the flow, and they may act from filling (submit), so
    # it is the 400 (#73).
    assert put(front_end, filler, checklist, step="approved").status_code == 403
    _, skipping = create(
        front_end, checklists[RELEASE], filler, rbac_context="acme", step="filling"
    )
    response = put(front_end, filler, skipping, step="approved")
    assert response.status_code == 400, response.content
    assert response.json()["type"] == INVALID, response.content
    assert Resource.objects.get(pk=skipping.pk).content["step"] == "filling"
    # Acme's admin can approve it.
    response = put(front_end, acme_admin, checklist, step="approved")
    assert response.status_code == 200, response.content

    # Globex's admin moves Globex's work, and none of Acme's.
    response, todo = create(
        front_end, checklists[TODO], globex_admin, rbac_context="globex", done=False
    )
    assert response.status_code == 201, response.content
    assert put(front_end, globex_admin, todo, done=True).status_code == 200
    assert put(
        front_end, globex_admin, skipping, step="awaiting_approval"
    ).status_code in (
        403,
        404,
    )

    # A third organization whose roles name no flow: plain grants decide.
    plain = logged_in(
        user_with(({"http.GET": [RELEASE], "http.POST": [RELEASE]}, "initech"))
    )
    response, _ = create(
        front_end, checklists[RELEASE], plain, rbac_context="initech", step="anything"
    )
    assert response.status_code == 201, response.content

    # Adopting a revision 2 checks the release checklists of acme and globex.
    revision_2 = dict(
        review_1,
        revision=2,
        states={
            "awaiting_approval": 'step == "awaiting_approval"',
            "released": 'step == "released"',
        },
        transitions={"submit": {"from": "filling", "to": "awaiting_approval"}},
    )
    stored = Resource.objects.get(urn=REVIEW)
    response = platform.post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps(dict(revision_2, policy=str(stored.pk))),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    response = adopt(front_end, platform, stored, 2)
    assert response.status_code == 409, response.content
    body = response.json()
    assert body["type"] == STRANDED
    assert [(found["context"], found["key"]) for found in body["stranded"]] == [
        ("acme", str(checklist.pk))
    ]
    assert "contexts 'acme', 'globex'" in body["detail"], body["detail"]
