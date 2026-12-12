"""``WorkflowPolicyRevision``, the built-in type of a policy's revisions
(#62): served as the ``WorkflowPolicy`` type is, on both front ends, and
drafted by the rules of `scrud_django.core.policy_revisions` (a stored
policy, its context, valid state fields, the policy's next number, checked
again under the ``WorkflowPolicy`` type lock; never changed)."""

import json
from contextlib import ExitStack
from unittest import mock
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils.http import quote_etag
from django.utils.timezone import now
from reversion.models import Version
from scoped_rbac.models import Role, RoleAssignment

from scrud_django import registration
from scrud_django.core import writes as core_writes
from scrud_django.core.policy_revisions import revisions_of
from scrud_django.core.workflow import validate_policy_write
from scrud_django.exceptions import WorkflowPolicyInvalidError
from scrud_django.models import Resource
from scrud_django.registration import ResourceRegistration
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    lock_workflow_policy_type,
)

from .factories import UserFactory
from .front_ends import api_url, split_links

TODO = "tests://ToDo"
POLICY_INVALID = "https://api.openteams.com/http-problem/workflow-policy-invalid"
UNCHANGEABLE = "a WorkflowPolicyRevision cannot be changed; draft a new revision"
NOT_STARTED = {
    "title": "Buy milk",
    "status": "not started",
    "priority": "medium",
    "assignee": "http://somewhere.example/someone",
}
# Any content is a valid initial state, and stays in it.
PERMISSIVE_POLICY = {
    "resource_type": TODO,
    "initial_states": {"any": "true"},
    "states": {},
    "transitions": {},
}
# The state fields of a revision no content meets: it would refuse every
# write it governed.
REFUSING_STATES = {
    "initial_states": {"never": "false"},
    "states": {},
    "transitions": {},
}


def admin():
    client = Client()
    client.force_login(
        User.objects.create(username="root", is_staff=True, is_superuser=True)
    )
    return client


def a_policy(front_end, **content):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    content = dict(PERMISSIVE_POLICY, **content)
    return ResourceRegistration.register(content, "workflow-policies")


# A field a draft leaves out (`draft_body`).
ABSENT = object()


def draft_body(of, revision, **fields):
    body = {
        "policy": str(of.pk),
        "rbac_context": of.content.get("rbac_context", ""),
        "revision": revision,
        **REFUSING_STATES,
    }
    body.update(fields)
    return {name: value for name, value in body.items() if value is not ABSENT}


def post(client, front_end, body):
    return client.post(
        api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
        json.dumps(body),
        content_type="application/json",
    )


def draft(client, front_end, of, revision, **fields):
    return post(client, front_end, draft_body(of, revision, **fields))


def revision_url(front_end, revision):
    return api_url(
        front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-detail", args=[revision.pk]
    )


def last_revision(policy):
    return Resource.objects.get(pk=policy.pk).content.get("last_revision")


def unvalidated(front_end):
    """A block in which `front_end` saves a revision unvalidated, as if a
    concurrent write committed after its validation."""
    if front_end == "drf":
        from scrud_django.drf.validators import WorkflowValidator

        return mock.patch.object(WorkflowValidator, "validate_revision")
    return mock.patch.object(core_writes, "validate_revision_write")


def locking_with(front_end, lock):
    """A block in which `front_end`'s locked save of a policy or revision
    (`serialized_policy_save`) takes `lock` as the policy type lock."""
    stack = ExitStack()
    stack.enter_context(
        mock.patch.object(core_writes, "lock_workflow_policy_type", lock)
    )
    if front_end == "drf":
        from scrud_django.drf import mixins as view_mixins

        stack.enter_context(
            mock.patch.object(view_mixins, "lock_workflow_policy_type", lock)
        )
    return stack


def assert_invalid(response, *fragments):
    assert response.status_code == 400, response.content
    body = json.loads(response.content)
    assert body["type"] == POLICY_INVALID, body
    for fragment in fragments:
        assert fragment in body["detail"], body
    return body


def created(response):
    assert response.status_code == 201, response.content
    return Resource.objects.get(pk=response["Location"].rstrip("/").split("/")[-1])


@pytest.mark.django_db
def test_revision_routes_are_served(front_end):
    client = admin()
    url = api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list")

    response = client.get(url)

    assert response.status_code == 200, response.content
    assert json.loads(response.content)["content"] == []
    catalog = client.get(api_url(front_end, "services"))
    assert catalog.status_code == 200
    assert WORKFLOW_POLICY_REVISION_TYPE_URI in json.loads(catalog.content)
    (schema_url,) = [
        link[1 : link.index(">")]
        for link in split_links(response["Link"])
        if 'rel="describedby"' in link
    ]
    schema = client.get(schema_url.replace("http://testserver", ""))
    assert schema.status_code == 200, schema_url
    assert json.loads(schema.content)["$id"].endswith(
        f"contents_type={WORKFLOW_POLICY_REVISION_TYPE_URI}"
    ), schema.content


