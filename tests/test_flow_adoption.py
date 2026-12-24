"""Adopting a revision of a domain-form ``WorkflowPolicy`` (#70, spec §5):
the stranded-instance check runs over every context a role assignment
brings the policy into (every context when a settings default, or a role
assigned in ``"*"``, names it), for the instances of every type in its
domain at the time of the PUT (a family entry's current types); and the
property warning, ``scrud_django.W022``, with its log line on an adoption.

Each test runs on both front ends: a code family (`PREFIX`) whose types are
stored with their definitions, and a domain policy over it stored in
"flows", whose revisions an administrator drafts and adopts through the
API; the roles naming it are assigned in "acme"."""

import json
import logging
from uuid import uuid4

import pytest
from django.conf import settings
from django.test import override_settings
from django.utils.http import quote_etag
from django.utils.timezone import now

from scrud_django import checks as scrud_checks
from scrud_django import families as public
from scrud_django.core.adoption import domain_types
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import WORKFLOW_POLICY_REVISION_SLUG

from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url
from .test_policy_adoption import admin
from .test_policy_adoption_own_models import registry  # noqa: F401

PREFIX = "https://flow-adoption.test/types/"
A = PREFIX + "A"
A_SLUG = "flow-adoption-a"
B = PREFIX + "B"
B_SLUG = "flow-adoption-b"
URN = "urn:scrud:workflow:flow-adoption:simple"
STRANDED = "https://api.openteams.com/http-problem/workflow-policy-revision-stranded"

# A closed schema reading ``step`` (as the revisions do), and one without it.
STEP_SCHEMA = {
    "type": "object",
    "properties": {"step": {"type": "string"}},
    "additionalProperties": False,
}
STAGE_SCHEMA = {
    "type": "object",
    "properties": {"stage": {"type": "string"}},
    "additionalProperties": False,
}
CONTEXT = {"@context": {"step": "https://flow-adoption.test/terms/step"}}

# Revision 1: ``filling --finish--> done``.
REVISION_1 = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"done": 'step == "done"'},
    "transitions": {"finish": {"from": "filling", "to": "done"}},
}
# Revision 2: ``done`` is gone; ``filling --approve--> approved``.
REVISION_2 = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"approved": 'step == "approved"'},
    "transitions": {"approve": {"from": "filling", "to": "approved"}},
}


@pytest.fixture(autouse=True)
def families(monkeypatch, front_end):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    return front_end


def a_type(type_uri=A, slug=A_SLUG, schema=STEP_SCHEMA):
    return store_defined_type(type_uri, slug, schema, CONTEXT)


