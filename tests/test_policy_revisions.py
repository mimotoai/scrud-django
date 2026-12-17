"""``WorkflowPolicyRevision``, the built-in type of a policy's revisions
(#62): served as the ``WorkflowPolicy`` type is, on both front ends, and
drafted by the rules of `scrud_django.core.policy_revisions` (a stored
policy, its context, valid state fields, the policy's next number, checked
again under the ``WorkflowPolicy`` type lock; never changed)."""

import json
import threading
import time
from contextlib import ExitStack
from unittest import mock
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connections
from django.db.models.signals import pre_save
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
    is_revisioned,
    lock_workflow_policy_type,
    workflow_policies_for,
)

from .factories import UserFactory
from .fixtures import TWO_WRITERS, run_together
from .front_ends import api_url, split_links

TODO = "tests://ToDo"
POLICY_INVALID = "https://api.openteams.com/http-problem/workflow-policy-invalid"
POLICY_IN_USE = "https://api.openteams.com/http-problem/workflow-policy-in-use"
REVISION_IN_USE = (
    "https://api.openteams.com/http-problem/workflow-policy-revision-in-use"
)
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
    "which",
    [
        "absent",
        "abc",
        "999999",
        "not-a-policy",
        "padded",
        "0",
        # Past the primary key's range (an AutoField), and past Python's
        # limit on converting a digit string to an int.
        "2147483648",
        "9" * 5000,
    ],
    ids=lambda which: which if len(which) < 20 else f"{len(which)}-digits",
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
        validate_policy_write(
            dict(REFUSING_STATES, resource_type=TODO, **fields), None, None
        )

    response = draft(admin(), front_end, policy, 1, **fields)

    assert assert_invalid(response)["detail"] == str(policy_error.value)
    assert revisions_of(policy.pk, "default") == []


def test_validate_policy_write_needs_the_stored_content():
    # A caller that leaves out the stored content of a PUT would get a
    # create's checks (no fixed type and context, no way back allowed): it
    # must say what is stored, None for a create.
    with pytest.raises(TypeError):
        validate_policy_write(dict(PERMISSIVE_POLICY), 1)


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


# A policy in the revisioned form (#62): no state fields of its own.
REVISIONED = {"rbac_context": "acme", "resource_type": TODO, "name": "review-approve"}
LEGACY_FIELDS = ("initial_states", "states", "transitions")


def a_revisioned_policy(front_end, **content):
    """A revisioned policy stored server-side (unvalidated)."""
    api_url(front_end, "todos-list")  # the test types' routes, registered
    return ResourceRegistration.register(
        dict(REVISIONED, **content), "workflow-policies"
    )


def policy_url(front_end, policy=None):
    if policy is None:
        return api_url(front_end, "workflow-policies-list")
    return api_url(front_end, "workflow-policies-detail", args=[policy.pk])


def post_policy(client, front_end, body):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    return client.post(
        policy_url(front_end), json.dumps(body), content_type="application/json"
    )


def stored_content(resource):
    return Resource.objects.get(pk=resource.pk).content


