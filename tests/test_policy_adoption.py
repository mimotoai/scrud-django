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
from scrud_django.models import Resource, ResourceContext, ResourceType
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


def four_answers(user, front_end, resource, to="review"):
    """What the PUT moving `resource` to `to`, ``may_act``,
    ``actionable`` and my work answer `user` about it: the PUT's status,
    each exit's answer, whether ``actionable`` yields it, whether my work
    lists it."""
    client = logged_in(user)
    resource = Resource.objects.get(pk=resource.pk)
    return (
        put_status(client, front_end, resource, to),
        {move.name: move.answer for move in may_act_on(user, resource).exits},
        [found.pk for found, _ in actionable(user, [resource])] == [resource.pk],
        in_my_work(client, front_end, resource),
    )


@pytest.mark.django_db
def test_four_answers_follow_adoption(front_end):
    row, policy = revisioned_flow(front_end, REVISION_1, REVISION_2)
    adopt(front_end, policy, 1)
    resource = store(row)
    in_review = store(row, "review")
    submitter, sender = granted("submit"), granted("send")
    withdrawer = granted("withdraw")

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
    # Revision 1 has withdraw, out of "review".
    assert four_answers(withdrawer, front_end, in_review, to="draft") == (
        200,
        {"withdraw": Answer.YES},
        True,
        True,
    )

    adopt(front_end, policy, 2)

    # Revision 2 has no exit out of "review": withdraw is gone.
    assert four_answers(withdrawer, front_end, in_review, to="draft") == (
        400,
        {},
        False,
        False,
    )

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


# The stranded-instance check (spec §3): an adoption is refused (409) when it
# would leave a resource of the policy's type in its context in no state of
# the policy in effect, or in several.

STRANDED = "https://api.openteams.com/http-problem/workflow-policy-revision-stranded"
# Revision 2 of the stranding tests: "done" content is in two states.
OVERLAPPING = {
    "initial_states": {"draft": 'state == "draft"'},
    "states": {
        "approved": 'state == "done"',
        "rejected": 'state == "done" || state == "refused"',
    },
    "transitions": {},
}


