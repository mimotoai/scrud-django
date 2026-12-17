"""The domain form of a WorkflowPolicy (#70): ``domain`` (type IRIs and
family prefixes) in place of ``resource_type``, its states in revisions as
the revisioned form's are, and any number of them per type and context."""

import json

import pytest
from django.utils.http import quote_etag

from scrud_django import families as public
from scrud_django.core.policy_revisions import revisions_of
from scrud_django.models import Resource
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    default_workflow_policy_for,
    domain_entries,
    is_domain_form,
    workflow_policies_for,
)

from .fixtures import isolate_code_families
from .front_ends import api_url
from .test_policy_revisions import REFUSING_STATES, admin, assert_invalid, created

TODO = "tests://ToDo"
PREFIX = "https://policy-domain.test/types/"
URN = "urn:scrud:workflow:checklists:simple"


@pytest.fixture(autouse=True)
def families(monkeypatch, front_end):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    api_url(front_end, "todos-list")  # the test types' routes, registered
    return front_end


def domain_body(**fields):
    body = {
        "rbac_context": "checklists",
        "urn": URN,
        "name": "Simple",
        "domain": [PREFIX, TODO],
    }
    body.update(fields)
    return {k: v for k, v in body.items() if v is not None}


def post(front_end, body, client=None):
    return (client or admin()).post(
        api_url(front_end, "workflow-policies-list"),
        json.dumps(body),
        content_type="application/json",
    )


def put(front_end, policy, body, client=None):
    return (client or admin()).put(
        api_url(front_end, "workflow-policies-detail", args=[policy.pk]),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(policy.etag),
    )


@pytest.mark.django_db
def test_the_form_is_a_mapping_with_a_domain():
    assert is_domain_form({"domain": [TODO]})
    assert not is_domain_form({"name": "x"})
    assert not is_domain_form([TODO])
    assert domain_entries({"domain": [PREFIX, TODO]}) == (PREFIX, TODO)


@pytest.mark.django_db
def test_domain_policy_created(front_end):
    client = admin()
    policy = created(post(front_end, domain_body(), client))
    assert policy.content["domain"] == [PREFIX, TODO]
    assert policy.urn == URN

    drafted = client.post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps(
            {
                "policy": str(policy.pk),
                "rbac_context": "checklists",
                "revision": 1,
                **REFUSING_STATES,
            }
        ),
        content_type="application/json",
    )
    assert drafted.status_code == 201, drafted.content
    assert len(revisions_of(policy.pk, "default")) == 1

    stored = Resource.objects.get(pk=policy.pk)
    response = put(front_end, stored, dict(stored.content, adopted=1), client)
    assert response.status_code == 200, response.content
    assert Resource.objects.get(pk=policy.pk).content["adopted"] == 1


def refused_body(fields):
    body = domain_body()
    for name, value in fields.items():
        if value is None:
            del body[name]
        else:
            body[name] = value
    return body


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields, fragment",
    [
        ({"resource_type": TODO}, "resource_type"),
        (
            {"initial_states": {"a": "true"}, "states": {}, "transitions": {}},
            "initial_states",
        ),
        ({"restrict_update": ["a"]}, "restrict_update"),
        ({"domain": ["tests://Unknown"]}, "tests://Unknown"),
        ({"name": None}, "name"),
        ({"name": ""}, "name"),
    ],
)
def test_domain_policy_refused(front_end, fields, fragment):
    assert_invalid(post(front_end, refused_body(fields)), fragment)


@pytest.mark.django_db
@pytest.mark.parametrize("domain", [[], "nope", [PREFIX, 3], [PREFIX, PREFIX], [""]])
def test_malformed_domain_is_400(front_end, domain):
    # Most by the schema (json-invalid), the rest by the policy's checks.
    response = post(front_end, domain_body(domain=domain))
    assert response.status_code == 400, response.content


@pytest.mark.django_db
def test_two_domain_policies_share_type_and_context(front_end):
    client = admin()
    created(post(front_end, domain_body(), client))
    other = domain_body(urn="urn:scrud:workflow:checklists:other", name="Other")
    created(post(front_end, other, client))
    assert Resource.objects.filter(content__domain__isnull=False).count() == 2


@pytest.mark.django_db
def test_domain_policy_not_found_by_type_lookup(front_end):
    created(post(front_end, domain_body(), admin()))
    ((context, policy),) = workflow_policies_for(TODO, ["checklists"])
    assert context == "checklists"
    # The settings default, not the domain policy.
    assert policy is default_workflow_policy_for(TODO)


@pytest.mark.django_db
def test_domain_policy_rbac_context_fixed(front_end):
    client = admin()
    policy = created(post(front_end, domain_body(), client))
    response = put(
        front_end, policy, dict(policy.content, rbac_context="other"), client
    )
    assert_invalid(response, "rbac_context")


@pytest.mark.django_db
def test_a_put_keeps_the_domain_form_valid(front_end):
    client = admin()
    policy = created(post(front_end, domain_body(), client))
    response = put(front_end, policy, dict(policy.content, domain=["nope://x"]), client)
    assert_invalid(response, "nope://x")
    response = put(front_end, policy, dict(policy.content, domain=[TODO]), client)
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_system_checks_accept_a_stored_domain_policy(front_end):
    from scrud_django import checks as scrud_checks

    client = admin()
    first = created(post(front_end, domain_body(), client))
    created(
        post(
            front_end,
            domain_body(urn="urn:scrud:workflow:checklists:other", name="Other"),
            client,
        )
    )
    assert (
        scrud_checks.check_stored_workflow_policies(None, databases=["default"]) == []
    )

    # A domain policy adopting a revision it lacks is still E021.
    Resource.objects.filter(pk=first.pk).update(content=dict(first.content, adopted=3))
    found = scrud_checks.check_stored_workflow_policies(None, databases=["default"])
    assert [m.id for m in found] == ["scrud_django.E021"]
    assert str(first.pk) in found[0].msg
