"""The requester's flows (#70): the domain policies their roles' (and the
settings defaults') ``scrud_workflow`` grants name, read from the unmerged
grants; the roles and contexts naming a policy; ``scrud_django.W023``; and
the refused delete of a policy roles name."""

import json
from uuid import uuid4

import pytest
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings
from django.utils.timezone import now
from scoped_rbac import access
from scoped_rbac.models import Role, RoleAssignment
from scoped_rbac.policy import Decision

from scrud_django import checks as scrud_checks
from scrud_django.core.flows import (
    ALL_CONTEXTS,
    FlowGrantSet,
    contexts_using,
    flow_for_reference,
    requester_flows,
    roles_naming,
)
from scrud_django.models import Resource
from scrud_django.registration import ResourceRegistration

from .factories import UserFactory
from .fixtures import user_with
from .front_ends import api_url
from .test_flow_references import PERMISSIVE_POLICY, PREFIX, TODO, URN, a_domain_policy
from .test_policy_revisions import POLICY_IN_USE, admin, assert_conflict, delete

TYPE = f"{PREFIX}acme/mr-checklist"
PUT = "http.PUT"


def flow_condition(policy=URN, transitions=("finish",)):
    return {
        "condition": {
            "operator": "scrud_workflow",
            "policy": policy,
            "authorized_transitions": list(transitions),
        }
    }


def flow_grant(policy=URN, transitions=("finish",), type_key=TYPE, action=PUT):
    """A role definition (keyed by action) granting the flow on a type."""
    return {action: {type_key: flow_condition(policy, transitions)}}


def default_grant(context):
    """A settings default (keyed by context) granting the flow on `TYPE`
    there: a default's conditions on a type are listed."""
    return {context: {PUT: [{TYPE: flow_condition()}]}}


def a_request(user, method="put"):
    request = getattr(RequestFactory(), method)("/")
    request.user = user
    return request


def flows_of(user, contexts=("acme",), type_iri=TYPE, action=PUT):
    return requester_flows(a_request(user), type_iri, list(contexts), action=action)


def pks(grant_sets):
    return [grant_set.flow.pk for grant_set in grant_sets]


@pytest.mark.django_db
def test_assignment_grant_is_a_flow():
    policy = a_domain_policy()
    user = user_with((flow_grant(), "acme"))

    found = flows_of(user, ("acme", "other"))

    (grant_set,) = found["acme"]
    assert isinstance(grant_set, FlowGrantSet)
    assert grant_set.flow.pk == policy.pk
    assert grant_set.flow.urn == URN
    assert grant_set.flow.revision == 1
    assert grant_set.references == frozenset({URN})
    assert found["other"] == ()


@pytest.mark.django_db
def test_type_outside_the_domain_or_other_action_has_no_flow():
    a_domain_policy()
    user = user_with((flow_grant(type_key="tests://Other"), "acme"))
    assert flows_of(user, type_iri="tests://Other") == {"acme": ()}
    user = user_with((flow_grant(), "acme"))
    assert flows_of(user, action="http.POST") == {"acme": ()}
    assert flows_of(user, type_iri=TODO) == {"acme": ()}


@pytest.mark.django_db
def test_unresolvable_or_unadopted_references_are_no_flow(front_end):
    api_url(front_end, "todos-list")
    a_domain_policy(urn="urn:scrud:workflow:checklists:unadopted", adopt=False)
    type_bound = ResourceRegistration.register(
        dict(PERMISSIVE_POLICY, rbac_context="checklists"), "workflow-policies"
    )
    for reference in (
        "urn:scrud:workflow:checklists:nope",
        "urn:scrud:workflow:checklists:unadopted",
        type_bound.urn,
        "not a reference",
        7,
    ):
        user = user_with((flow_grant(policy=reference, type_key=TODO), "acme"))
        assert flows_of(user, type_iri=TODO) == {"acme": ()}, reference


@pytest.mark.django_db
def test_plain_grant_beside_flow_grant_keeps_the_flow():
    policy = a_domain_policy()
    user = user_with((flow_grant(), "acme"), ({PUT: [TYPE]}, "acme"))
    # The merged policy lost the condition: the plain grant allows outright.
    merged = access.policy_for(a_request(user))
    assert "scrud_workflow" not in json.dumps(merged.to_json())
    assert merged.evaluate((PUT, TYPE), "acme") is Decision.ALLOWED

    assert pks(flows_of(user)["acme"]) == [policy.pk]


@pytest.mark.django_db
def test_star_keys_match():
    policy = a_domain_policy()
    for grant in (
        flow_grant(action="*"),
        flow_grant(type_key="*"),
        flow_grant(action="*", type_key="*"),
        # A condition on the role itself applies to every action and type.
        flow_condition(),
    ):
        user = user_with((grant, "acme"))
        assert pks(flows_of(user)["acme"]) == [policy.pk], grant