def put_policy(front_end, policy, client=None, **changes):
    """`client`'s (by default an administrator's) PUT of `policy` as
    stored, with `changes`."""
    stored = Resource.objects.get(pk=policy.pk)
    return (client or admin()).put(
        policy_url(front_end, policy),
        json.dumps(dict(stored.content, **changes)),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def store_content(row, content):
    """A `CHECKLIST` whose content is `content`, stored unchecked."""
    return Resource.objects.create(
        resource_type=row, content=content, etag=uuid4().hex, modified_at=now()
    )


def entry(front_end, resource, *states):
    """The ``stranded`` entry naming `resource`, in `states`."""
    return {
        "key": str(resource.pk),
        "href": "http://testserver" + item_url(front_end, resource),
        "states": list(states),
    }


def adopted_of(policy):
    return Resource.objects.get(pk=policy.pk).content.get("adopted")


@pytest.fixture
def scans(monkeypatch):
    """The ``(type_uri, context)`` of each `stranded_resources` scan."""
    from scrud_django.core import adoption

    calls = []
    scan = adoption.stranded_resources

    def recorded(type_uri, context, *args, **kwargs):
        calls.append((type_uri, context))
        return scan(type_uri, context, *args, **kwargs)

    monkeypatch.setattr(adoption, "stranded_resources", recorded)
    return calls


@pytest.mark.django_db
def test_adoption_refused_lists_stranded(front_end):
    row, policy = revisioned_flow(front_end, REVISION_1, OVERLAPPING)
    adopt(front_end, policy, 1)
    store(row, "draft")
    lost = store(row, "review")
    done = store(row, "done")

    response = put_policy(front_end, policy, adopted=2)

    assert response.status_code == 409, response.content
    assert problem(response.json()) == {
        "type": STRANDED,
        "title": "Workflow revision would strand resources",
        "status": 409,
        "detail": (
            f"Revision 2 of workflow policy 'flow' leaves 2 resources of "
            f"{CHECKLIST} in context 'org' in no state or in several: "
            f"{lost.pk}, {done.pk}."
        ),
        "revision": 2,
        "count": 2,
        "stranded": [
            entry(front_end, lost),
            entry(front_end, done, "approved", "rejected"),
        ],
    }
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_resources_under_every_row_of_the_type_are_checked(front_end):
    """An IRI may have several ``ResourceType`` rows (follow-up
    ``type-registration-race``): the resources stored under each are
    checked, and each is linked through its own row, where its item route
    finds it."""
    row, policy = revisioned_flow(front_end, REVISION_1)
    store(row, "draft")
    lost = store(row, "lost")
    twin = ResourceType.objects.get(pk=row.pk)
    twin.pk = None
    twin.slug = "policy-adoption-twins"
    twin.save()
    twin_lost = store(twin, "lost")

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    twin_url = api_url(
        front_end,
        "family-detail",
        kwargs={"type_slug": twin.slug, "slug": twin_lost.pk},
    )
    stranded = response.json()["stranded"]
    assert stranded == [
        entry(front_end, lost),
        {
            "key": str(twin_lost.pk),
            "href": "http://testserver" + twin_url,
            "states": [],
        },
    ]
    assert adopted_of(policy) is None
    # Each link finds its resource.
    client = admin()
    for found in stranded:
        assert client.get(found["href"]).status_code == 200, found


@pytest.mark.django_db
def test_an_instance_no_route_of_the_serving_version_links_has_no_href(monkeypatch):
    """A stranded resource whose type the API version serving the request
    serves under no slug (``type_reverse`` raises ``LookupError``) is
    named with no link, as one no route reverses, not a 500."""
    from types import SimpleNamespace

    from scrud_django.core import adoption
    from scrud_django.core import urls as core_urls
    from scrud_django.core.versions import serving_as

    monkeypatch.setattr(core_urls, "_code_declared", lambda resource_type: True)
    resource_type = SimpleNamespace(
        type_uri="https://policy-adoption.test/types/Unserved", slug="unserved"
    )

    with serving_as("policy-adoption-unserved"):
        assert adoption._href(resource_type, 1, None) is None


@pytest.mark.django_db
def test_cap_and_count(front_end):
    from scrud_django.core.adoption import STRANDED_CAP

    row, policy = revisioned_flow(front_end, REVISION_1)
    lost = [store(row, "lost") for _ in range(STRANDED_CAP + 1)]

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["count"] == 101
    assert [found["key"] for found in body["stranded"]] == [
        str(resource.pk) for resource in lost[:100]
    ]
    assert body["detail"].startswith(
        "Revision 1 of workflow policy 'flow' leaves 101 resources of "
    ), body["detail"]
    assert body["detail"].endswith(f"{lost[99].pk}, and 1 more."), body["detail"]
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_only_the_policys_context(front_end):
    row, policy = revisioned_flow(front_end, REVISION_1, REVISION_2)
    adopt(front_end, policy, 1)
    store_content(row, {"rbac_context": "elsewhere", "state": "lost"})

    assert put_policy(front_end, policy, adopted=2).status_code == 200
    assert adopted_of(policy) == 2

    both = store_content(row, {"rbac_context": ["elsewhere", "org"], "state": "lost"})
    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(front_end, both)]
    assert adopted_of(policy) == 2


@pytest.mark.django_db
def test_non_mapping_content_is_stranded(front_end):
    """Review Focus 2: content that is not a mapping (a list, stored before
    0.12.0, in the default context) and content lacking the field the
    conditions read are stranded in no state, never a 500."""
    row = store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {"resource_type": CHECKLIST, "name": "flow"}, "workflow-policies"
    )
    response = admin().post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps({"policy": str(policy.pk), "revision": 1, **REVISION_1}),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    listed = store_content(row, ["draft"])
    fieldless = store_content(row, {"title": "no state"})
    store_content(row, {"state": "draft"})

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["stranded"] == [entry(front_end, listed), entry(front_end, fieldless)]
    assert body["detail"].endswith(
        f"in context '' in no state or in several: {listed.pk}, {fieldless.pk}."
    ), body["detail"]


