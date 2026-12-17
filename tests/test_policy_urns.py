"""The URN of a WorkflowPolicy (#70): a ``urn`` field of its content,
mirrored into the unique ``Resource.urn`` column, generated when a created
policy has none, never changed or dropped by a PUT, a duplicate refused
(409), and given to the policies stored before it existed."""

import re

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils.http import quote_etag
from django.utils.timezone import now

from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .front_ends import api_url
from .steps import PlainClient

TODO = "tests://ToDo"
WORKFLOW_POLICY = "http://api.openteams.com/json-ld/WorkflowPolicy"
POLICY = {
    "resource_type": TODO,
    "initial_states": {"any": "true"},
    "states": {},
    "transitions": {},
}
GENERATED = re.compile(r"^urn:scrud:workflow:uuid:[0-9a-f-]{36}$")
JSON_INVALID = "https://api.openteams.com/http-problem/json-invalid"
TAKEN = "https://api.openteams.com/http-problem/resource-urn-taken"
INVALID = "https://api.openteams.com/http-problem/workflow-policy-invalid"


def admin_client():
    # The plain test client, so that the ninja half runs without DRF.
    client = PlainClient()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    return client


def post(front_end, **fields):
    return admin_client().post(
        api_url(front_end, "workflow-policies-list"),
        dict(POLICY, **fields),
        format="json",
    )


def put(front_end, stored, body):
    return admin_client().put(
        api_url(front_end, "workflow-policies-detail", args=[stored.pk]),
        body,
        format="json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def created(front_end, **fields):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    response = post(front_end, **fields)
    assert response.status_code == 201, response.content
    return Resource.objects.get(pk=_pk(response))


def _pk(response):
    return int(response["Location"].rstrip("/").rsplit("/", 1)[1])


@pytest.mark.django_db
def test_post_without_urn_generates_one(front_end):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    response = post(front_end)
    assert response.status_code == 201, response.content
    urn = response.json()["urn"]
    assert GENERATED.match(urn), urn
    assert Resource.objects.get(pk=_pk(response)).urn == urn


@pytest.mark.django_db
def test_post_with_urn_keeps_it(front_end):
    urn = "urn:scrud:workflow:checklists:review-and-approve"
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    response = post(front_end, urn=urn)
    assert response.status_code == 201, response.content
    assert response.json()["urn"] == urn
    stored = Resource.objects.get(pk=_pk(response))
    assert stored.urn == urn
    assert stored.content["urn"] == urn


@pytest.mark.django_db
def test_duplicate_urn_is_409(front_end):
    urn = "urn:scrud:workflow:checklists:review-and-approve"
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    assert post(front_end, urn=urn).status_code == 201
    response = post(front_end, urn=urn, rbac_context="other")
    assert response.status_code == 409, response.content
    assert response.json()["type"] == TAKEN
    assert Resource.objects.filter(urn=urn).count() == 1


@pytest.mark.django_db
def test_a_racing_duplicate_urn_is_409(front_end, monkeypatch):
    from scrud_django.core import workflow

    urn = "urn:scrud:workflow:checklists:review-and-approve"
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    assert post(front_end, urn=urn).status_code == 201
    # As if a concurrent write committed after this one's check.
    monkeypatch.setattr(workflow, "check_urn_free", lambda body, pk: None)
    response = post(front_end, urn=urn, rbac_context="other")
    assert response.status_code == 409, response.content
    assert response.json()["type"] == TAKEN
    assert Resource.objects.filter(urn=urn).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "urn",
    [
        "urn:scrud:action:a:b",
        "urn:scrud:workflow::b",
        "urn:scrud:workflow:a:",
        "URN:scrud:workflow:a:b",
        "urn:scrud:workflow:a:b c",
        7,
    ],
)
def test_malformed_urn_is_400(front_end, urn):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    response = post(front_end, urn=urn)
    assert response.status_code == 400, response.content
    # A urn that is no string fails the schema's type, before the policy's checks.
    assert response.json()["type"] == (JSON_INVALID if urn == 7 else INVALID)
    assert not Resource.objects.filter(resource_type__type_uri=WORKFLOW_POLICY).exists()