def put_policy(client, front_end, policy, body=None, **changes):
    """A PUT of `policy` with `body` (by default its stored content) changed
    by `changes` (`ABSENT` leaves a field out), If-Match its stored ETag."""
    stored = Resource.objects.get(pk=policy.pk)
    body = dict(stored.content if body is None else body, **changes)
    body = {name: value for name, value in body.items() if value is not ABSENT}
    return client.put(
        policy_url(front_end, policy),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def delete(client, url, resource):
    stored = Resource.objects.get(pk=resource.pk)
    return client.delete(url, HTTP_IF_MATCH=quote_etag(stored.etag))


JSON_INVALID = "https://api.openteams.com/http-problem/json-invalid"


def assert_refused(response, field, detail):
    """A 400 refusing `field`: the schema's (``detail`` ``None``: its
    ``name`` is the field's path), or scrud's with exactly `detail`."""
    assert response.status_code == 400, response.content
    body = json.loads(response.content)
    if detail is None:
        assert (body["type"], body["name"]) == (JSON_INVALID, f"data.{field}"), body
    else:
        assert (body["type"], body["detail"]) == (POLICY_INVALID, detail), body
    return body


# The refusals of a WorkflowPolicy write, exactly.
BOTH_FORMS = (
    "A WorkflowPolicy has its own initial_states, states and transitions (the "
    "legacy form) or adopts one of its revisions (adopted), not both."
)
NO_WAY_BACK = (
    "A revisioned WorkflowPolicy cannot be put back into the legacy form; draft "
    "a revision and adopt it."
)
NO_RESTRICT_UPDATE = (
    "A revisioned WorkflowPolicy (one without initial_states, states and "
    "transitions) has no restrict_update; its revisions hold it."
)
NEW_LAST_REVISION = (
    "A WorkflowPolicy's last_revision is set by drafting its revisions; a new "
    "policy has none, so leave it out."
)
KEEP_LAST_REVISION = (
    "A WorkflowPolicy's last_revision is set by drafting its revisions; send it "
    "as stored, unchanged (left out if it has none)."
)


def missing_state_fields(*fields):
    return (
        "A WorkflowPolicy with state fields of its own (the legacy form) needs "
        f"all of initial_states, states and transitions; missing: {', '.join(fields)}."
    )


def no_name(sent):
    return (
        "A revisioned WorkflowPolicy (one without initial_states, states and "
        f"transitions) needs a name, a non-empty string; {sent}."
    )


def not_its_revision(adopted):
    return (
        "A WorkflowPolicy's adopted must be the number of one of its revisions, "
        f"or null; not {adopted!r}."
    )


def new_adopts(adopted):
    return (
        "A new WorkflowPolicy adopts no revision (none can name it yet): its "
        f"adopted must be null or left out, not {adopted!r}. Draft a revision, "
        "then adopt it."
    )


def kept(field):
    return (
        f"The {field} of a WorkflowPolicy that is revisioned or has revisions "
        "cannot be changed."
    )


def assert_conflict(response, problem, *fragments):
    assert response.status_code == 409, response.content
    body = json.loads(response.content)
    assert body["type"] == problem, body
    for fragment in fragments:
        assert fragment in body["detail"], body
    return body


def test_is_revisioned():
    assert is_revisioned(REVISIONED)
    # No state fields, and one of the revisioned form's own fields.
    for field, value in (("name", "flow"), ("adopted", None), ("last_revision", 0)):
        assert is_revisioned({"resource_type": TODO, field: value}), field
    assert not is_revisioned(PERMISSIVE_POLICY)
    for field in LEGACY_FIELDS:
        assert not is_revisioned({"resource_type": TODO, field: {}})
    # Neither form's fields: the legacy form, an empty policy refusing every
    # write, as it was before revisions (#62). So is a restrict_update alone.
    assert not is_revisioned({})
    assert not is_revisioned({"resource_type": TODO, "rbac_context": "acme"})
    assert not is_revisioned({"resource_type": TODO, "restrict_update": []})
    # Content stored past the API that is not an object.
    for content in (["name"], "name", None, 7):
        assert not is_revisioned(content), content


@pytest.mark.django_db
@pytest.mark.parametrize("adopted", [ABSENT, None])
def test_create_a_revisioned_policy(front_end, adopted):
    body = dict(REVISIONED, adopted=adopted)
    body = {name: value for name, value in body.items() if value is not ABSENT}

    policy = created(post_policy(admin(), front_end, body))

    # The generated URN is part of the content.
    assert policy.content == dict(body, urn=policy.urn)
    assert policy.content.get("adopted") is None


@pytest.mark.django_db
@pytest.mark.parametrize("field", LEGACY_FIELDS)
@pytest.mark.parametrize("adopted", [1, None])
def test_both_forms_at_once_is_refused(front_end, field, adopted):
    policy = a_policy(front_end, rbac_context="acme")
    client = admin()
    created(draft(client, front_end, policy, 1))
    body = dict(REVISIONED, adopted=adopted, **{field: PERMISSIVE_POLICY[field]})

    posted = post_policy(client, front_end, dict(body, rbac_context="beta"))
    put = put_policy(client, front_end, policy, body, last_revision=1)

    for response in (posted, put):
        assert_refused(response, "adopted", BOTH_FORMS)
    assert stored_content(policy) == dict(
        PERMISSIVE_POLICY, rbac_context="acme", last_revision=1, urn=policy.urn
    )


@pytest.mark.django_db
@pytest.mark.parametrize("missing", LEGACY_FIELDS)
def test_a_legacy_policy_needs_all_three_state_fields(front_end, missing):
    body = dict(PERMISSIVE_POLICY, rbac_context="acme")
    del body[missing]

    response = post_policy(admin(), front_end, body)

    assert_refused(response, missing, missing_state_fields(missing))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name, detail",
    [
        (ABSENT, no_name("it is missing")),
        ("", no_name("not ''")),
        # Not a string: the schema's refusal.
        (None, None),
        (7, None),
    ],
    ids=["absent", "empty", "null", "number"],
)
def test_name_is_required_in_the_revisioned_form(front_end, name, detail):
    # adopted makes it the revisioned form when the name is absent.
    body = {"resource_type": TODO, "adopted": None, "name": name}
    body = {key: value for key, value in body.items() if value is not ABSENT}

    response = post_policy(admin(), front_end, body)

    assert_refused(response, "name", detail)