@pytest.mark.django_db
@pytest.mark.parametrize("stale", ["no-rows", "moved-in"])
def test_resources_whose_context_rows_are_stale_are_checked(front_end, stale):
    """The candidates are selected by their ``ResourceContext`` rows and,
    as those may be stale (``QuerySet.update()`` does not keep them), by
    their content: a resource with no rows at all, or moved into the
    policy's context by an update while its rows name another, is checked
    by its content."""
    row, policy = revisioned_flow(front_end, REVISION_1)
    store(row, "draft")
    if stale == "no-rows":
        lost = store(row, "lost")
        ResourceContext.objects.filter(resource=lost).delete()
    else:
        lost = store_content(row, {"rbac_context": "elsewhere", "state": "lost"})
        Resource.objects.filter(pk=lost.pk).update(
            content={"rbac_context": "org", "state": "lost"}
        )
        assert list(
            ResourceContext.objects.filter(resource=lost).values_list(
                "rbac_context", flat=True
            )
        ) == ["elsewhere"]

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(front_end, lost)]
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_a_resource_moved_into_the_default_context_is_checked(front_end):
    """A policy in the default context (no ``rbac_context``) checks a
    resource whose content names no ``rbac_context``, even when its rows,
    stale, name another context."""
    row = store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {"resource_type": CHECKLIST, "name": "flow"}, "workflow-policies"
    )
    response = admin().post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps({"policy": str(policy.pk), "revision": 1, **REVISION_1}),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    store_content(row, {"state": "draft"})
    lost = store_content(row, {"rbac_context": "elsewhere", "state": "lost"})
    Resource.objects.filter(pk=lost.pk).update(content={"state": "lost"})

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(front_end, lost)]
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_a_resource_in_several_of_the_policys_contexts_is_counted_once():
    """A policy stored past the API with a list ``rbac_context``
    (``scrud_django.W001``; the API refuses one, so the check is asked
    directly) is checked in each of its contexts; a resource in two of them
    is stranded once, named and counted once."""
    from scrud_django.core.adoption import check_adoption
    from scrud_django.exceptions import WorkflowRevisionStrandsError

    row = store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    workflow_policy_revision_resource_type()
    contexts = ["org", "team"]
    prior = {
        "resource_type": CHECKLIST,
        "rbac_context": contexts,
        "name": "flow",
        "last_revision": 1,
    }
    policy = ResourceRegistration.register(dict(prior), "workflow-policies")
    ResourceRegistration.register(
        {"policy": str(policy.pk), "rbac_context": contexts, "revision": 1}
        | REVISION_1,
        WORKFLOW_POLICY_REVISION_SLUG,
    )
    store_content(row, {"rbac_context": "org", "state": "draft"})
    lost = store_content(row, {"rbac_context": contexts, "state": "lost"})
    policy.content = dict(prior, adopted=1)

    with pytest.raises(WorkflowRevisionStrandsError) as refused:
        check_adoption(policy, prior, "default")

    assert refused.value.count == 1
    assert [found["key"] for found in refused.value.stranded] == [str(lost.pk)]
    assert str(refused.value.detail) == (
        f"Revision 1 of workflow policy 'flow' leaves 1 resource of "
        f"{CHECKLIST} in contexts 'org', 'team' in no state or in several: "
        f"{lost.pk}."
    )


@pytest.mark.django_db
def test_rename_only_is_not_scanned(front_end, scans):
    row, policy = revisioned_flow(front_end, REVISION_1)
    adopt(front_end, policy, 1)
    store(row, "lost")
    scans.clear()

    response = put_policy(front_end, policy, name="renamed")

    assert response.status_code == 200, response.content
    assert scans == []
    assert Resource.objects.get(pk=policy.pk).content["name"] == "renamed"


