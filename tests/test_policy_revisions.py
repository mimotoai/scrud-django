"""``WorkflowPolicyRevision``, the built-in type of a policy's revisions
(#62), is served as the ``WorkflowPolicy`` type is, on both front ends."""

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client

from scrud_django.workflow import (
    STATE_FIELDS,
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
)

from .front_ends import api_url

REVISION = {
    "policy": "note",
    "revision": 1,
    "initial_states": {"draft": "true"},
    "states": {},
    "transitions": {},
}


def test_the_constants_name_the_type():
    assert (
        WORKFLOW_POLICY_REVISION_TYPE_URI
        == "http://api.openteams.com/json-ld/WorkflowPolicyRevision"
    )
    assert WORKFLOW_POLICY_REVISION_SLUG == "workflow-policy-revisions"
    assert STATE_FIELDS == (
        "initial_states",
        "states",
        "transitions",
        "restrict_update",
    )


@pytest.mark.django_db
def test_revision_routes_are_served(front_end):
    client = Client()
    client.force_login(
        User.objects.create(username="root", is_staff=True, is_superuser=True)
    )
    url = api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list")

    response = client.get(url)

    assert response.status_code == 200, response.content
    assert json.loads(response.content)["content"] == []
    link = response["Link"]
    assert "rel=" in link
    catalog = client.get(api_url(front_end, "services"))
    assert catalog.status_code == 200
    assert WORKFLOW_POLICY_REVISION_TYPE_URI in json.loads(catalog.content)
    schema_url = next(
        part.split(";")[0].strip(" <>")
        for part in link.split(",")
        if "json-schema" in part or "schema" in part
    )
    schema = client.get(schema_url.replace("http://testserver", ""))
    assert schema.status_code == 200, schema_url