@pytest.mark.django_db
@pytest.mark.parametrize("context", [ABSENT, "acme"])
def test_a_body_with_neither_forms_fields_is_the_legacy_form(front_end, context):
    # No state fields and none of name, adopted and last_revision: the
    # legacy form, refused for its missing state fields (not for a name).
    body = {"resource_type": TODO, "rbac_context": context}
    body = {key: value for key, value in body.items() if value is not ABSENT}

    response = post_policy(admin(), front_end, body)

    assert_refused(response, "initial_states", missing_state_fields(*LEGACY_FIELDS))
    assert not Resource.objects.filter(
        resource_type__type_uri="http://api.openteams.com/json-ld/WorkflowPolicy"
    ).exists()


@pytest.mark.django_db
def test_an_empty_body_is_refused_by_the_schema(front_end):
    response = post_policy(admin(), front_end, {})

    assert response.status_code == 400, response.content
    assert json.loads(response.content)["type"] == JSON_INVALID


def a_writer(context, *methods):
    """A client signed in as a user (not a superuser, whose writes no policy
    refuses) granted `methods` on the test type in `context`."""
    writer = UserFactory()
    role = Role(
        definition={method: [TODO] for method in methods},
        etag=uuid4().hex,
        modified_at=now(),
    )
    role.save()
    RoleAssignment(
        user=writer,
        role=role,
        rbac_context=context,
        etag=uuid4().hex,
        modified_at=now(),
    ).save()
    client = Client()
    client.force_login(writer)
    return client


# A policy stored past the API with none of either form's fields.
NEITHER_FORM = {"resource_type": TODO, "rbac_context": "acme"}


@pytest.mark.django_db
def test_a_stored_policy_without_state_fields_refuses_every_write(front_end):
    # As before revisions (#62): an empty policy, in effect, in which no
    # content is a state; not a revisioned one adopting nothing (which would
    # leave the type's settings default, here a permissive one, in effect).
    api_url(front_end, "todos-list")  # the test types' routes, registered
    policy = ResourceRegistration.register(dict(NEITHER_FORM), "workflow-policies")
    todo = ResourceRegistration.register(
        dict(NOT_STARTED, rbac_context="acme"), "todos"
    )
    client = a_writer("acme", "http.GET", "http.POST", "http.PUT")

    ((context, in_effect),) = workflow_policies_for(TODO, ["acme"])

    assert (context, in_effect.resource.pk, in_effect.revision) == (
        "acme",
        policy.pk,
        None,
    )
    assert in_effect.state_expressions == {}
    posted = client.post(
        api_url(front_end, "todos-list"),
        json.dumps(dict(NOT_STARTED, rbac_context="acme")),
        content_type="application/json",
    )
    stored = Resource.objects.get(pk=todo.pk)
    put = client.put(
        api_url(front_end, "todos-detail", args=[todo.pk]),
        json.dumps(dict(stored.content, title="changed")),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )
    assert (posted.status_code, put.status_code) == (400, 400), (
        posted.content,
        put.content,
    )
    assert Resource.objects.get(pk=todo.pk).content == stored.content
    assert Resource.objects.filter(resource_type__type_uri=TODO).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("stored", [NEITHER_FORM, ["not", "an", "object"]], ids=repr)