@pytest.mark.django_db
def test_settings_default_flow_applies_everywhere():
    policy = a_domain_policy()
    defaults = dict(settings.SCOPED_RBAC, POLICY_FOR_AUTHENTICATED=default_grant("*"))
    with override_settings(SCOPED_RBAC=defaults):
        found = flows_of(UserFactory(), ("acme", "beta", ""))
        assert {context: pks(sets) for context, sets in found.items()} == {
            "acme": [policy.pk],
            "beta": [policy.pk],
            "": [policy.pk],
        }
        # An anonymous requester has the unauthenticated default only.
        assert flows_of(AnonymousUser()) == {"acme": ()}


@pytest.mark.django_db
def test_settings_defaults_by_kind_of_user():
    policy = a_domain_policy()
    defaults = dict(
        settings.SCOPED_RBAC,
        POLICY_FOR_STAFF=default_grant("acme"),
        POLICY_FOR_UNAUTHENTICATED=default_grant("beta"),
    )
    with override_settings(SCOPED_RBAC=defaults):
        staff = UserFactory(is_staff=True)
        assert pks(flows_of(staff)["acme"]) == [policy.pk]
        assert flows_of(staff, ("beta",)) == {"beta": ()}
        assert flows_of(UserFactory()) == {"acme": ()}
        anonymous = AnonymousUser()
        assert pks(flows_of(anonymous, ("beta",))["beta"]) == [policy.pk]
        assert flows_of(anonymous) == {"acme": ()}


@pytest.mark.django_db
def test_superuser_has_no_flows():
    a_domain_policy()
    user = user_with((flow_grant(), "acme"))
    user.is_superuser = True
    user.save()
    assert flows_of(user, ("acme", "beta")) == {"acme": (), "beta": ()}


@pytest.mark.django_db
def test_invalid_role_definition_contributes_no_flow():
    """Review Focus 2: a role whose definition fails scoped-rbac's
    ``checked_policy`` grants nothing, so it names no flow."""
    a_domain_policy()
    definition = flow_grant()
    definition["http.GET"] = {TYPE: {"condition": "this ( is not CEL"}}
    user = user_with((definition, "acme"))
    assert access.policy_for(a_request(user)).to_json() == {}

    assert flows_of(user) == {"acme": ()}
    assert roles_naming(Resource.objects.get(urn=URN)) == []


@pytest.mark.django_db
def test_same_policy_two_references_is_one_flow(front_end):
    """Review Focus 3: one policy named by URN in one role and by relative
    URI in another is one flow."""
    policy = a_domain_policy()
    uri = api_url(front_end, "workflow-policies-detail", args=[policy.pk])
    user = user_with((flow_grant(), "acme"), (flow_grant(policy=uri), "acme"))

    (grant_set,) = flows_of(user)["acme"]

    assert grant_set.flow.pk == policy.pk
    assert grant_set.references == frozenset({URN, uri})
    request = a_request(user)
    assert flow_for_reference(request, uri) == flow_for_reference(request, URN)
    assert flow_for_reference(request, uri).pk == policy.pk


@pytest.mark.django_db
def test_two_flows_in_grant_order():
    first = a_domain_policy()
    second = a_domain_policy(urn="urn:scrud:workflow:checklists:second")
    user = user_with((flow_grant(policy=second.urn), "acme"), (flow_grant(), "acme"))
    assert pks(flows_of(user)["acme"]) == [second.pk, first.pk]


@pytest.mark.django_db
def test_flows_are_cached_per_request():
    a_domain_policy()
    user = user_with((flow_grant(), "acme"))
    request = a_request(user)
    found = requester_flows(request, TYPE, ["acme"], action=PUT)
    RoleAssignment.objects.filter(user=user).delete()
    assert requester_flows(request, TYPE, ["acme"], action=PUT) is found
    assert flows_of(user) == {"acme": ()}  # a new request reads again


@pytest.mark.django_db
def test_flow_for_reference():
    policy = a_domain_policy()
    request = a_request(UserFactory())
    assert flow_for_reference(request, URN).pk == policy.pk
    assert flow_for_reference(request, "urn:scrud:workflow:checklists:no") is None
    assert flow_for_reference(request, None) is None


@pytest.mark.django_db
def test_roles_naming(front_end):
    policy = a_domain_policy()
    other = a_domain_policy(urn="urn:scrud:workflow:checklists:other")
    uri = api_url(front_end, "workflow-policies-detail", args=[policy.pk])
    by_urn = a_role(flow_grant())
    by_uri = a_role(flow_grant(policy=uri, type_key="*"))
    a_role(flow_grant(policy=other.urn))
    a_role({PUT: [TYPE]})
    # Text that mentions the URN outside a scrud_workflow grant names nothing.
    a_role({PUT: {TYPE: {"condition": f"'{URN}' == 'x'"}}})

    assert roles_naming(policy) == [by_urn, by_uri]