@pytest.mark.django_db
def test_draft_numbers_from_one(front_end):
    policy = a_policy(front_end, rbac_context="acme")
    client = admin()
    versions = Version.objects.get_for_object(policy)
    assert versions.count() == 1  # registered

    first = created(draft(client, front_end, policy, 1))
    second = created(draft(client, front_end, policy, 2))

    assert first.content == draft_body(policy, 1)
    assert second.content["revision"] == 2
    assert last_revision(policy) == 2
    assert revisions_of(policy.pk, "default") == [first, second]
    # Recorded as any write of the policy is: a new ETag and version each.
    stored = Resource.objects.get(pk=policy.pk)
    assert stored.etag != policy.etag
    assert stored.modified_at > policy.modified_at
    assert [
        (version.field_dict["content"].get("last_revision"), version.revision.comment)
        for version in versions.order_by("pk")
    ] == [(None, "Add Resource"), (1, "Change Resource"), (2, "Change Resource")]


@pytest.mark.django_db
@pytest.mark.parametrize("revision", [2, 0, ABSENT])
def test_the_number_must_be_the_next(front_end, revision):
    policy = a_policy(front_end, rbac_context="acme")

    response = draft(admin(), front_end, policy, revision)

    assert_invalid(response, "revision", "next revision number, 1")
    assert revisions_of(policy.pk, "default") == []
    assert last_revision(policy) is None


@pytest.mark.django_db
def test_numbers_are_never_reused(front_end):
    policy = a_policy(front_end, rbac_context="acme")
    client = admin()
    created(draft(client, front_end, policy, 1))
    second = created(draft(client, front_end, policy, 2))
    deleted = client.delete(
        revision_url(front_end, second), HTTP_IF_MATCH=quote_etag(second.etag)
    )
    assert deleted.status_code == 204, deleted.content

    assert_invalid(draft(client, front_end, policy, 2), "next revision number, 3")
    third = created(draft(client, front_end, policy, 3))

    assert third.content["revision"] == 3
    assert last_revision(policy) == 3


@pytest.mark.django_db
def test_a_racing_draft_is_refused_under_the_lock(front_end):
    policy = a_policy(front_end, rbac_context="acme")
    client = admin()
    first = created(draft(client, front_end, policy, 1))
    lock = mock.Mock(wraps=lock_workflow_policy_type)
    # As if a concurrent draft of 1 committed after this request's validation.
    with (
        unvalidated(front_end),
        locking_with(front_end, lock),
    ):
        response = draft(client, front_end, policy, 1)

    assert_invalid(response, "next revision number is 2")
    assert revisions_of(policy.pk, "default") == [first]
    assert last_revision(policy) == 1
    lock.assert_called_once_with("default")


@pytest.mark.django_db
@pytest.mark.parametrize("change", [False, True])
def test_a_revision_cannot_be_put(front_end, change):
    policy = a_policy(front_end, rbac_context="acme")
    client = admin()
    stored = created(draft(client, front_end, policy, 1))
    body = dict(stored.content)
    if change:
        body["states"] = {"done": "true"}

    response = client.put(
        revision_url(front_end, stored),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )

    detail = assert_invalid(response)["detail"]
    assert detail == UNCHANGEABLE
    assert Resource.objects.get(pk=stored.pk).content == stored.content


