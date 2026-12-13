"""Serving ``action-policies/`` (#63): on both front ends where the outbox is
installed, written under the policy type's own grants, validated by its
hook; and not served by ``api(action_policies=False)``."""

import json
from http import HTTPStatus

import pytest
from safetydance_django.test import *  # noqa: F403, F401

from scrud_django.exceptions import ActionPolicyInvalidError
from scrud_django.outbox.policies import ACTION_POLICY_TYPE_URI

from .fixtures import *  # noqa: F401, F403
from .fixtures import user_with
from .front_ends import api_url, serve_ninja
from .steps import *  # noqa: F403, F401

TODO = "tests://ToDo"
INVALID_TYPE = "https://api.openteams.com/http-problem/action-policy-invalid"
POLICY = {
    "rbac_context": "org",
    "resource_type": TODO,
    "name": "notify assignees",
    "rules": [
        {
            "on": {"enter": "*"},
            "to": "content.assignee",
            "only_if_may_act": True,
            "kind": "email",
            "config": {"subject": "{{ resource.title }}", "body": "{{ href }}"},
        }
    ],
}


def grant(*methods, type_uri=ACTION_POLICY_TYPE_URI):
    return {f"http.{method}": [type_uri] for method in methods}


def policy_admin():
    return user_with((grant("GET", "POST", "PUT", "DELETE"), "org"))


def post(front_end, content):
    When.http.post(
        api_url(front_end, "action-policies-list"),
        data=json.dumps(content),
        content_type="application/json",
    )


@pytest.fixture(autouse=True)
def todo_type(db):
    serve_ninja()


@pytest.mark.django_db
@test_context
def test_post_a_valid_policy_is_201(front_end):
    Given.http.force_login(policy_admin())
    post(front_end, POLICY)
    Then.http.status_code_is(HTTPStatus.CREATED)


@pytest.mark.django_db
@test_context
def test_post_an_invalid_policy_is_400_problem(front_end):
    bad = json.loads(json.dumps(POLICY))
    bad["rules"][0]["to"] = "content.("
    Given.http.force_login(policy_admin())
    post(front_end, bad)
    Then.http.status_code_is(HTTPStatus.BAD_REQUEST)
    body = Http.response.json()
    assert body["type"] == INVALID_TYPE
    assert "rules[0].to" in body["detail"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change, field",
    [
        ({"only_if_may_acts": True}, "only_if_may_acts"),
        ({"on": {"transition": "*"}}, "rules[0].on"),
        ({"on": {"enter": "*", "when": "now"}}, "when"),
    ],
)
@test_context
def test_post_an_unknown_rule_key_or_a_transition_star_is_400(front_end, change, field):
    """A misspelt rule key, a key ``on`` does not have, and a transition
    named ``"*"`` are refused with a 400 naming the field, on both front
    ends; nothing is stored."""
    from scrud_django.models import Resource

    bad = json.loads(json.dumps(POLICY))
    bad["rules"][0].update(change)
    Given.http.force_login(policy_admin())
    post(front_end, bad)
    Then.http.status_code_is(HTTPStatus.BAD_REQUEST)
    assert field in Http.response.json()["detail"]
    assert not Resource.objects.filter(
        resource_type__type_uri=ACTION_POLICY_TYPE_URI
    ).exists()


@pytest.mark.django_db
@test_context
def test_put_changing_resource_type_is_400(front_end):
    Given.http.force_login(policy_admin())
    post(front_end, POLICY)
    Then.http.status_code_is(HTTPStatus.CREATED)
    created = Http.response
    location = created["Location"]
    When.http.put(
        location,
        data=json.dumps(dict(POLICY, resource_type="tests://Other")),
        content_type="application/json",
        HTTP_IF_MATCH=created["ETag"] if created.has_header("ETag") else "*",
    )
    Then.http.status_code_is(HTTPStatus.BAD_REQUEST)
    assert Http.response.json()["type"] == INVALID_TYPE


@pytest.mark.django_db
@test_context
def test_writing_needs_a_grant_on_action_policy(front_end):
    governed_only = user_with(
        (grant("GET", "POST", "PUT", "DELETE", type_uri=TODO), "org")
    )
    Given.http.force_login(governed_only)
    post(front_end, POLICY)
    Then.http.status_code_is(HTTPStatus.FORBIDDEN)
    Given.http.force_login(user_with())
    post(front_end, POLICY)
    Then.http.status_code_is(HTTPStatus.FORBIDDEN)


@pytest.mark.django_db
@pytest.mark.urls("tests.no_action_policies_urls")
def test_api_without_action_policies_serves_none(client):
    assert client.get("/off/action-policies/").status_code == HTTPStatus.NOT_FOUND


def test_the_invalid_error_is_the_400_problem():
    assert ActionPolicyInvalidError("x").status_code == HTTPStatus.BAD_REQUEST