def a_flow(front_end, *revisions, domain=(PREFIX,)):
    """A domain policy in "flows" over `domain`, adopting nothing, with each
    of `revisions` drafted for it through the API, numbered from 1."""
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {"rbac_context": "flows", "urn": URN, "name": "Simple", "domain": list(domain)},
        "workflow-policies",
    )
    client = admin()
    for number, fields in enumerate(revisions, start=1):
        response = client.post(
            api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
            json.dumps(
                {
                    "policy": str(policy.pk),
                    "rbac_context": "flows",
                    "revision": number,
                    **fields,
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 201, response.content
    return policy


def adopting(front_end, policy, number):
    """An administrator's PUT of `policy` as stored, adopting `number`."""
    stored = Resource.objects.get(pk=policy.pk)
    return admin().put(
        api_url(front_end, "workflow-policies-detail", args=[policy.pk]),
        json.dumps(dict(stored.content, adopted=number)),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def adopted_of(policy):
    return Resource.objects.get(pk=policy.pk).content.get("adopted")


def store(row, context, step):
    return Resource.objects.create(
        resource_type=row,
        content={"rbac_context": context, "step": step},
        etag=uuid4().hex,
        modified_at=now(),
    )


def flow_condition(transitions=("*",)):
    return {
        "condition": {
            "operator": "scrud_workflow",
            "policy": URN,
            "authorized_transitions": list(transitions),
        }
    }


def naming_role(context="acme", type_key=A):
    """A user holding, in `context`, a role whose grant names the flow."""
    return user_with(({"http.PUT": {type_key: flow_condition()}}, context))


def entry(front_end, row, resource, context, *states):
    return {
        "type": row.type_uri,
        "context": context,
        "key": str(resource.pk),
        "href": "http://testserver"
        + api_url(
            front_end,
            "family-detail",
            kwargs={"type_slug": row.slug, "slug": resource.pk},
        ),
        "states": list(states),
    }


@pytest.mark.django_db
def test_domain_types_expands_family_entries():
    a, b = a_type(), a_type(B, B_SLUG)
    other = store_defined_type("https://elsewhere.test/types/C", "fa-c", {}, CONTEXT)
    content = {"domain": [other.type_uri, PREFIX]}
    assert domain_types(content, "default") == [other.type_uri, a.type_uri, b.type_uri]
    assert domain_types({"domain": [A]}, "default") == [A]


@pytest.mark.django_db
def test_adoption_refused_in_assigned_context(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1, REVISION_2)
    assert adopting(front_end, policy, 1).status_code == 200
    naming_role("acme")
    store(row, "acme", "filling")
    lost = store(row, "acme", "done")

    response = adopting(front_end, policy, 2)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["type"] == STRANDED
    assert body["revision"] == 2
    assert body["count"] == 1
    assert body["stranded"] == [entry(front_end, row, lost, "acme")]
    assert body["detail"] == (
        f"Revision 2 of workflow policy 'Simple' ({URN}) leaves 1 resource of "
        f"its domain in context 'acme' in no state or in several: "
        f"{lost.pk} ({A} in 'acme')."
    )
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_unassigned_context_does_not_block(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1, REVISION_2)
    assert adopting(front_end, policy, 1).status_code == 200
    naming_role("acme")
    # A role that names no flow, in gamma: gamma is not checked.
    user_with(({"http.PUT": [A]}, "gamma"))
    store(row, "gamma", "done")

    response = adopting(front_end, policy, 2)

    assert response.status_code == 200, response.content
    assert adopted_of(policy) == 2


@pytest.mark.django_db
def test_no_role_naming_the_flow_checks_nothing(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1)
    store(row, "acme", "lost")

    assert adopting(front_end, policy, 1).status_code == 200


@pytest.mark.django_db
def test_default_naming_flow_checks_every_context(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1, REVISION_2)
    assert adopting(front_end, policy, 1).status_code == 200
    store(row, "acme", "filling")
    lost = store(row, "gamma", "done")
    defaults = dict(
        settings.SCOPED_RBAC,
        POLICY_FOR_AUTHENTICATED={"acme": {"http.PUT": [{A: flow_condition()}]}},
    )

    with override_settings(SCOPED_RBAC=defaults):
        response = adopting(front_end, policy, 2)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["stranded"] == [entry(front_end, row, lost, "gamma")]
    assert "in every context " in body["detail"], body["detail"]
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_role_assigned_everywhere_checks_every_context(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1)
    naming_role("*")
    lost = store(row, "gamma", "lost")

    response = adopting(front_end, policy, 1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(front_end, row, lost, "gamma")]


@pytest.mark.django_db
def test_family_type_added_later_is_checked(front_end):
    a_type()
    policy = a_flow(front_end, REVISION_1, REVISION_2)
    assert adopting(front_end, policy, 1).status_code == 200
    naming_role("acme")
    # A type defined in the family after the policy was written.
    later = a_type(B, B_SLUG)
    lost = store(later, "acme", "done")

    response = adopting(front_end, policy, 2)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(front_end, later, lost, "acme")]


@pytest.mark.django_db
def test_an_instance_in_two_contexts_is_named_once(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1)
    naming_role("acme")
    naming_role("beta")
    lost = Resource.objects.create(
        resource_type=row,
        content={"rbac_context": ["acme", "beta"], "step": "lost"},
        etag=uuid4().hex,
        modified_at=now(),
    )

    response = adopting(front_end, policy, 1)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["count"] == 1
    assert body["stranded"] == [entry(front_end, row, lost, "acme")]


@pytest.mark.django_db
def test_unadopting_a_flow_checks_nothing(front_end):
    row = a_type()
    policy = a_flow(front_end, REVISION_1)
    assert adopting(front_end, policy, 1).status_code == 200
    naming_role("acme")
    store(row, "acme", "lost")

    assert adopting(front_end, policy, None).status_code == 200


# The property warning (spec §2): a domain type whose schema lacks a
# top-level property the adopted revision's state conditions read.


def w022(policy=None):
    found = scrud_checks.check_domain_policy_properties(None, databases=["default"])
    return [message for message in found if message.id == "scrud_django.W022"]


@pytest.mark.django_db
def test_w022_warns_on_missing_property(front_end):
    a_type()
    a_type(B, B_SLUG, STAGE_SCHEMA)
    policy = a_flow(front_end, REVISION_1)
    assert adopting(front_end, policy, 1).status_code == 200

    found = w022()

    assert [message.obj for message in found] == [B, B]
    assert all("'step'" in message.msg for message in found), found
    assert all(URN in message.msg for message in found), found
    assert {message.msg.split("state ")[1].split(" ")[0] for message in found} == {
        "'filling'",
        "'done'",
    }


@pytest.mark.django_db
def test_w022_is_silent_when_present(front_end):
    a_type()
    # A type whose schema may hold other properties is not judged.
    a_type(
        B, B_SLUG, {"type": "object", "properties": {}, "additionalProperties": True}
    )
    policy = a_flow(front_end, REVISION_1)
    assert adopting(front_end, policy, 1).status_code == 200

    assert w022() == []


@pytest.mark.django_db
def test_w022_is_silent_for_a_policy_adopting_nothing(front_end):
    a_type(B, B_SLUG, STAGE_SCHEMA)
    a_flow(front_end, REVISION_1)

    assert w022() == []


@pytest.mark.django_db
def test_w022_is_registered():
    from django.core import checks

    assert (
        scrud_checks.check_domain_policy_properties
        in checks.registry.registry.get_checks(include_deployment_checks=True)
    )


@pytest.mark.django_db
def test_adoption_logs_the_missing_property(front_end, caplog):
    a_type(B, B_SLUG, STAGE_SCHEMA)
    policy = a_flow(front_end, REVISION_1)

    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        assert adopting(front_end, policy, 1).status_code == 200

    logged = [
        record.getMessage()
        for record in caplog.records
        if record.name == "scrud_django.workflow" and record.levelno == logging.WARNING
    ]
    assert any(B in message and "'step'" in message for message in logged), logged


@pytest.mark.django_db
def test_a_domain_change_logs_the_missing_property(front_end, caplog):
    a_type()
    b = a_type(B, B_SLUG, STAGE_SCHEMA)
    policy = a_flow(front_end, REVISION_1, domain=(A,))
    assert adopting(front_end, policy, 1).status_code == 200
    stored = Resource.objects.get(pk=policy.pk)

    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        response = admin().put(
            api_url(front_end, "workflow-policies-detail", args=[policy.pk]),
            json.dumps(dict(stored.content, domain=[A, b.type_uri])),
            content_type="application/json",
            HTTP_IF_MATCH=quote_etag(stored.etag),
        )
    assert response.status_code == 200, response.content

    logged = [
        r.getMessage() for r in caplog.records if r.name == "scrud_django.workflow"
    ]
    assert any(B in message and "'step'" in message for message in logged), logged


# Transition requirements (#73): their conditions are read by the property
# warning too, and adopting them strands nothing.

SUBMIT = {
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"done": 'step == "done"'},
    "transitions": {"submit": {"from": "filling", "to": "done"}},
}


def requiring(*requirements):
    """`SUBMIT`, its ``submit`` requiring `requirements`."""
    submit = dict(SUBMIT["transitions"]["submit"], requires=list(requirements))
    return dict(SUBMIT, transitions={"submit": submit})


MISSPELLED = requiring(
    {"name": "checked", "if": "chekced == true", "message": "Check it."},
    {"if": 'step == "done" && sined', "message": "Sign it."},
)


@pytest.mark.django_db
def test_adopting_requirements_strands_nothing(front_end):
    row = a_type()
    requirement = {"if": 'step == "done"', "message": "Finish it."}
    policy = a_flow(front_end, SUBMIT, requiring(requirement))
    assert adopting(front_end, policy, 1).status_code == 200
    naming_role("acme")
    store(row, "acme", "filling")

    response = adopting(front_end, policy, 2)

    assert response.status_code == 200, response.content
    assert adopted_of(policy) == 2


@pytest.mark.django_db
def test_w022_warns_on_a_requirement_reading_a_missing_property(front_end):
    a_type()
    policy = a_flow(front_end, MISSPELLED)
    assert adopting(front_end, policy, 1).status_code == 200

    found = w022()

    assert [message.obj for message in found] == [A, A]
    assert [message.msg.split(" of revision ")[0] for message in found] == [
        "The condition of requirement 'checked' of transition 'submit'",
        "The condition of requirement 2 of transition 'submit'",
    ]
    assert "reads 'chekced'" in found[0].msg
    assert "reads 'sined'" in found[1].msg
    assert all(URN in message.msg for message in found), found


@pytest.mark.django_db
def test_adoption_logs_a_requirement_reading_a_missing_property(front_end, caplog):
    a_type()
    policy = a_flow(front_end, MISSPELLED)

    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        assert adopting(front_end, policy, 1).status_code == 200

    logged = [
        record.getMessage()
        for record in caplog.records
        if record.name == "scrud_django.workflow" and record.levelno == logging.WARNING
    ]
    assert any(
        "the condition of requirement 'checked' of transition 'submit' reads 'chekced'"
        in message
        and A in message
        for message in logged
    ), logged


# An app's own model governed under a domain type (``tests.Article``,
# governed as ``tests://Article``) is checked as #62 checks it, in the
# contexts the policy is used in.

ARTICLE_REVISION = {
    "initial_states": {"draft": 'state == "draft"'},
    "states": {"published": 'state == "published"'},
    "transitions": {"publish": {"from": "draft", "to": "published"}},
}


@pytest.mark.django_db
@pytest.mark.parametrize("everywhere", [False, True])
def test_a_governed_row_is_stranded_with_its_context(front_end, registry, everywhere):
    from .test_policy_adoption_own_models import article
    from .workflow_defaults import ARTICLE

    policy = a_flow(front_end, ARTICLE_REVISION, domain=(ARTICLE,))
    if everywhere:
        naming_role("*", type_key=ARTICLE)
    else:
        naming_role("org", type_key=ARTICLE)
    article("draft", "org")
    lost = article("lost", "elsewhere" if everywhere else "org")
    article("lost", "unnamed")  # only every context reaches it

    response = adopting(front_end, policy, 1)

    assert response.status_code == 409, response.content
    body = response.json()
    stranded = {
        "type": ARTICLE,
        "context": "elsewhere" if everywhere else "org",
        "model": "tests.Article",
        "key": str(lost.pk),
        "href": None,
        "states": [],
    }
    assert body["stranded"][0] == stranded
    assert body["count"] == (2 if everywhere else 1)