def no_policy(key):
    """The refusal of a draft whose ``policy``, `key`, names no stored
    policy in its context."""
    sent = "it is missing" if key is ABSENT else f"not {key!r}"
    return (
        "A WorkflowPolicyRevision's policy must be the key of a stored "
        f"WorkflowPolicy in the revision's rbac_context; {sent}."
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "which", ["absent", "abc", "999999", "not-a-policy", "padded", "0"]
)
def test_policy_must_be_a_stored_policy(front_end, which):
    policy = a_policy(front_end, rbac_context="acme")
    if which == "absent":
        value = ABSENT
    elif which == "not-a-policy":
        todo = ResourceRegistration.register(dict(NOT_STARTED), "todos")
        value = str(todo.pk)
    elif which == "padded":
        # The policy's key with leading zeros: not the key `revisions_of`
        # finds its revisions by.
        value = f"00{policy.pk}"
    else:
        value = which

    response = draft(admin(), front_end, policy, 1, policy=value)

    assert assert_invalid(response)["detail"] == no_policy(value)
    assert last_revision(policy) is None
    assert not Resource.objects.filter(
        resource_type__type_uri=WORKFLOW_POLICY_REVISION_TYPE_URI
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("context", ["other", ABSENT])
def test_context_must_match_the_policys(front_end, context):
    policy = a_policy(front_end, rbac_context="acme")

    response = draft(admin(), front_end, policy, 1, rbac_context=context)

    # Refused as a key no policy has: nothing of the policy in "acme" (not
    # its context, not that it exists) is told to a writer in another.
    detail = assert_invalid(response)["detail"]
    assert detail == no_policy(str(policy.pk))
    assert "acme" not in detail
    assert revisions_of(policy.pk, "default") == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields",
    [
        {"transitions": {"go": {"from": "never", "to": "nowhere"}}},
        {
            "states": {"done": "true"},
            "transitions": {"__go": {"from": "never", "to": "done"}},
        },
        {"initial_states": {"never": "this is not CEL"}},
    ],
    ids=["undefined-state", "reserved-name", "uncompilable-condition"],
)
def test_invalid_states_are_refused_as_a_policy_is(front_end, fields):
    policy = a_policy(front_end, rbac_context="acme")
    # The refusal of a policy with these state fields, in another context.
    with pytest.raises(WorkflowPolicyInvalidError) as policy_error:
        validate_policy_write(dict(REFUSING_STATES, resource_type=TODO, **fields), None)

    response = draft(admin(), front_end, policy, 1, **fields)

    assert assert_invalid(response)["detail"] == str(policy_error.value)
    assert revisions_of(policy.pk, "default") == []


@pytest.mark.django_db
def test_drafting_changes_no_write(front_end):
    policy = a_policy(front_end, rbac_context="acme")
    # Not a superuser, whose writes no policy refuses.
    writer = UserFactory()
    role = Role(
        definition={m: [TODO] for m in ("http.GET", "http.PUT")},
        etag=uuid4().hex,
        modified_at=now(),
    )
    role.save()
    RoleAssignment(
        user=writer,
        role=role,
        rbac_context="acme",
        etag=uuid4().hex,
        modified_at=now(),
    ).save()
    client = Client()
    client.force_login(writer)
    todo = ResourceRegistration.register(
        dict(NOT_STARTED, rbac_context="acme"), "todos"
    )

    def put(title):
        stored = Resource.objects.get(pk=todo.pk)
        return client.put(
            api_url(front_end, "todos-detail", args=[todo.pk]),
            json.dumps(dict(stored.content, title=title)),
            content_type="application/json",
            HTTP_IF_MATCH=quote_etag(stored.etag),
        )

    before = put("before")
    created(draft(admin(), front_end, policy, 1))
    after = put("after")

    assert (before.status_code, after.status_code) == (200, 200), after.content
    assert Resource.objects.get(pk=todo.pk).content["title"] == "after"
    # The revision's state fields, in effect, would have refused it.
    ResourceRegistration.update(
        dict(PERMISSIVE_POLICY, rbac_context="acme", **REFUSING_STATES),
        "workflow-policies",
        str(policy.pk),
    )
    assert put("refused").status_code == 400


@pytest.mark.django_db
def test_revision_writes_take_the_policy_type_lock(front_end):
    policy = a_policy(front_end, rbac_context="acme")
    client = admin()
    lock = mock.Mock(wraps=lock_workflow_policy_type)
    # The lock a revision write takes first: its save's (`serialized_policy_
    # save`) for a POST, its type's (`lock_if_workflow_policy`) for a DELETE.
    with locking_with(front_end, lock):
        stored = created(draft(client, front_end, policy, 1))
    lock.assert_called_once_with("default")

    lock.reset_mock()
    with mock.patch.object(registration, "lock_workflow_policy_type", lock):
        response = client.delete(
            revision_url(front_end, stored), HTTP_IF_MATCH=quote_etag(stored.etag)
        )
    assert response.status_code == 204, response.content
    lock.assert_called_once_with("default")


@pytest.mark.django_db
def test_server_side_revision_writes_take_the_policy_type_lock():
    from scrud_django import workflow

    policy = ResourceRegistration.register(
        dict(PERMISSIVE_POLICY, rbac_context="acme"), "workflow-policies"
    )
    lock = mock.Mock(wraps=lock_workflow_policy_type)
    # `Resource.save_base` and `Resource.delete` read it from its module.
    with mock.patch.object(workflow, "lock_workflow_policy_type", lock):
        stored = ResourceRegistration.register(
            draft_body(policy, 1), WORKFLOW_POLICY_REVISION_SLUG
        )
        assert lock.call_args_list == [mock.call("default")]
        lock.reset_mock()
        Resource.objects.get(pk=stored.pk).delete()
        assert lock.call_args_list == [mock.call("default")]
