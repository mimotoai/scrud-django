"""Resolving a grant's policy reference (#70): a URN or a relative URI of a
WorkflowPolicy detail route (any API, any version) to the stored policy, and
the flow of a domain policy with an adopted revision."""

import pytest

from scrud_django.core.flows import Flow, covers, flow_of, resolve_reference
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WorkflowPolicy,
)

from .front_ends import api_url
from .versioned_fixtures import VERSIONED

TODO = "tests://ToDo"
PREFIX = "https://flows.test/types/"
URN = "urn:scrud:workflow:checklists:review"
PERMISSIVE_POLICY = {
    "resource_type": TODO,
    "initial_states": {"any": "true"},
    "states": {},
    "transitions": {},
}
STATES = {
    "initial_states": {"draft": "true"},
    "states": {"done": "true"},
    "transitions": {"finish": {"from": "draft", "to": "done"}},
}


def a_domain_policy(urn=URN, adopt=True, **content):
    workflow_policy_resource_type()
    body = {
        "rbac_context": "checklists",
        "urn": urn,
        "name": "Review",
        "domain": [PREFIX, TODO],
        "last_revision": 1,
        "adopted": 1 if adopt else None,
    }
    body.update(content)
    policy = ResourceRegistration.register(body, "workflow-policies")
    ResourceRegistration.register(
        {"policy": str(policy.pk), "rbac_context": "checklists", "revision": 1}
        | STATES,
        WORKFLOW_POLICY_REVISION_SLUG,
    )
    return policy


@pytest.mark.django_db
def test_urn_resolves():
    policy = a_domain_policy()
    assert resolve_reference(URN, "default") == policy


@pytest.mark.django_db
def test_relative_uri_resolves(front_end):
    policy = a_domain_policy()
    url = api_url(front_end, "workflow-policies-detail", args=[policy.pk])
    assert resolve_reference(url, "default") == policy
    assert resolve_reference(f"{url}?x=1#frag", "default") == policy


@VERSIONED
@pytest.mark.django_db
def test_relative_uri_of_a_version_resolves():
    policy = a_domain_policy()
    for base in ("/v1/", "/x/v2/"):
        uri = f"{base}workflow-policies/{policy.pk}/"
        assert resolve_reference(uri, "default") == policy, uri
    assert resolve_reference(URN, "default") == policy


@pytest.mark.django_db
def test_unknown_reference_is_none(front_end):
    policy = a_domain_policy()
    todo = ResourceRegistration.register({"title": "x"}, "todos")
    assert resolve_reference("urn:scrud:workflow:checklists:nope", "default") is None
    assert resolve_reference("/not/a/route/", "default") is None
    assert (
        resolve_reference(api_url(front_end, "todos-detail", args=[todo.pk]), "default")
        is None
    )
    assert (
        resolve_reference(
            api_url(front_end, "workflow-policies-detail", args=[policy.pk + 1000]),
            "default",
        )
        is None
    )
    assert resolve_reference(None, "default") is None
    assert resolve_reference("//[x/a/", "default") is None
    assert (
        resolve_reference(f"//host/workflow-policies/{policy.pk}/", "default") is None
    )
    assert resolve_reference(3, "default") is None
    assert resolve_reference("", "default") is None
    # A policy's own pk is no URN.
    assert resolve_reference(str(policy.pk), "default") is None


@pytest.mark.django_db
def test_flow_of_a_domain_policy():
    policy = a_domain_policy()
    flow = flow_of(policy)
    assert isinstance(flow, Flow)
    assert (flow.pk, flow.urn, flow.revision) == (policy.pk, URN, 1)
    assert isinstance(flow.policy, WorkflowPolicy)
    assert "finish" in flow.policy.policy["transitions"]


@pytest.mark.django_db
def test_flow_of_type_bound_policy_is_none(front_end):
    api_url(front_end, "todos-list")
    policy = ResourceRegistration.register(
        dict(PERMISSIVE_POLICY, rbac_context="checklists"), "workflow-policies"
    )
    assert flow_of(policy) is None


@pytest.mark.django_db
def test_flow_of_unadopted_is_none():
    assert flow_of(a_domain_policy(adopt=False)) is None


@pytest.mark.django_db
def test_flow_of_a_domain_policy_without_urn_is_none():
    """Final review Minor 2 (Ruling F-c): a domain policy stored past the API
    without a URN is no flow (fail closed): a flow is named by its URN in
    decisions, moves and action triggers."""
    assert flow_of(a_domain_policy(urn=None)) is None
    unnamed = a_domain_policy(urn="urn:scrud:workflow:checklists:other")
    content = dict(unnamed.content)
    del content["urn"]
    Resource.objects.filter(pk=unnamed.pk).update(content=content, urn=None)
    assert flow_of(Resource.objects.get(pk=unnamed.pk)) is None
    flow = flow_of(a_domain_policy(urn="urn:scrud:workflow:checklists:named"))
    for urn in (None, ""):
        with pytest.raises(ValueError):
            Flow(pk=flow.pk, urn=urn, policy=flow.policy, revision=flow.revision)


@pytest.mark.django_db
def test_stored_policy_reference_carries_the_urn():
    flow = flow_of(a_domain_policy())
    assert flow.policy.reference.urn == URN


def test_covers_type_and_family_prefix():
    content = {"domain": [PREFIX, TODO]}
    assert covers(content, TODO)
    assert covers(content, f"{PREFIX}acme/mr-checklist")
    assert not covers(content, "tests://Other")
    assert not covers(content, f"{TODO}Suffix")
    assert not covers(content, "https://flows.test/other/x")
    assert not covers({"domain": [f"{PREFIX}acme#"]}, f"{PREFIX}acme")
    assert covers({"domain": [f"{PREFIX}acme#"]}, f"{PREFIX}acme#x")
    assert not covers({"resource_type": TODO}, TODO)