@pytest.mark.django_db
def test_adopt_and_rename_together_is_scanned(front_end, scans):
    row, policy = revisioned_flow(front_end, REVISION_1, REVISION_2)
    adopt(front_end, policy, 1)
    lost = store(row, "lost")
    scans.clear()

    response = put_policy(front_end, policy, adopted=2, name="renamed")

    assert response.status_code == 409, response.content
    assert scans == [(CHECKLIST, "org")]
    assert response.json()["detail"] == (
        f"Revision 2 of workflow policy 'renamed' leaves 1 resource of "
        f"{CHECKLIST} in context 'org' in no state or in several: {lost.pk}."
    )
    assert Resource.objects.get(pk=policy.pk).content["name"] == "flow"


@pytest.mark.django_db
def test_superusers_are_refused_too(front_end):
    """The check is an integrity check, not workflow authorization, which a
    superuser overrides (#31)."""
    row, policy = revisioned_flow(front_end, REVISION_1)
    store(row, "lost")
    superuser = UserFactory(is_staff=True, is_superuser=True)

    response = put_policy(front_end, policy, logged_in(superuser), adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["type"] == STRANDED
    assert adopted_of(policy) is None


FRESH_DEFAULT = {
    "initial_states": {"fresh": 'state == "fresh"'},
    "states": {},
    "transitions": {},
}


@pytest.mark.django_db
def test_unadopting_checks_the_default(front_end):
    row, policy = revisioned_flow(front_end, REVISION_1)
    adopt(front_end, policy, 1)
    store(row, "fresh")
    draft = store(row, "draft")

    with override_settings(
        SCRUD_WORKFLOW={"DEFAULT_WORKFLOW_POLICIES": {CHECKLIST: FRESH_DEFAULT}}
    ):
        response = put_policy(front_end, policy, adopted=None)

    assert response.status_code == 409, response.content
    body = problem(response.json())
    assert body == {
        "type": STRANDED,
        "title": "Workflow revision would strand resources",
        "status": 409,
        "detail": (
            f"The settings default for {CHECKLIST} leaves 1 resource of "
            f"{CHECKLIST} in context 'org' in no state or in several: {draft.pk}."
        ),
        "revision": None,
        "count": 1,
        "stranded": [entry(front_end, draft)],
    }
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_unadopting_without_a_default_is_not_checked(front_end, scans):
    row, policy = revisioned_flow(front_end, REVISION_1)
    adopt(front_end, policy, 1)
    store(row, "lost")
    scans.clear()

    response = put_policy(front_end, policy, adopted=None)

    assert response.status_code == 200, response.content
    assert scans == []
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_converting_a_legacy_policy_is_an_adoption(front_end):
    row = store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    legacy = {"resource_type": CHECKLIST, "rbac_context": "org", **REVISION_1}
    policy = ResourceRegistration.register(dict(legacy), "workflow-policies")
    response = admin().post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps(
            {"policy": str(policy.pk), "rbac_context": "org", "revision": 1}
            | REVISION_2
        ),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    store(row, "review")
    lost = store(row, "lost")
    stored = Resource.objects.get(pk=policy.pk)
    converted = {
        "resource_type": CHECKLIST,
        "rbac_context": "org",
        "name": "flow",
        "last_revision": 1,
        "adopted": 1,
    }

    response = admin().put(
        policy_url(front_end, policy),
        json.dumps(converted),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )

    # Revision 1 here is REVISION_2's states: "review" is one of them.
    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(front_end, lost)]
    # The policy's generated URN is part of its content now.
    assert Resource.objects.get(pk=policy.pk).content == dict(
        legacy, last_revision=1, urn=policy.urn
    )