@pytest.mark.django_db
def test_put_changing_urn_is_400(front_end):
    stored = created(front_end)
    urn = stored.urn
    response = put(front_end, stored, dict(POLICY, urn="urn:scrud:workflow:a:b"))
    assert response.status_code == 400, response.content
    assert response.json()["type"] == INVALID
    same = put(front_end, stored, dict(POLICY, urn=urn, name="renamed"))
    assert same.status_code == 200, same.content
    assert Resource.objects.get(pk=stored.pk).urn == urn


@pytest.mark.django_db
def test_other_type_urn_is_ordinary_content(front_end):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    stored = ResourceRegistration.register(
        {"name": "n", "urn": "urn:scrud:workflow:a:b"}, "partner-profiles"
    )
    stored.refresh_from_db()
    assert stored.urn is None
    assert stored.content["urn"] == "urn:scrud:workflow:a:b"


@pytest.mark.django_db(transaction=True)
def test_migration_fills_existing_policies():
    executor = MigrationExecutor(connection)
    executor.migrate([("scrud_django", "0010_resource_base_manager")])
    apps = executor.loader.project_state(
        [("scrud_django", "0010_resource_base_manager")]
    ).apps
    ResourceType = apps.get_model("scrud_django", "ResourceType")
    HistoricResource = apps.get_model("scrud_django", "Resource")
    kind = ResourceType.objects.create(
        type_uri=WORKFLOW_POLICY, slug="workflow-policies", etag="e", modified_at=now()
    )
    policy = HistoricResource.objects.create(
        resource_type=kind, content=dict(POLICY), etag="e", modified_at=now()
    )
    executor = MigrationExecutor(connection)
    executor.migrate([("scrud_django", "0011_resource_urn")])
    try:
        stored = Resource.objects.get(pk=policy.pk)
        assert GENERATED.match(stored.urn), stored.urn
        assert stored.content["urn"] == stored.urn
        assert stored.content["resource_type"] == TODO
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.django_db
def test_put_without_urn_keeps_the_stored_one(front_end):
    stored = created(front_end)
    response = put(front_end, stored, dict(POLICY, name="renamed"))
    assert response.status_code == 200, response.content
    assert response.json()["urn"] == stored.urn
    again = Resource.objects.get(pk=stored.pk)
    assert again.urn == stored.urn
    assert again.content["urn"] == stored.urn


@pytest.mark.django_db
def test_a_name_may_hold_colons(front_end):
    urn = "urn:scrud:workflow:checklists:review:and:approve"
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    response = post(front_end, urn=urn)
    assert response.status_code == 201, response.content
    stored = Resource.objects.get(pk=_pk(response))
    assert stored.urn == urn
    # A PUT that echoes it is accepted as it is.
    assert put(front_end, stored, dict(POLICY, urn=urn)).status_code == 200


@pytest.mark.django_db
def test_a_urn_is_at_most_255_characters(front_end):
    prefix = "urn:scrud:workflow:a:"
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    assert post(front_end, urn=prefix + "x" * (255 - len(prefix))).status_code == 201
    response = post(
        front_end, urn=prefix + "y" * (256 - len(prefix)), rbac_context="other"
    )
    assert response.status_code == 400, response.content
    assert response.json()["type"] == INVALID


@pytest.mark.django_db
def test_urns_differing_only_by_case_are_two(front_end):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    workflow_policy_resource_type()
    first = post(front_end, urn="urn:scrud:workflow:a:Review")
    second = post(front_end, urn="urn:scrud:workflow:a:review", rbac_context="other")
    assert (first.status_code, second.status_code) == (201, 201), second.content
    assert Resource.objects.filter(urn="urn:scrud:workflow:a:review").count() == 1
    assert Resource.objects.filter(urn="urn:scrud:workflow:a:Review").count() == 1


def test_the_migrations_frozen_grammar_is_the_live_one():
    import importlib

    from scrud_django.core import urns

    migration = importlib.import_module("scrud_django.migrations.0011_resource_urn")
    assert migration.WORKFLOW_URN_PATTERN == urns.WORKFLOW_URN_PATTERN
    assert migration.MAX_URN_LENGTH == urns.MAX_URN_LENGTH