@pytest.mark.django_db
def test_contexts_using():
    policy = a_domain_policy()
    role = a_role(flow_grant())
    assign(role, "acme")
    assign(role, "beta")
    assign(a_role({PUT: [TYPE]}), "gamma")
    assert contexts_using(policy) == frozenset({"acme", "beta"})

    defaults = dict(settings.SCOPED_RBAC, POLICY_FOR_STAFF=default_grant("acme"))
    with override_settings(SCOPED_RBAC=defaults):
        assert contexts_using(policy) is ALL_CONTEXTS
    assert (
        contexts_using(a_domain_policy(urn="urn:scrud:workflow:checklists:unused"))
        == frozenset()
    )


def a_role(definition):
    role = Role(definition=definition, etag=uuid4().hex, modified_at=now())
    role.save()
    return role


def assign(role, context):
    RoleAssignment(
        user=UserFactory(),
        role=role,
        rbac_context=context,
        etag=uuid4().hex,
        modified_at=now(),
    ).save()


def w023():
    found = scrud_checks.check_role_workflow_references(None, databases=["default"])
    assert {warning.id for warning in found} <= {"scrud_django.W023"}, found
    return found


@pytest.mark.django_db
def test_w023_reports_bad_references(front_end):
    api_url(front_end, "todos-list")
    a_domain_policy()
    type_bound = ResourceRegistration.register(
        dict(PERMISSIVE_POLICY, rbac_context="checklists"), "workflow-policies"
    )
    good = a_role(flow_grant())
    assert w023() == []

    malformed = a_role(flow_grant(policy="not-a-urn"))
    dangling = a_role(flow_grant(policy="urn:scrud:workflow:checklists:nope"))
    bound = a_role(flow_grant(policy=type_bound.urn, type_key=TODO))
    outside = a_role(flow_grant(type_key="tests://Other"))

    found = w023()

    messages = {warning.msg for warning in found}
    assert len(found) == 4, messages
    for role, words in (
        (malformed, "not a workflow URN"),
        (dangling, "names no WorkflowPolicy"),
        (bound, "not in the domain form"),
        (outside, "does not cover"),
    ):
        (message,) = [m for m in messages if f"Role {role.pk} " in m]
        assert words in message, message
    assert not any(f"Role {good.pk} " in m for m in messages)
    assert scrud_checks.check_role_workflow_references(None) == []


@pytest.mark.django_db
def test_w023_reports_a_null_policy(front_end):
    """Final review Minor 1 (Ruling F-b): ``"policy": null`` names a policy
    (the key is there), so the grant allows nothing, and W023 says so."""
    api_url(front_end, "todos-list")
    a_domain_policy()
    nulled = a_role(flow_grant(policy=None))
    (warning,) = w023()
    assert f"Role {nulled.pk} " in warning.msg
    assert "None" in warning.msg
    assert "not a workflow URN" in warning.msg
    # A grant without the key names no policy: nothing to report.
    a_role(
        {
            PUT: {
                TYPE: {
                    "condition": {
                        "operator": "scrud_workflow",
                        "authorized_transitions": ["finish"],
                    }
                }
            }
        }
    )
    assert len(w023()) == 1


@pytest.mark.django_db
def test_w023_is_registered():
    from django.core import checks

    registered = checks.registry.registry.get_checks(include_deployment_checks=True)
    assert scrud_checks.check_role_workflow_references in registered


@pytest.mark.django_db
def test_delete_of_named_policy_is_409(front_end):
    policy = a_domain_policy()
    role = a_role(flow_grant())
    client = admin()
    url = api_url(front_end, "workflow-policies-detail", args=[policy.pk])

    body = assert_conflict(delete(client, url, policy), POLICY_IN_USE, f"[{role.pk}]")

    assert "role" in body["detail"]
    assert Resource.objects.filter(pk=policy.pk).exists()
    role.delete()
    # Then the revisions refuse it, as before.
    assert_conflict(delete(client, url, policy), POLICY_IN_USE, "1 revision")


@pytest.mark.django_db
def test_w023_reports_a_database_error(monkeypatch):
    from django.db import OperationalError

    def refused(*args, **kwargs):
        raise OperationalError("no grant")

    monkeypatch.setattr(Role.objects, "filter", refused)
    (warning,) = scrud_checks.check_role_workflow_references(
        None, databases=["default"]
    )
    assert warning.id == "scrud_django.W007"
    assert "scrud_django.W023" in warning.msg