def a_legacy_policy_with_a_revision(front_end):
    """`CHECKLIST` stored, a legacy policy for it in "org" (REVISION_1's
    states), and its revision 1 (REVISION_2's states) drafted through the
    API. Returns the type's row, the policy and its legacy content."""
    row = store_defined_type(CHECKLIST, CHECKLIST_SLUG, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    legacy = {"resource_type": CHECKLIST, "rbac_context": "org", **REVISION_1}
    policy = ResourceRegistration.register(dict(legacy), "workflow-policies")
    response = draft(admin(), front_end, policy, 1, REVISION_2)
    assert response.status_code == 201, response.content
    return row, policy, legacy


def converting_put(front_end, policy):
    """An administrator's PUT converting the legacy `policy` to the
    revisioned form, adopting nothing."""
    stored = Resource.objects.get(pk=policy.pk)
    converted = {
        "resource_type": CHECKLIST,
        "rbac_context": "org",
        "name": "flow",
        "last_revision": 1,
    }
    return admin().put(
        policy_url(front_end, policy),
        json.dumps(converted),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


@pytest.mark.django_db
def test_converting_adopting_nothing_checks_the_default(front_end):
    """Converting a legacy policy is an adoption whatever the revisioned
    form adopts: adopting nothing, it puts the settings default in effect
    in place of its own states, and is checked against it."""
    row, policy, legacy = a_legacy_policy_with_a_revision(front_end)
    store(row, "fresh")
    draft_one = store(row, "draft")

    with override_settings(
        SCRUD_WORKFLOW={"DEFAULT_WORKFLOW_POLICIES": {CHECKLIST: FRESH_DEFAULT}}
    ):
        response = converting_put(front_end, policy)

    assert response.status_code == 409, response.content
    assert problem(response.json()) == {
        "type": STRANDED,
        "title": "Workflow revision would strand resources",
        "status": 409,
        "detail": (
            f"The settings default for {CHECKLIST} leaves 1 resource of "
            f"{CHECKLIST} in context 'org' in no state or in several: "
            f"{draft_one.pk}."
        ),
        "revision": None,
        "count": 1,
        "stranded": [entry(front_end, draft_one)],
    }
    # The policy's generated URN is part of its content now.
    assert Resource.objects.get(pk=policy.pk).content == dict(
        legacy, last_revision=1, urn=policy.urn
    )


@pytest.mark.django_db
def test_converting_adopting_nothing_without_a_default_is_not_checked(front_end, scans):
    row, policy, _ = a_legacy_policy_with_a_revision(front_end)
    store(row, "lost")

    response = converting_put(front_end, policy)

    assert response.status_code == 200, response.content
    assert scans == []
    content = Resource.objects.get(pk=policy.pk).content
    assert content["name"] == "flow"
    assert "states" not in content
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_server_side_saves_are_not_checked(front_end, scans):
    """``ResourceRegistration`` writes skip the check, as they skip a
    policy's validation."""
    row, policy = revisioned_flow(front_end, REVISION_1)
    store(row, "lost")

    ResourceRegistration.update(
        content=dict(Resource.objects.get(pk=policy.pk).content, adopted=1),
        register_type="workflow-policies",
        slug=str(policy.pk),
    )

    assert scans == []
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_adopting_a_revision_that_does_not_compile_is_refused(front_end):
    """A revision stored past the API whose states do not pass the policy
    checks (``scrud_django.E005``) cannot be adopted: a 400 naming it, as
    the API refuses an invalid policy, not a 500."""
    _, policy = revisioned_flow(front_end, REVISION_1)
    revision = Resource.objects.get(
        resource_type__type_uri=WORKFLOW_POLICY_REVISION_TYPE_URI,
        content__policy=str(policy.pk),
    )
    broken = dict(
        revision.content,
        transitions={"submit": {"from": "draft", "to": "nowhere"}},
    )
    Resource.objects.filter(pk=revision.pk).update(content=broken)

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 400, response.content
    body = response.json()
    assert body["type"] == (
        "https://api.openteams.com/http-problem/workflow-policy-invalid"
    ), body
    assert body["detail"].startswith(
        f"Revision 1 of workflow policy 'flow' (WorkflowPolicyRevision pk "
        f"{revision.pk}) is invalid: "
    ), body["detail"]
    assert "nowhere" in body["detail"], body["detail"]
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_a_revision_deleted_since_the_validation_is_refused(front_end, monkeypatch):
    """Under the lock, the adopted revision is read again: one a concurrent
    delete committed since the write's validation is refused (400) as the
    validation refuses it, never adopted."""
    from scrud_django.core import adoption

    _, policy = revisioned_flow(front_end, REVISION_1)
    monkeypatch.setattr(adoption, "adopted_revision", lambda *args: None)

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 400, response.content
    assert response.json()["detail"] == (
        "A WorkflowPolicy's adopted must be the number of one of its revisions, "
        "or null; not 1."
    )
    assert adopted_of(policy) is None


# Authorization (spec §5): drafting and adopting are granted on two types, so
# a role may hold one without the other; a policy over ``WorkflowPolicy``
# governs adoption as it governs any write of its type.


def draft(client, front_end, policy, number, fields=REVISION_1):
    """`client`'s POST of revision `number` of `policy`, `fields` its states."""
    return client.post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps(
            {"policy": str(policy.pk), "rbac_context": "org", "revision": number}
            | fields
        ),
        content_type="application/json",
    )


@pytest.mark.django_db
def test_drafter_cannot_adopt(front_end):
    _, policy = revisioned_flow(front_end, REVISION_1)
    drafter = logged_in(
        user_with(
            (
                {
                    "http.GET": [WORKFLOW_POLICY_REVISION_TYPE_URI],
                    "http.POST": [WORKFLOW_POLICY_REVISION_TYPE_URI],
                },
                "org",
            )
        )
    )

    refused = put_policy(front_end, policy, drafter, adopted=1)

    assert refused.status_code == 403, refused.content
    assert adopted_of(policy) is None
    drafted = draft(drafter, front_end, policy, 2, REVISION_2)
    assert drafted.status_code == 201, drafted.content
    assert Resource.objects.get(pk=policy.pk).content["last_revision"] == 2


@pytest.mark.django_db
def test_adopter_cannot_draft(front_end):
    _, policy = revisioned_flow(front_end, REVISION_1)
    adopter = logged_in(user_with(({"http.PUT": [WORKFLOW_POLICY_TYPE_URI]}, "org")))

    refused = draft(adopter, front_end, policy, 2, REVISION_2)

    assert refused.status_code == 403, refused.content
    assert Resource.objects.get(pk=policy.pk).content["last_revision"] == 1
    adopted = put_policy(front_end, policy, adopter, adopted=1)
    assert adopted.status_code == 200, adopted.content
    assert adopted_of(policy) == 1


# A legacy policy whose type is ``WorkflowPolicy``: a policy in "org" is idle
# until it adopts a revision, then live.
POLICY_OVER_POLICIES = {
    "resource_type": WORKFLOW_POLICY_TYPE_URI,
    "rbac_context": "org",
    "initial_states": {"idle": "adopted == null"},
    "states": {"live": "adopted != null"},
    "transitions": {"go_live": {"from": "idle", "to": "live"}},
}


def adopter_making(*transitions):
    """A user who may, in "org", PUT a ``WorkflowPolicy`` making
    `transitions` (``scrud_workflow``)."""
    return user_with(
        (
            {
                "http.PUT": {
                    WORKFLOW_POLICY_TYPE_URI: {
                        "condition": {
                            "operator": "scrud_workflow",
                            "authorized_transitions": list(transitions),
                        }
                    }
                }
            },
            "org",
        )
    )


@pytest.mark.django_db
def test_a_policy_over_policies_governs_adoption(front_end):
    _, policy = revisioned_flow(front_end, REVISION_1)
    # Idle: its ``adopted`` is null, as the policy over it reads it.
    ResourceRegistration.update(
        content=dict(Resource.objects.get(pk=policy.pk).content, adopted=None),
        register_type="workflow-policies",
        slug=str(policy.pk),
    )
    ResourceRegistration.register(dict(POLICY_OVER_POLICIES), "workflow-policies")

    refused = put_policy(
        front_end, policy, logged_in(adopter_making("__SAME_STATE__")), adopted=1
    )

    assert refused.status_code == 400, refused.content
    assert refused.json()["type"] == TRANSITION_INVALID
    assert adopted_of(policy) is None

    adopted = put_policy(
        front_end, policy, logged_in(adopter_making("go_live")), adopted=1
    )

    assert adopted.status_code == 200, adopted.content
    assert adopted_of(policy) == 1