def test_a_legacy_put_repairs_a_stored_policy_of_neither_form(front_end, stored):
    # Stored past the API: content that is not an object is read as having
    # no field, the legacy form, so a legacy PUT may replace it (there is no
    # revisioned policy it would put back).
    policy = a_policy(front_end, rbac_context="acme")
    Resource.objects.filter(pk=policy.pk).update(content=stored)
    body = dict(PERMISSIVE_POLICY, rbac_context="acme")

    response = put_policy(admin(), front_end, policy, body)

    assert response.status_code == 200, response.content
    # The policy keeps the URN it was created with.
    assert stored_content(policy) == dict(body, urn=policy.urn)


def in_neither_form(*missing):
    """The refusal of a draft whose policy is in neither form, missing the
    legacy state fields `missing`."""
    return (
        "A WorkflowPolicyRevision's policy must be revisioned or have all of "
        "initial_states, states and transitions; it is in neither form "
        f"(missing: {', '.join(missing)}). PUT the policy, in either form, "
        "before drafting a revision."
    )


# Policies stored past the API with no state fields and none of the
# revisioned form's fields: drafting would record a last_revision on them,
# making them revisioned, adopting nothing (no workflow, or the settings
# default, in place of the empty policy refusing every write).
NEITHER_FORM_POLICIES = [
    NEITHER_FORM,
    dict(NEITHER_FORM, restrict_update=[]),
    # A legacy policy missing some state fields (not revisioned whatever it
    # records).
    dict(NEITHER_FORM, states={}, transitions={}),
]


@pytest.mark.django_db
@pytest.mark.parametrize("under_the_lock", [False, True], ids=["validated", "locked"])
@pytest.mark.parametrize(
    "stored",
    NEITHER_FORM_POLICIES,
    ids=["neither-form", "restrict-update-only", "missing-initial-states"],
)
def test_a_policy_of_neither_form_takes_no_draft(front_end, stored, under_the_lock):
    api_url(front_end, "todos-list")  # the test types' routes, registered
    policy = ResourceRegistration.register(dict(stored), "workflow-policies")
    before = Resource.objects.get(pk=policy.pk)
    with ExitStack() as stack:
        if under_the_lock:
            # Refused again by the check under the lock (`record_revision`).
            stack.enter_context(unvalidated(front_end))
        response = draft(admin(), front_end, policy, 1)

    missing = [field for field in LEGACY_FIELDS if field not in stored]
    detail = assert_invalid(response)["detail"]
    assert detail == in_neither_form(*missing)
    after = Resource.objects.get(pk=policy.pk)
    assert before.content == dict(stored, urn=before.urn)
    assert (after.content, after.etag) == (before.content, before.etag)
    assert "last_revision" not in after.content
    assert revisions_of(policy.pk, "default") == []
    # Still the empty policy in effect, refusing every write it governs.
    ((context, in_effect),) = workflow_policies_for(TODO, ["acme"])
    assert (context, in_effect.resource.pk, in_effect.revision) == (
        "acme",
        policy.pk,
        None,
    )
    assert in_effect.state_expressions == {}


@pytest.mark.django_db
def test_a_policy_not_an_object_takes_no_draft(front_end):
    # Stored past the API: read as having no field (in the default context).
    policy = a_policy(front_end)
    stored = ["not", "an", "object"]
    Resource.objects.filter(pk=policy.pk).update(content=stored)

    response = draft(admin(), front_end, policy, 1)

    assert assert_invalid(response)["detail"] == in_neither_form(*LEGACY_FIELDS)
    assert Resource.objects.get(pk=policy.pk).content == stored
    assert revisions_of(policy.pk, "default") == []


@pytest.mark.django_db
@pytest.mark.parametrize("form", ["legacy", "revisioned"])
def test_a_policy_of_either_form_takes_drafts(front_end, form):
    if form == "legacy":
        policy = a_policy(front_end, rbac_context="acme")
    else:
        policy = a_revisioned_policy(front_end)

    created(draft(admin(), front_end, policy, 1))

    assert last_revision(policy) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("adopted", [True, "2", 0, -1, 3, 1.0, "other"], ids=repr)
def test_adopted_must_name_one_of_its_revisions(front_end, adopted):
    client = admin()
    policy = a_revisioned_policy(front_end)
    for number in (1, 2):
        created(draft(client, front_end, policy, number))
    # Another policy, of another context, with a revision 3.
    other = a_revisioned_policy(front_end, rbac_context="beta")
    for number in (1, 2, 3):
        created(draft(client, front_end, other, number))
    if adopted == "other":
        (adopted,) = [
            revision.pk
            for revision in revisions_of(other.pk, "default")
            if revision.content["revision"] == 3
        ]
    before = stored_content(policy)

    response = put_policy(client, front_end, policy, adopted=adopted)

    # A string, a bool or a float (1.0) is no integer to the schema; an
    # integer that is the number of none of its revisions is refused by name.
    schema_refuses = isinstance(adopted, (str, bool, float))
    assert_refused(
        response, "adopted", None if schema_refuses else not_its_revision(adopted)
    )
    assert stored_content(policy) == before
    # One of its own is adopted.
    assert put_policy(client, front_end, policy, adopted=2).status_code == 200
    assert stored_content(policy)["adopted"] == 2


@pytest.mark.django_db
@pytest.mark.parametrize("adopted", [1, 2])
def test_a_new_policy_adopts_nothing(front_end, adopted):
    # Even a number some revision has: none can point at a policy not yet stored.
    policy = a_revisioned_policy(front_end, rbac_context="beta")
    client = admin()
    created(draft(client, front_end, policy, 1))

    response = post_policy(client, front_end, dict(REVISIONED, adopted=adopted))

    assert_refused(response, "adopted", new_adopts(adopted))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"resource_type": "tests://Other"},
        {"rbac_context": "beta"},
        {"rbac_context": ABSENT},
    ],
    ids=["resource_type", "rbac_context", "no-rbac_context"],
)
@pytest.mark.parametrize("stored_form", ["revisioned", "legacy"])
def test_type_and_context_are_fixed(front_end, change, stored_form):
    if stored_form == "legacy":
        # Converted by this PUT: its revisions were drafted in its context.
        policy = a_policy(front_end, rbac_context="acme")
    else:
        policy = a_revisioned_policy(front_end)
    before = stored_content(policy)
    body = dict(REVISIONED, **change)

    response = put_policy(admin(), front_end, policy, body)

    (name,) = change
    assert_refused(response, name, kept(name))
    assert stored_content(policy) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [{"resource_type": "tests://Other"}, {"rbac_context": "beta"}],
    ids=["resource_type", "rbac_context"],
)
def test_a_legacy_policy_with_revisions_keeps_its_type_and_context(front_end, change):
    client = admin()
    policy = a_policy(front_end, rbac_context="acme")
    created(draft(client, front_end, policy, 1))
    before = stored_content(policy)
    (name,) = change

    # Moved in the legacy form, then converted adopting the revision drafted
    # in "acme": each refused.
    moved = put_policy(client, front_end, policy, **change)
    converted = put_policy(
        client,
        front_end,
        policy,
        dict(REVISIONED, adopted=1, last_revision=1, **change),
    )

    assert_refused(moved, name, kept(name))
    assert_refused(converted, name, kept(name))
    assert stored_content(policy) == before


@pytest.mark.django_db
def test_a_legacy_policy_without_revisions_may_move(front_end):
    client = admin()
    policy = a_policy(front_end, rbac_context="acme")

    response = put_policy(
        client, front_end, policy, rbac_context="beta", resource_type="tests://Other"
    )

    assert response.status_code == 200, response.content
    assert stored_content(policy) == dict(
        PERMISSIVE_POLICY,
        rbac_context="beta",
        resource_type="tests://Other",
        urn=policy.urn,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("how", ["revision-elsewhere", "policy-moved"])
def test_adopted_counts_only_revisions_in_its_context(front_end, how):
    client = admin()
    policy = a_revisioned_policy(front_end)
    if how == "revision-elsewhere":
        # A revision of it stored past the API in another context.
        ResourceRegistration.register(
            draft_body(policy, 1, rbac_context="beta"), WORKFLOW_POLICY_REVISION_SLUG
        )
        ResourceRegistration.update(
            dict(REVISIONED, last_revision=1), "workflow-policies", str(policy.pk)
        )
    else:
        # Its revision drafted in "acme"; the policy moved to "beta" past the API.
        created(draft(client, front_end, policy, 1))
        ResourceRegistration.update(
            dict(REVISIONED, rbac_context="beta", last_revision=1),
            "workflow-policies",
            str(policy.pk),
        )
    before = stored_content(policy)

    response = put_policy(client, front_end, policy, adopted=1)

    assert_refused(response, "adopted", not_its_revision(1))
    assert stored_content(policy) == before


def test_the_json_ld_contexts_name_every_field():
    from importlib import resources

    def context(name):
        path = resources.files("scrud_django") / "static" / name
        return json.loads(path.read_text())

    policy, revision = (
        context("WorkflowPolicy-ld.json"),
        context("WorkflowPolicyRevision-ld.json"),
    )

    assert {
        term: policy[term]["@id"] for term in ("name", "adopted", "last_revision")
    } == {
        "name": "openteams:PolicyName",
        "adopted": "openteams:AdoptedRevision",
        "last_revision": "openteams:LastRevision",
    }
    assert {term: revision[term]["@id"] for term in ("policy", "revision")} == {
        "policy": "openteams:WorkflowPolicyReference",
        "revision": "openteams:PolicyRevision",
    }


@pytest.mark.django_db
def test_no_way_back_to_the_legacy_form(front_end):
    policy = a_revisioned_policy(front_end)
    before = stored_content(policy)

    response = put_policy(
        admin(), front_end, policy, dict(PERMISSIVE_POLICY, **REVISIONED)
    )

    assert_refused(response, "initial_states", NO_WAY_BACK)
    assert stored_content(policy) == before


@pytest.mark.django_db
def test_a_revisioned_policy_has_no_restrict_update(front_end):
    response = post_policy(admin(), front_end, dict(REVISIONED, restrict_update=[]))

    assert_refused(response, "restrict_update", NO_RESTRICT_UPDATE)


@pytest.mark.django_db
def test_converting_a_legacy_policy(front_end):
    # Its check that no resource is stranded comes with adoption's (Task 5).
    client = admin()
    policy = a_policy(front_end, rbac_context="acme")
    created(draft(client, front_end, policy, 1))

    response = put_policy(
        client, front_end, policy, dict(REVISIONED, adopted=1, last_revision=1)
    )

    assert response.status_code == 200, response.content
    assert stored_content(policy) == dict(
        REVISIONED, adopted=1, last_revision=1, urn=policy.urn
    )


@pytest.mark.django_db
@pytest.mark.parametrize("stored_form", ["revisioned", "legacy"])
@pytest.mark.parametrize(
    "last_revision, status", [(ABSENT, 400), (2, 400), (0, 400), (1, 200)]
)
def test_last_revision_is_server_owned(front_end, stored_form, last_revision, status):
    client = admin()
    if stored_form == "legacy":
        policy = a_policy(front_end, rbac_context="acme")
    else:
        policy = a_revisioned_policy(front_end)
    created(draft(client, front_end, policy, 1))
    before = stored_content(policy)
    assert before["last_revision"] == 1

    response = put_policy(
        client, front_end, policy, last_revision=last_revision, name="renamed"
    )

    if status == 400:
        assert_refused(response, "last_revision", KEEP_LAST_REVISION)
        assert stored_content(policy) == before
    else:
        assert response.status_code == 200, response.content
        assert stored_content(policy) == dict(before, name="renamed")


@pytest.mark.django_db
@pytest.mark.parametrize("last_revision, status", [(ABSENT, 200), (0, 400), (1, 400)])
def test_last_revision_none_stored(front_end, last_revision, status):
    policy = a_revisioned_policy(front_end)

    response = put_policy(
        admin(), front_end, policy, last_revision=last_revision, name="renamed"
    )

    if status == 400:
        assert_refused(response, "last_revision", KEEP_LAST_REVISION)
    else:
        assert response.status_code == 200, response.content
        assert stored_content(policy) == dict(
            REVISIONED, name="renamed", urn=policy.urn
        )


@pytest.mark.django_db
@pytest.mark.parametrize("last_revision", [0, 1, None])
def test_a_new_policy_has_no_last_revision(front_end, last_revision):
    client = admin()
    for body in (REVISIONED, dict(PERMISSIVE_POLICY, rbac_context="acme")):
        response = post_policy(
            client, front_end, dict(body, last_revision=last_revision)
        )

        # null is no integer to the schema.
        detail = None if last_revision is None else NEW_LAST_REVISION
        assert_refused(response, "last_revision", detail)
    assert not Resource.objects.filter(
        resource_type__type_uri="http://api.openteams.com/json-ld/WorkflowPolicy"
    ).exists()


@pytest.mark.django_db
def test_an_adopted_revision_cannot_be_deleted(front_end):
    client = admin()
    policy = a_revisioned_policy(front_end)
    first = created(draft(client, front_end, policy, 1))
    second = created(draft(client, front_end, policy, 2))
    assert put_policy(client, front_end, policy, adopted=1).status_code == 200

    response = delete(client, revision_url(front_end, first), first)

    assert_conflict(response, REVISION_IN_USE, "Revision 1", "adopt")
    assert json.loads(response.content)["title"] == "Workflow policy revision in use"
    assert revisions_of(policy.pk, "default") == [first, second]
    # Not adopted: deleted.
    assert delete(client, revision_url(front_end, second), second).status_code == 204
    assert put_policy(client, front_end, policy, adopted=None).status_code == 200
    assert delete(client, revision_url(front_end, first), first).status_code == 204
    assert revisions_of(policy.pk, "default") == []


@pytest.mark.django_db
@pytest.mark.parametrize("how", ["elsewhere", "duplicate"])
def test_only_the_revision_in_effect_is_kept_from_deletion(front_end, how):
    # The revision a policy adopts is the one the lookup applies
    # (`adopted_revision`): one of its number stored past the API in another
    # context, or a later one of its number, is not, and may be deleted.
    client = admin()
    policy = a_revisioned_policy(front_end)
    adopted = created(draft(client, front_end, policy, 1))
    assert put_policy(client, front_end, policy, adopted=1).status_code == 200
    other = ResourceRegistration.register(
        draft_body(policy, 1, rbac_context="beta" if how == "elsewhere" else "acme"),
        WORKFLOW_POLICY_REVISION_SLUG,
    )

    response = delete(client, revision_url(front_end, other), other)

    assert response.status_code == 204, response.content
    assert_conflict(
        delete(client, revision_url(front_end, adopted), adopted),
        REVISION_IN_USE,
        "Revision 1",
    )
    assert revisions_of(policy.pk, "default") == [adopted]


@pytest.mark.django_db
@pytest.mark.parametrize("stored_form", ["revisioned", "legacy"])
def test_a_policy_with_revisions_cannot_be_deleted(front_end, stored_form):
    client = admin()
    if stored_form == "legacy":
        policy = a_policy(front_end, rbac_context="acme")
    else:
        policy = a_revisioned_policy(front_end)
    drafts = [created(draft(client, front_end, policy, n)) for n in (1, 2)]

    response = delete(client, policy_url(front_end, policy), policy)

    assert_conflict(response, POLICY_IN_USE, "2 revisions")
    assert json.loads(response.content)["title"] == "Workflow policy in use"
    assert Resource.objects.filter(pk=policy.pk).exists()
    assert (
        delete(client, revision_url(front_end, drafts[0]), drafts[0]).status_code == 204
    )
    assert_conflict(
        delete(client, policy_url(front_end, policy), policy),
        POLICY_IN_USE,
        "1 revision;",
    )
    assert (
        delete(client, revision_url(front_end, drafts[1]), drafts[1]).status_code == 204
    )
    assert delete(client, policy_url(front_end, policy), policy).status_code == 204
    assert not Resource.objects.filter(pk=policy.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("name", [ABSENT, "flow"])
def test_legacy_policies_are_unchanged(front_end, name):
    client = admin()
    body = dict(PERMISSIVE_POLICY, rbac_context="acme", name=name)
    body = {key: value for key, value in body.items() if value is not ABSENT}

    policy = created(post_policy(client, front_end, body))
    assert policy.content == dict(body, urn=policy.urn)
    changed = dict(body, initial_states={"only": "true"})
    response = put_policy(client, front_end, policy, changed)

    assert response.status_code == 200, response.content
    assert stored_content(policy) == dict(changed, urn=policy.urn)
    # In effect at once.
    ((context, in_effect),) = workflow_policies_for(TODO, ["acme"])
    assert (context, in_effect.resource.pk) == ("acme", policy.pk)
    assert in_effect.policy["initial_states"] == {"only": "true"}
    assert delete(client, policy_url(front_end, policy), policy).status_code == 204
    assert not Resource.objects.filter(pk=policy.pk).exists()


@TWO_WRITERS
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["unadopt", "delete"])
def test_unadopt_and_revision_delete_serialize(committed_types, front_end, first):
    """A PUT un-adopting a revision and a DELETE of it: each takes the
    ``WorkflowPolicy`` type lock first, so the second waits for the first
    to commit, and the outcome is that of one order or the other."""
    client = admin()
    policy = a_revisioned_policy(front_end)
    revision = created(draft(client, front_end, policy, 1))
    assert put_policy(client, front_end, policy, adopted=1).status_code == 200
    stored = Resource.objects.get(pk=policy.pk)
    revision_etag = Resource.objects.get(pk=revision.pk).etag
    connections.close_all()
    holding = threading.Event()

    def unadopt():
        def hold(sender, instance, **kwargs):
            if instance.pk == policy.pk:
                holding.set()
                time.sleep(0.5)

        local = threading.get_ident()

        def hold_here(sender, instance, **kwargs):
            if threading.get_ident() == local:
                hold(sender, instance, **kwargs)

        if first == "unadopt":
            pre_save.connect(hold_here, sender=Resource, weak=False, dispatch_uid="t3")
        try:
            if first == "delete":
                assert holding.wait(10), "the DELETE never held the lock"
            return client.put(
                policy_url(front_end, policy),
                json.dumps(dict(stored.content, adopted=None)),
                content_type="application/json",
                HTTP_IF_MATCH=quote_etag(stored.etag),
            ).status_code
        finally:
            pre_save.disconnect(sender=Resource, dispatch_uid="t3")

    original = core_writes.refuse_delete

    def refuse_then_hold(instance, using):
        try:
            return original(instance, using)
        finally:
            if first == "delete":
                holding.set()
                time.sleep(0.5)

    def delete_revision():
        if first == "unadopt":
            assert holding.wait(10), "the PUT never held the lock"
        return client.delete(
            revision_url(front_end, revision), HTTP_IF_MATCH=quote_etag(revision_etag)
        ).status_code

    with mock.patch.object(core_writes, "refuse_delete", refuse_then_hold):
        put_status, delete_status = run_together(unadopt, delete_revision, delay=0)

    assert put_status == 200, put_status
    if first == "unadopt":
        # The DELETE waited for the PUT, then found the revision adopted by none.
        assert delete_status == 204, delete_status
        assert not Resource.objects.filter(pk=revision.pk).exists()
    else:
        # The DELETE found it adopted; the PUT waited for it, then un-adopted.
        assert delete_status == 409, delete_status
        assert Resource.objects.filter(pk=revision.pk).exists()
    assert stored_content(policy)["adopted"] is None
