"""Writes without DRF (`scrud_django.core.writes`): a create, an update and
a delete of a resource, saved and checked where they landed before they
commit, asked with a plain Django request and a neutral requirement, as the
DRF routes write them. The DRF routes check a write's workflow once."""

import json
from unittest import mock
from uuid import uuid4

import pytest
from django.conf import settings
from django.http import Http404
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils.http import quote_etag
from django.utils.timezone import now
from rest_framework import status
from rest_framework.test import APIClient
from reversion.models import Version
from safetydance_django.test import *  # noqa: F403, F401
from scoped_rbac import access
from scoped_rbac.models import Role, RoleAssignment
from scrudful._django import aware
from scrudful.conditional import http_timestamp, validator_headers

from scrud_django.core import workflow as core_workflow
from scrud_django.core.authz import _WORKFLOW_AUTHORIZED, _workflow_authorized
from scrud_django.core.errors import error_answer
from scrud_django.core.requirements import GrantsLeaf
from scrud_django.core.types import requirement_for
from scrud_django.core.writes import (
    WriteAnswer,
    check_post_save,
    create,
    create_answer,
    creating_revision,
    destroy,
    item_write_answer,
    save_checked,
    update,
    validate_write,
    write_transaction,
)
from scrud_django.exceptions import (
    HiddenWorkflowTransitionError,
    RequestBodyNotAnObjectError,
    ResourceInUseError,
    WorkflowPolicyInvalidError,
    WorkflowTransitionError,
)
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    get_resource_type_for,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import admin_login  # noqa: F401
from .rbac_defaults import TYPE_URI_PARTNER_PROFILES
from .steps import *  # noqa: F403, F401

PP = TYPE_URI_PARTNER_PROFILES
NOT_STARTED = {
    "title": "Buy milk",
    "status": "not started",
    "priority": "medium",
    "assignee": "http://somewhere.example/someone",
}


def user_with(*grants):
    """A user holding each ``(role definition, context)`` of `grants`."""
    user = UserFactory()
    for definition, context in grants:
        role = Role(definition=definition, etag=uuid4().hex, modified_at=now())
        role.save()
        RoleAssignment(
            user=user,
            role=role,
            rbac_context=context,
            etag=uuid4().hex,
            modified_at=now(),
        ).save()
    return user


def request_by(method, user):
    request = getattr(RequestFactory(), method)("/")
    request.user = user
    return request


def profiles_type():
    reverse("partner-profiles-list")
    return get_resource_type_for("partner-profiles")


def versions():
    return Version.objects.get_for_model(Resource).count()


def create_save(rtype, body):
    """The save `create` makes of `body`, for `save_checked` itself."""

    def save():
        with creating_revision(rtype):
            return ResourceRegistration.register_instance(
                Resource(content=dict(body), resource_type=rtype)
            )

    return save


@pytest.mark.django_db
@test_context
def test_create_and_post_save_denial_rolls_back():
    rtype = profiles_type()
    assert rtype.uses_reversion
    user = user_with(({"http.POST": [PP]}, "a"))
    before = (Resource.objects.filter(resource_type=rtype).count(), versions())
    with pytest.raises(access.AccessDenied):
        create(
            request_by("post", user),
            rtype,
            {"text": "x", "rbac_context": ["a", "b"]},
            requirement=[GrantsLeaf(PP)],
            using="default",
        )
    assert (Resource.objects.filter(resource_type=rtype).count(), versions()) == before
    # create validates its body, whose request check refuses it before
    # anything is saved; the post-save check of the same save, made with
    # no validation, refuses it once saved and rolls it back.
    with pytest.raises(access.AccessDenied):
        save_checked(
            request_by("post", user),
            rtype,
            create_save(rtype, {"name": "x", "rbac_context": ["a", "b"]}),
            instance=None,
            requirement=[GrantsLeaf(PP)],
            using="default",
            covered=True,
        )
    assert (Resource.objects.filter(resource_type=rtype).count(), versions()) == before
    # The control: the same create in "a" alone (a body the type's schema
    # accepts, as create validates it) is this user's to make.
    created = create(
        request_by("post", user),
        rtype,
        {"name": "x", "rbac_context": "a"},
        requirement=[GrantsLeaf(PP)],
        using="default",
    )
    assert Resource.objects.get(pk=created.pk).content == {
        "name": "x",
        "rbac_context": "a",
    }
    assert versions() > before[1]


@pytest.mark.django_db
@test_context
def test_update_returns_saved():
    rtype = profiles_type()
    stored = ResourceRegistration.register(
        {"name": "old", "rbac_context": "a"}, "partner-profiles"
    )
    instance = Resource.objects.get(pk=stored.pk)
    body = {"name": "new", "rbac_context": "a"}
    request = request_by("put", UserFactory(is_staff=True, is_superuser=True))
    saved = update(
        request,
        rtype,
        instance,
        body,
        requirement=[GrantsLeaf(PP)],
        using="default",
    )
    assert saved.pk == stored.pk
    assert saved.content == body
    assert saved.etag != stored.etag
    assert saved.modified_at > stored.modified_at
    row = Resource.objects.get(pk=stored.pk)
    assert (row.content, row.etag, row.modified_at) == (
        body,
        saved.etag,
        saved.modified_at,
    )


@pytest.mark.django_db
@test_context
def test_destroy_in_use_is_409():
    schema = Resource.objects.get(pk=profiles_type().schema.pk)
    request = request_by("delete", UserFactory(is_staff=True, is_superuser=True))
    with pytest.raises(ResourceInUseError) as raised:
        destroy(
            request,
            schema.resource_type,
            schema,
            requirement=[GrantsLeaf(schema.resource_type.type_uri)],
            using="default",
        )
    assert raised.value.status_code == status.HTTP_409_CONFLICT
    assert Resource.objects.filter(pk=schema.pk).exists()


@pytest.mark.django_db
@test_context
def test_workflow_evaluated_once(admin_login):  # noqa: F811
    # A PUT from "not started" to "in progress" in the default context, under
    # the settings' ToDo policy: allowed_on runs once per context, so a second
    # evaluation of the workflow check (the serializer's validator and the
    # core both) would show as a second call.
    reverse("todos-list")
    todo = ResourceRegistration.register(dict(NOT_STARTED), "todos")
    with mock.patch(
        "scrud_django.core.workflow.allowed_on", wraps=core_workflow.allowed_on
    ) as allowed_on:
        Given.http.force_authenticate(admin_login)
        When.http.put(
            reverse("todos-detail", args=[todo.pk]),
            data=json.dumps(dict(NOT_STARTED, status="in progress")),
            content_type="application/json",
            HTTP_IF_MATCH=quote_etag(todo.etag),
        )
        Then.http.status_code_is(status.HTTP_200_OK)
    assert allowed_on.call_count == 1, allowed_on.call_args_list
    assert allowed_on.call_args.args[2] == ""


# validate_write builds the workflow check's prior as the DRF adapter does: a
# stored resource whose content is JSON null is an update over content in no
# state and in the default context, never a create.

JSON_LD = "http://www.w3.org/ns/json-ld#context"


def may_initialize_json_ld():
    """A role writing a JSON-LD resource only by ``__INITIALIZE__``."""
    return {
        "http.GET": [JSON_LD],
        "http.PUT": {
            JSON_LD: {
                "condition": {
                    "operator": "scrud_workflow",
                    "authorized_transitions": ["__INITIALIZE__"],
                }
            }
        },
    }


@pytest.mark.django_db
@pytest.mark.parametrize("stored_content", [{}, None], ids=["empty", "null"])
@test_context
def test_validate_write_checks_null_stored_content_as_an_update(stored_content):
    from django.db.models import JSONField, Value

    reverse("json-ld-list")
    workflow_policy_resource_type()
    # A policy in "a", and one in "" (the default context, where the
    # resource is stored): read as an update, the write leaves "" and is
    # checked there, from stored content in no state; read as a create, ""
    # would not be checked at all and the write would pass.
    for context in ("a", ""):
        ResourceRegistration.register(
            {
                "resource_type": JSON_LD,
                "rbac_context": context,
                "initial_states": {"any": "true"},
                "states": {},
                "transitions": {},
            },
            "workflow-policies",
        )
    stored = ResourceRegistration.register({"x": 1}, "json-ld")
    Resource.objects.filter(pk=stored.pk).update(
        content=Value(stored_content, JSONField())
    )
    stored = Resource.objects.get(pk=stored.pk)
    assert stored.content == stored_content
    # Only scrud_workflow-conditioned grants, in "" and in "a", and the
    # stored resource unreadable: the error in "" is the generic one.
    request = request_by(
        "put",
        user_with((may_initialize_json_ld(), ""), (may_initialize_json_ld(), "a")),
    )
    with pytest.raises(HiddenWorkflowTransitionError):
        validate_write(
            request,
            stored.resource_type,
            {"rbac_context": "a"},
            stored=stored,
            requirement=[GrantsLeaf(JSON_LD)],
            readable=lambda: False,
        )


@pytest.mark.django_db
@test_context
def test_validate_write_checks_a_workflow_policy():
    reverse("todos-list")
    policy_type = workflow_policy_resource_type()
    policy = {
        "resource_type": "tests://ToDo",
        "rbac_context": "p",
        "initial_states": {"any": "true"},
        "states": {},
        "transitions": {},
    }
    ResourceRegistration.register(dict(policy), "workflow-policies")
    request = request_by("post", UserFactory(is_staff=True, is_superuser=True))
    with pytest.raises(WorkflowPolicyInvalidError, match="already exists in context"):
        validate_write(
            request,
            policy_type,
            dict(policy),
            stored=None,
            requirement=[GrantsLeaf(policy_type.type_uri)],
            readable=None,
        )


# The DRF routes' post-save check is the view's: it names the type as the
# view does (resource_type_iri_for), and a view's own
# check_post_save_permissions and object_for_checks take effect.


def latest_profile():
    return (
        Resource.objects.filter(resource_type=profiles_type()).order_by("-pk").first()
    )


def post_profile(prefix, body):
    When.http.post(
        reverse(f"{prefix}-partner-profiles-list"),
        data=json.dumps(body),
        content_type="application/json",
    )


def put_profile(prefix, stored, body):
    When.http.put(
        reverse(f"{prefix}-partner-profiles-detail", args=[stored.pk]),
        data=json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


@pytest.mark.django_db
@test_context
def test_drf_post_save_check_names_the_type_as_the_view_does():
    from .urls import OtherIriResourceViewSet

    profiles_type()
    # Grants only on the type the view names, none on the stored type: its
    # IsAuthorized has its own has_context_permission, so the post-save check
    # asks the grants beside it, for the type the view names.
    other = OtherIriResourceViewSet.OTHER_IRI
    Given.http.force_authenticate(user_with(({"http.POST": [other]}, "a")))
    post_profile("other-iri", {"name": "x", "rbac_context": "a"})
    Then.http.status_code_is(status.HTTP_201_CREATED)


@pytest.mark.django_db
@test_context
def test_drf_post_save_check_gets_the_views_object_for_checks(admin_login):  # noqa: F811
    profiles_type()
    Given.http.force_authenticate(admin_login)
    post_profile("object-for-checks", {"name": "x", "rbac_context": "a"})
    Then.http.status_code_is(status.HTTP_201_CREATED)
    stored = latest_profile()
    put_profile("object-for-checks", stored, {"name": "y", "rbac_context": "a"})
    Then.http.status_code_is(status.HTTP_200_OK)
    assert Resource.objects.get(pk=stored.pk).content["name"] == "y"


@pytest.mark.django_db
@test_context
def test_drf_post_save_check_is_the_views_own(admin_login):  # noqa: F811
    from .urls import PostSaveRefusingResourceViewSet

    refused = PostSaveRefusingResourceViewSet.REFUSED
    rtype = profiles_type()
    before = Resource.objects.filter(resource_type=rtype).count()
    Given.http.force_authenticate(admin_login)
    post_profile("post-save-refusing", {"name": refused, "rbac_context": "a"})
    Then.http.status_code_is(status.HTTP_403_FORBIDDEN)
    assert Resource.objects.filter(resource_type=rtype).count() == before
    post_profile("post-save-refusing", {"name": "x", "rbac_context": "a"})
    Then.http.status_code_is(status.HTTP_201_CREATED)
    stored = latest_profile()
    put_profile("post-save-refusing", stored, {"name": refused, "rbac_context": "a"})
    Then.http.status_code_is(status.HTTP_403_FORBIDDEN)
    assert Resource.objects.get(pk=stored.pk).content["name"] == "x"


def may_stay_json_ld():
    """A role reading JSON-LD resources, and updating one only by a
    transition that stays in its state."""
    return {
        "http.GET": [JSON_LD],
        "http.PUT": {
            JSON_LD: {
                "condition": {
                    "operator": "scrud_workflow",
                    "authorized_transitions": ["__SAME_STATE__"],
                }
            }
        },
    }


@pytest.mark.django_db
@test_context
def test_update_needs_the_workflow_check_for_a_scrud_workflow_grant():
    # The post-save check lets a grant conditioned on scrud_workflow allow
    # only a write the workflow check authorized on the same request.
    reverse("json-ld-list")
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {
            "resource_type": JSON_LD,
            "rbac_context": "a",
            "initial_states": {"any": "true"},
            "states": {},
            "transitions": {},
        },
        "workflow-policies",
    )
    stored = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    rtype = stored.resource_type
    user = user_with((may_stay_json_ld(), "a"))
    body = {"x": 2, "rbac_context": "a"}
    requirement = [GrantsLeaf(JSON_LD)]
    # A save the workflow check did not authorize (update validates its
    # body itself: its save is made here with no validation).
    with pytest.raises(access.AccessDenied):
        unvalidated_update(
            request_by("put", user),
            rtype,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement,
        )
    row = Resource.objects.get(pk=stored.pk)
    assert (row.content, row.etag) == (stored.content, stored.etag)
    request = request_by("put", user)
    validate_write(
        request,
        rtype,
        body,
        stored=row,
        requirement=requirement,
        readable=lambda: True,
    )
    saved = update(request, rtype, row, body, requirement=requirement, using="default")
    assert Resource.objects.get(pk=stored.pk).content == body == saved.content


@pytest.mark.django_db
@test_context
def test_update_cannot_move_a_resource_where_the_writer_may_not_write():
    rtype = profiles_type()
    stored = ResourceRegistration.register(
        {"name": "old", "rbac_context": "a"}, "partner-profiles"
    )
    writer = user_with(({"http.GET": [PP], "http.PUT": [PP]}, "a"))
    with pytest.raises(access.AccessDenied):
        update(
            request_by("put", writer),
            rtype,
            Resource.objects.get(pk=stored.pk),
            {"name": "moved", "rbac_context": "b"},
            requirement=[GrantsLeaf(PP)],
            using="default",
        )
    row = Resource.objects.get(pk=stored.pk)
    assert (row.content, row.etag) == (
        {"name": "old", "rbac_context": "a"},
        stored.etag,
    )


@pytest.mark.django_db
@test_context
def test_update_checks_the_stored_object_without_a_load():
    """A caller that looks the instance up itself (no `load_for_read`) and
    calls `update` gets the object check of the stored resource, as DRF's
    ``get_object()`` asks it: a writer granted only in "b" cannot move a
    resource out of "a", which they may neither read nor write (404)."""
    rtype = profiles_type()
    stored = ResourceRegistration.register(
        {"name": "old", "rbac_context": "a"}, "partner-profiles"
    )
    writer = user_with(({"http.GET": [PP], "http.PUT": [PP]}, "b"))
    body = {"name": "moved", "rbac_context": "b"}
    with pytest.raises(Http404):
        update(
            request_by("put", writer),
            rtype,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement=[GrantsLeaf(PP)],
            using="default",
        )
    assert row_of(stored) == ({"name": "old", "rbac_context": "a"}, stored.etag)
    # validate_write alone asks it too, before anything else validates.
    with pytest.raises(Http404):
        validate_write(
            request_by("put", writer),
            rtype,
            body,
            stored=Resource.objects.get(pk=stored.pk),
            requirement=[GrantsLeaf(PP)],
            readable=lambda: False,
        )
    # Readable in "a" but not writable there: a 403.
    reader = user_with(
        ({"http.GET": [PP]}, "a"), ({"http.GET": [PP], "http.PUT": [PP]}, "b")
    )
    with pytest.raises(access.AccessDenied):
        update(
            request_by("put", reader),
            rtype,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement=[GrantsLeaf(PP)],
            using="default",
        )
    assert row_of(stored) == ({"name": "old", "rbac_context": "a"}, stored.etag)


# One workflow validation authorizes one write: the mark it leaves on the
# request names the type and the stored resource it validated, and the save
# that uses it consumes it, whether it succeeds or fails.


def store_json_ld_policy(**extra):
    """A ``WorkflowPolicy`` for JSON-LD resources in context "a" alone (none
    in "b"), with `extra` as its own fields."""
    reverse("json-ld-list")
    workflow_policy_resource_type()
    policy = {
        "resource_type": JSON_LD,
        "rbac_context": "a",
        "initial_states": {"any": "true"},
        "states": {},
        "transitions": {},
    }
    policy.update(extra)
    ResourceRegistration.register(policy, "workflow-policies")


def unvalidated_update(request, rtype, instance, body, requirement):
    """`body` written to `instance` by `save_checked` itself, with no
    validation of its own: only a workflow validation's mark lets a grant
    conditioned on ``scrud_workflow`` allow it."""
    return save_checked(
        request,
        rtype,
        lambda: ResourceRegistration.update_locked(
            instance, body, resource_type=rtype, using="default"
        ),
        instance=instance,
        requirement=requirement,
        using="default",
        covered=True,
    )


def row_of(resource):
    row = Resource.objects.get(pk=resource.pk)
    return (row.content, row.etag)


@pytest.mark.django_db
@test_context
def test_one_validation_authorizes_one_write():
    store_json_ld_policy()
    stored = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    rtype = stored.resource_type
    # May stay in its state in "a" and "b"; "b" has no policy, so only a
    # validation's mark would let the grant there allow a write.
    request = request_by(
        "put", user_with((may_stay_json_ld(), "a"), (may_stay_json_ld(), "b"))
    )
    requirement = [GrantsLeaf(JSON_LD)]
    body = {"x": 2, "rbac_context": "a"}
    row = Resource.objects.get(pk=stored.pk)
    with mock.patch(
        "scrud_django.core.writes.workflow_check", wraps=core_workflow.workflow_check
    ) as workflow_check:
        validate_write(
            request,
            rtype,
            body,
            stored=row,
            requirement=requirement,
            readable=lambda: False,
        )
        saved = update(
            request, rtype, row, body, requirement=requirement, using="default"
        )
    # The update validated the body it saves itself: a second workflow
    # check, of that body.
    assert workflow_check.call_count == 2
    assert workflow_check.call_args.kwargs["write"].proposed == body
    assert Resource.objects.get(pk=stored.pk).content == body == saved.content
    after_first = row_of(stored)
    # The update's own validation marked the write again, and its save
    # consumed that mark: a save after it, with no validation, is refused.
    # (`test_save_checked_consumes_the_mark` pins it at the save_checked
    # level, with no update re-validating.)
    with pytest.raises(access.AccessDenied):
        unvalidated_update(
            request,
            rtype,
            Resource.objects.get(pk=stored.pk),
            {"x": 3, "rbac_context": "a"},
            requirement,
        )
    assert row_of(stored) == after_first
    # A second update validates its own body: moving to "b", where no policy
    # applies, is refused.
    with pytest.raises(access.AccessDenied):
        update(
            request,
            rtype,
            Resource.objects.get(pk=stored.pk),
            {"x": 3, "rbac_context": "b"},
            requirement=requirement,
            using="default",
        )
    assert row_of(stored) == after_first


@pytest.mark.django_db
@test_context
def test_a_validation_does_not_authorize_another_resource():
    store_json_ld_policy()
    validated = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    other = ResourceRegistration.register({"y": 1, "rbac_context": "b"}, "json-ld")
    rtype = validated.resource_type
    request = request_by(
        "put", user_with((may_stay_json_ld(), "a"), (may_stay_json_ld(), "b"))
    )
    requirement = [GrantsLeaf(JSON_LD)]
    validate_write(
        request,
        rtype,
        {"x": 2, "rbac_context": "a"},
        stored=Resource.objects.get(pk=validated.pk),
        requirement=requirement,
        readable=lambda: False,
    )
    before = row_of(other)
    # The other resource's update validates its own body, which no policy
    # in "b" lets the grant there allow.
    with pytest.raises(access.AccessDenied):
        update(
            request,
            rtype,
            Resource.objects.get(pk=other.pk),
            {"y": 2, "rbac_context": "b"},
            requirement=requirement,
            using="default",
        )
    assert row_of(other) == before
    # Nor does the mark of the validated resource let a save of the other.
    with pytest.raises(access.AccessDenied):
        unvalidated_update(
            request,
            rtype,
            Resource.objects.get(pk=other.pk),
            {"y": 2, "rbac_context": "b"},
            requirement,
        )
    assert row_of(other) == before


@pytest.mark.django_db
@test_context
def test_save_checked_consumes_the_mark():
    """A validation's mark authorizes one `save_checked`: the save after it,
    on the same request with no validation in between, is refused."""
    store_json_ld_policy()
    stored = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    rtype = stored.resource_type
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    requirement = [GrantsLeaf(JSON_LD)]
    body = {"x": 2, "rbac_context": "a"}
    row = Resource.objects.get(pk=stored.pk)
    validate_write(
        request,
        rtype,
        body,
        stored=row,
        requirement=requirement,
        readable=lambda: False,
    )
    unvalidated_update(request, rtype, row, body, requirement)
    assert row_of(stored)[0] == body
    assert not _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)
    after_first = row_of(stored)
    with pytest.raises(access.AccessDenied):
        unvalidated_update(
            request,
            rtype,
            Resource.objects.get(pk=stored.pk),
            {"x": 3, "rbac_context": "a"},
            requirement,
        )
    assert row_of(stored) == after_first


class SaveFailed(Exception):
    pass


def failing_save():
    raise SaveFailed()


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["post-save", "save-raises"])
@test_context
def test_a_failed_save_checked_consumes_the_mark(failure):
    """However `save_checked` ends, the mark is gone: a save refused by the
    post-save check, or one that raises, leaves none for another save."""
    store_json_ld_policy()
    stored = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    before = row_of(stored)
    rtype = stored.resource_type
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    requirement = [GrantsLeaf(JSON_LD)]
    body = {"x": 2, "rbac_context": "a"}
    row = Resource.objects.get(pk=stored.pk)
    validate_write(
        request,
        rtype,
        body,
        stored=row,
        requirement=requirement,
        readable=lambda: False,
    )
    assert _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)
    if failure == "post-save":
        # A body other than the one validated, landing in "b", where the
        # user holds no grant: the post-save check refuses it.
        with pytest.raises(access.AccessDenied):
            unvalidated_update(
                request, rtype, row, {"x": 2, "rbac_context": "b"}, requirement
            )
    else:
        with pytest.raises(SaveFailed):
            save_checked(
                request,
                rtype,
                failing_save,
                instance=row,
                requirement=requirement,
                using="default",
                covered=True,
            )
    assert not _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)
    assert row_of(stored) == before
    # The body validated is not saved on the strength of that validation.
    with pytest.raises(access.AccessDenied):
        unvalidated_update(
            request, rtype, Resource.objects.get(pk=stored.pk), body, requirement
        )
    assert row_of(stored) == before


@pytest.mark.django_db
@test_context
def test_update_validates_the_body_it_saves():
    store_json_ld_policy(
        initial_states={"draft": 'state == "draft"'},
        states={"published": 'state == "published"'},
        transitions={"publish": {"from": "draft", "to": "published"}},
    )
    stored = ResourceRegistration.register(
        {"state": "draft", "rbac_context": "a"}, "json-ld"
    )
    before = row_of(stored)
    # May only stay in its state: publishing is not this user's transition.
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    with pytest.raises(WorkflowTransitionError) as raised:
        update(
            request,
            stored.resource_type,
            Resource.objects.get(pk=stored.pk),
            {"state": "published", "rbac_context": "a"},
            requirement=[GrantsLeaf(JSON_LD)],
            using="default",
        )
    assert raised.value.status_code == status.HTTP_400_BAD_REQUEST
    assert row_of(stored) == before


def store_draft_policy():
    """A JSON-LD policy in "a" where a draft is published by "publish"."""
    store_json_ld_policy(
        initial_states={"draft": 'state == "draft"'},
        states={"published": 'state == "published"'},
        transitions={"publish": {"from": "draft", "to": "published"}},
    )


DRAFT_EDITED = {"state": "draft", "text": "edited", "rbac_context": "a"}
PUBLISHED_NOTE = {"state": "published", "rbac_context": "a"}


@pytest.mark.django_db
@test_context
def test_update_validates_its_body_not_the_one_validated_before():
    store_draft_policy()
    stored = ResourceRegistration.register(
        {"state": "draft", "rbac_context": "a"}, "json-ld"
    )
    before = row_of(stored)
    rtype = stored.resource_type
    requirement = [GrantsLeaf(JSON_LD)]
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    row = Resource.objects.get(pk=stored.pk)
    # A body that stays a draft is this user's to write...
    validate_write(
        request,
        rtype,
        DRAFT_EDITED,
        stored=row,
        requirement=requirement,
        readable=lambda: False,
    )
    # ...which does not let the update save another, publishing it.
    with pytest.raises(WorkflowTransitionError) as raised:
        update(
            request,
            rtype,
            row,
            PUBLISHED_NOTE,
            requirement=requirement,
            using="default",
        )
    assert raised.value.status_code == status.HTTP_400_BAD_REQUEST
    assert row_of(stored) == before


@pytest.mark.django_db
@test_context
def test_a_second_update_validates_its_own_body():
    store_draft_policy()
    stored = ResourceRegistration.register(
        {"state": "draft", "rbac_context": "a"}, "json-ld"
    )
    rtype = stored.resource_type
    requirement = [GrantsLeaf(JSON_LD)]
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    update(
        request,
        rtype,
        Resource.objects.get(pk=stored.pk),
        DRAFT_EDITED,
        requirement=requirement,
        using="default",
    )
    after_first = row_of(stored)
    assert after_first[0] == DRAFT_EDITED
    with pytest.raises(WorkflowTransitionError) as raised:
        update(
            request,
            rtype,
            Resource.objects.get(pk=stored.pk),
            PUBLISHED_NOTE,
            requirement=requirement,
            using="default",
        )
    assert raised.value.status_code == status.HTTP_400_BAD_REQUEST
    assert row_of(stored) == after_first


@pytest.mark.django_db
@pytest.mark.parametrize(
    "refused, error",
    [
        # Refused by the workflow check: not this user's transition.
        (PUBLISHED_NOTE, WorkflowTransitionError),
        # Refused by the request check, before anything else is asked.
        ({"state": "draft", "rbac_context": "b"}, access.AccessDenied),
    ],
    ids=["workflow", "request-check"],
)
@test_context
def test_a_failed_validation_leaves_no_earlier_mark(refused, error):
    """A validation that fails clears the mark an earlier one left on the
    request: no save after it is authorized by the earlier validation."""
    store_draft_policy()
    stored = ResourceRegistration.register(
        {"state": "draft", "rbac_context": "a"}, "json-ld"
    )
    before = row_of(stored)
    rtype = stored.resource_type
    requirement = [GrantsLeaf(JSON_LD)]
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    row = Resource.objects.get(pk=stored.pk)
    validate_write(
        request,
        rtype,
        DRAFT_EDITED,
        stored=row,
        requirement=requirement,
        readable=lambda: False,
    )
    assert _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)
    with pytest.raises(error):
        validate_write(
            request,
            rtype,
            refused,
            stored=row,
            requirement=requirement,
            readable=lambda: False,
        )
    assert not _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)
    # The grant is conditioned on scrud_workflow: with no mark, the save of
    # the body validated first is refused.
    with pytest.raises(access.AccessDenied):
        unvalidated_update(request, rtype, row, DRAFT_EDITED, requirement)
    assert row_of(stored) == before


@pytest.mark.django_db
@test_context
def test_validate_write_of_an_update_needs_readable():
    """An update must say whether the stored resource is readable (whether
    its workflow errors are hidden): ``readable=None`` is a ``TypeError``,
    and the mark an earlier validation left is gone all the same."""
    store_draft_policy()
    stored = ResourceRegistration.register(
        {"state": "draft", "rbac_context": "a"}, "json-ld"
    )
    rtype = stored.resource_type
    requirement = [GrantsLeaf(JSON_LD)]
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    row = Resource.objects.get(pk=stored.pk)
    validate_write(
        request,
        rtype,
        DRAFT_EDITED,
        stored=row,
        requirement=requirement,
        readable=lambda: True,
    )
    assert _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)
    with pytest.raises(TypeError, match="readable"):
        validate_write(
            request,
            rtype,
            DRAFT_EDITED,
            stored=row,
            requirement=requirement,
            readable=None,
        )
    assert not _workflow_authorized(request, type_iri=JSON_LD, stored_pk=stored.pk)


@pytest.mark.django_db
@test_context
def test_validate_write_refuses_a_body_that_is_not_an_object():
    """A body that is not a JSON object (a type without a schema accepts
    any) is refused as DRF's serializer refuses it: a 400 with the same
    body, after the request and object checks, and no mark is left."""
    stored = ResourceRegistration.register({"x": 1}, "json-ld")
    rtype = stored.resource_type
    before = Resource.objects.count()
    requirement = [GrantsLeaf(JSON_LD)]
    superuser = UserFactory(is_staff=True, is_superuser=True)
    for body in ([], [{"x": 2}], "x", 5):
        for row in (None, Resource.objects.get(pk=stored.pk)):
            request = request_by("put" if row else "post", superuser)
            with pytest.raises(RequestBodyNotAnObjectError) as raised:
                validate_write(
                    request,
                    rtype,
                    body,
                    stored=row,
                    requirement=requirement,
                    readable=lambda: True,
                )
            assert raised.value.status_code == 400
            assert not hasattr(request, _WORKFLOW_AUTHORIZED)
    # The request check comes first: a requester who may not write is a 403.
    with pytest.raises(access.AccessDenied):
        validate_write(
            request_by("post", UserFactory()),
            rtype,
            [],
            stored=None,
            requirement=requirement,
            readable=None,
        )
    # The body DRF answers.
    with pytest.raises(RequestBodyNotAnObjectError) as raised:
        create(
            request_by("post", superuser),
            rtype,
            [],
            requirement=requirement,
            using="default",
        )
    client = APIClient()
    client.force_authenticate(superuser)
    response = client.post(reverse("json-ld-list"), [], format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    expected = response.json()
    assert dict(raised.value.response_data(None), status=400) == expected
    assert Resource.objects.count() == before
    assert Resource.objects.get(pk=stored.pk).content == {"x": 1}


@pytest.mark.django_db
@test_context
def test_update_asks_each_anyof_option_with_its_body():
    """DRF's ``|`` pairs each option's request check, with the body, with
    that option's object check. A requirement ``AnyOf([[GrantsLeaf(PP)],
    [GrantsLeaf(OTHER)]])``, a writer who may PUT PP in "a" and OTHER in
    "b", a resource in "a": loaded body-less for a PUT (`load_for_read`), it
    passes (the first option may PUT in some context and on the object), but
    its update with a body moving it to "b" is refused before anything is
    validated or saved: the first option's request check refuses the body,
    and the second's object check the resource in "a". Nothing is saved."""
    from scrud_django.core.resources import load_for_read

    other = "tests://Other"
    rtype = profiles_type()
    stored = ResourceRegistration.register(
        {"name": "old", "rbac_context": "a"}, "partner-profiles"
    )
    writer = user_with(
        ({"http.GET": [PP], "http.PUT": [PP]}, "a"),
        ({"http.PUT": [other]}, "b"),
    )
    requirement = [access.AnyOf([[GrantsLeaf(PP)], [GrantsLeaf(other)]])]
    request = request_by("put", writer)
    body = {"name": "moved", "rbac_context": "b"}
    loaded = load_for_read(
        request, rtype, stored.pk, requirement=requirement, method="PUT"
    )
    validated = []
    with mock.patch(
        "scrud_django.core.writes.validate_schema",
        side_effect=lambda *args, **kwargs: validated.append(args),
    ):
        with pytest.raises(access.AccessDenied):
            update(
                request, rtype, loaded, body, requirement=requirement, using="default"
            )
    assert validated == []
    row = Resource.objects.get(pk=stored.pk)
    assert (row.content, row.etag) == (
        {"name": "old", "rbac_context": "a"},
        stored.etag,
    )
    # Given the body, `load_for_read` pairs them itself.
    with pytest.raises(access.AccessDenied):
        load_for_read(
            request, rtype, stored.pk, requirement=requirement, method="PUT", body=body
        )
    # A body keeping it in "a" passes the first option's pair. (The save
    # would then be refused by the post-save check, which asks every option
    # in each context the saved resource is in.)
    validate_write(
        request,
        rtype,
        {"name": "kept", "rbac_context": "a"},
        stored=loaded,
        requirement=requirement,
        readable=lambda: True,
    )


OTHER_IRI = "tests://OtherIri"


def may_post_json_ld_in_workflow():
    """A role reading and creating JSON-LD resources only through a
    transition the workflow check authorized."""
    return {
        "http.GET": [JSON_LD],
        "http.POST": {
            JSON_LD: {
                "condition": {
                    "operator": "scrud_workflow",
                    "authorized_transitions": ["__INITIALIZE__"],
                }
            }
        },
    }


@pytest.mark.django_db
@test_context
def test_update_with_another_type_iri_keeps_the_workflow_mark():
    # The workflow check marks the write by the IRI the post-save check
    # names: a type_iri other than the type's own still finds its mark.
    store_json_ld_policy()
    stored = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    rtype = stored.resource_type
    request = request_by("put", user_with((may_stay_json_ld(), "a")))
    body = {"x": 2, "rbac_context": "a"}
    with mock.patch(
        "scrud_django.core.writes.check_post_save", wraps=check_post_save
    ) as post_save:
        saved = update(
            request,
            rtype,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement=[GrantsLeaf(JSON_LD)],
            using="default",
            type_iri=OTHER_IRI,
        )
    assert Resource.objects.get(pk=stored.pk).content == body == saved.content
    assert post_save.call_args.kwargs["type_iri"] == OTHER_IRI


@pytest.mark.django_db
@test_context
def test_create_with_another_type_iri_keeps_the_workflow_mark():
    store_json_ld_policy()
    rtype = get_resource_type_for("json-ld")
    request = request_by("post", user_with((may_post_json_ld_in_workflow(), "a")))
    body = {"x": 1, "rbac_context": "a"}
    with mock.patch(
        "scrud_django.core.writes.check_post_save", wraps=check_post_save
    ) as post_save:
        created = create(
            request,
            rtype,
            body,
            requirement=[GrantsLeaf(JSON_LD)],
            using="default",
            type_iri=OTHER_IRI,
        )
    assert Resource.objects.get(pk=created.pk).content == body
    assert post_save.call_args.kwargs["type_iri"] == OTHER_IRI


@pytest.mark.django_db
@test_context
def test_create_and_update_name_the_types_own_iri_by_default():
    store_json_ld_policy()
    rtype = get_resource_type_for("json-ld")
    request = request_by("post", user_with((may_post_json_ld_in_workflow(), "a")))
    with mock.patch(
        "scrud_django.core.writes.check_post_save", wraps=check_post_save
    ) as post_save:
        create(
            request,
            rtype,
            {"x": 1, "rbac_context": "a"},
            requirement=[GrantsLeaf(JSON_LD)],
            using="default",
        )
    assert post_save.call_args.kwargs["type_iri"] == JSON_LD
    stored = ResourceRegistration.register({"x": 1, "rbac_context": "a"}, "json-ld")
    body = {"x": 2, "rbac_context": "a"}
    with mock.patch(
        "scrud_django.core.writes.check_post_save", wraps=check_post_save
    ) as post_save:
        saved = update(
            request_by("put", user_with((may_stay_json_ld(), "a"))),
            rtype,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement=[GrantsLeaf(JSON_LD)],
            using="default",
        )
    assert post_save.call_args.kwargs["type_iri"] == JSON_LD
    assert Resource.objects.get(pk=stored.pk).content == body == saved.content


@pytest.mark.django_db
@test_context
def test_update_refuses_a_missing_instance_before_validating():
    rtype = profiles_type()
    request = request_by("put", UserFactory(is_staff=True, is_superuser=True))
    with pytest.raises(TypeError, match="instance"):
        update(
            request,
            rtype,
            None,
            {"name": "new", "rbac_context": "a"},
            requirement=[GrantsLeaf(PP)],
            using="default",
        )


@pytest.mark.django_db
@test_context
def test_update_of_a_policy_needs_the_write_in_every_context_it_applies_to():
    # A WorkflowPolicy stored in ["a", "b"] (server-side) governs both: as
    # DRF's update, update refuses a writer of "a" alone once the object
    # check passed and before validating the body, though the body moves the
    # policy to "a" only.
    policy_type = workflow_policy_resource_type()
    WP = policy_type.type_uri
    policy = {
        "resource_type": "tests://ToDo",
        "initial_states": {"any": "true"},
        "states": {},
        "transitions": {},
    }
    stored = ResourceRegistration.register(
        dict(policy, rbac_context=["a", "b"]), "workflow-policies"
    )
    writer = user_with(({"http.GET": [WP], "http.PUT": [WP]}, "a"))
    with (
        mock.patch("scrud_django.core.writes.validate_schema") as validated,
        pytest.raises(access.AccessDenied),
    ):
        update(
            request_by("put", writer),
            policy_type,
            Resource.objects.get(pk=stored.pk),
            dict(policy, rbac_context="a"),
            requirement=[GrantsLeaf(WP)],
            using="default",
        )
    validated.assert_not_called()
    row = Resource.objects.get(pk=stored.pk)
    assert (row.content["rbac_context"], row.etag) == (["a", "b"], stored.etag)

    # A writer in both may.
    writes = {"http.GET": [WP], "http.PUT": [WP]}
    saved = update(
        request_by("put", user_with((writes, "a"), (writes, "b"))),
        policy_type,
        Resource.objects.get(pk=stored.pk),
        dict(policy, rbac_context="a"),
        requirement=[GrantsLeaf(WP)],
        using="default",
    )
    assert saved.content["rbac_context"] == "a"


@pytest.mark.django_db
@test_context
def test_update_of_a_hidden_policy_without_a_load_is_404():
    """The object check of a stored ``WorkflowPolicy`` runs before its
    every-context check, as DRF's ``get_object()`` runs before it: a
    writer granted only in "b" gets 404 for a policy in "a" they may not
    read, not the every-context check's 403."""
    policy_type = workflow_policy_resource_type()
    WP = policy_type.type_uri
    policy = {
        "resource_type": "tests://ToDo",
        "initial_states": {"any": "true"},
        "states": {},
        "transitions": {},
    }
    stored = ResourceRegistration.register(
        dict(policy, rbac_context="a"), "workflow-policies"
    )
    writer = user_with(({"http.GET": [WP], "http.PUT": [WP]}, "b"))
    body = dict(policy, rbac_context="b")
    with pytest.raises(Http404):
        update(
            request_by("put", writer),
            policy_type,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement=[GrantsLeaf(WP)],
            using="default",
        )
    with pytest.raises(Http404):
        validate_write(
            request_by("put", writer),
            policy_type,
            body,
            stored=Resource.objects.get(pk=stored.pk),
            requirement=[GrantsLeaf(WP)],
            readable=lambda: False,
        )
    # Readable in "a" but not writable there: a 403.
    reader = user_with(
        ({"http.GET": [WP]}, "a"), ({"http.GET": [WP], "http.PUT": [WP]}, "b")
    )
    with pytest.raises(access.AccessDenied):
        update(
            request_by("put", reader),
            policy_type,
            Resource.objects.get(pk=stored.pk),
            body,
            requirement=[GrantsLeaf(WP)],
            using="default",
        )
    # The policy's generated URN is part of its content now.
    assert row_of(stored) == (
        dict(policy, rbac_context="a", urn=stored.urn),
        stored.etag,
    )


# The write orchestration (`create_answer`, `item_write_answer`): each
# answer as the DRF route answers the same request.


def uniform_errors_set(uniform):
    return override_settings(
        SCOPED_RBAC=dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    )


def header_kwargs(headers):
    return {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in headers.items()}


def core_request(method, url, user, body=None, headers=()):
    sent = {}
    if body is not None:
        sent = {"data": json.dumps(body), "content_type": "application/json"}
    request = getattr(RequestFactory(), method.lower())(
        url, **sent, **header_kwargs(dict(headers))
    )
    request.user = user
    return request


def drf_response(method, url, user, body=None, headers=()):
    Given.http.force_authenticate(user)
    sent = {}
    if body is not None:
        sent = {"data": json.dumps(body), "content_type": "application/json"}
    getattr(When.http, method.lower())(url, **sent, **header_kwargs(dict(headers)))
    return Http.response


def answered(call, request):
    """``(answer, None)`` of `call` in a write transaction, or ``(None,
    error_answer)`` of what it raised, rolled back."""
    try:
        with write_transaction("default"):
            return call(), None
    except Exception as exc:
        found = error_answer(exc, request)
        if found is None:
            raise
        return None, found


def validators_of(etag, last_modified):
    return dict(
        validator_headers(quote_etag(etag), http_timestamp(aware(last_modified)))
    )


def assert_problem_as_drf(problem, response):
    status_code, body, headers = problem
    assert status_code == response.status_code
    assert body == response.json()
    assert headers["Content-Type"] == response["Content-Type"]


PROFILE = {"name": "x", "rbac_context": "a"}


def profiles_url(pk=None):
    if pk is None:
        return reverse("partner-profiles-list")
    return reverse("partner-profiles-detail", args=[pk])


def create_by(user, body=PROFILE, headers=()):
    """The core's and the DRF route's answers to the same POST."""
    rtype = profiles_type()
    request = core_request("POST", profiles_url(), user, body, headers)
    core = answered(
        lambda: create_answer(
            request,
            rtype,
            body,
            requirement=requirement_for(rtype),
            using="default",
        ),
        request,
    )
    return core, drf_response("POST", profiles_url(), user, body, headers)


def item_write_by(user, method, pk, body=None, headers=()):
    """The core's and the DRF route's answers to the same PUT or DELETE (the
    core's rolled back, so that the route's finds the item as it was)."""
    rtype = profiles_type()
    request = core_request(method, profiles_url(pk), user, body, headers)

    def write():
        with write_transaction("default") as rollback:
            try:
                return item_write_answer(
                    request,
                    rtype,
                    pk,
                    method,
                    body,
                    requirement=requirement_for(rtype),
                    using="default",
                )
            finally:
                rollback()

    core = answered(write, request)
    return core, drf_response(method, profiles_url(pk), user, body, headers)


@pytest.mark.django_db
@test_context
def test_create_answer_creates_as_the_drf_route():
    admin = UserFactory(is_staff=True, is_superuser=True)
    (answer, refused), api = create_by(admin)
    assert refused is None
    assert answer.status == api.status_code == 201
    assert answer.content == api.json() == PROFILE
    assert answer.problem is None
    # Each the validators and Location of the item it created.
    created = Resource.objects.get(pk=answer.written.pk)
    assert (answer.etag, answer.last_modified) == (created.etag, created.modified_at)
    assert answer.location == f"http://testserver{profiles_url(created.pk)}"
    theirs = latest_profile()
    assert theirs.pk != created.pk
    assert api["Location"] == f"http://testserver{profiles_url(theirs.pk)}"
    assert {name: api[name] for name in ("ETag", "Last-Modified")} == validators_of(
        theirs.etag, theirs.modified_at
    )


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
@pytest.mark.parametrize(
    "headers",
    [{"If-Match": '"stale"'}, {"If-None-Match": "*"}],
    ids=["stale-if-match", "if-none-match-star"],
)
@test_context
def test_create_answer_of_a_failed_conditional_create_is_the_drf_routes(
    headers, uniform
):
    admin = UserFactory(is_staff=True, is_superuser=True)
    ResourceRegistration.register(
        {"name": "y", "rbac_context": "a"}, "partner-profiles"
    )
    before = Resource.objects.filter(resource_type=profiles_type()).count()
    with uniform_errors_set(uniform):
        (answer, refused), api = create_by(admin, headers=headers)
    assert refused is None
    assert answer.status == answer.problem[0] == api.status_code == 412
    assert (answer.content, answer.etag, answer.location) == (None, None, None)
    assert_problem_as_drf(answer.problem, api)
    assert Resource.objects.filter(resource_type=profiles_type()).count() == before


@pytest.mark.django_db
@test_context
def test_create_answer_refuses_as_the_drf_route():
    (answer, refused), api = create_by(UserFactory())
    assert answer is None
    assert refused[0] == 403
    assert_problem_as_drf(refused, api)
    assert latest_profile() is None


@pytest.mark.django_db
@test_context
def test_item_write_answer_puts_as_the_drf_route():
    admin = UserFactory(is_staff=True, is_superuser=True)
    stored = ResourceRegistration.register(PROFILE, "partner-profiles")
    body = {"name": "new", "rbac_context": "a"}
    rtype = profiles_type()
    request = core_request(
        "PUT",
        profiles_url(stored.pk),
        admin,
        body,
        {"If-Match": quote_etag(stored.etag)},
    )
    seen = []
    answer, refused = answered(
        lambda: item_write_answer(
            request,
            rtype,
            stored.pk,
            "PUT",
            body,
            requirement=requirement_for(rtype),
            using="default",
            loaded=lambda obj: seen.append((obj.pk, obj.etag)),
        ),
        request,
    )
    assert refused is None
    # The item as looked up, before its preconditions and the write.
    assert seen == [(stored.pk, stored.etag)]
    row = Resource.objects.get(pk=stored.pk)
    assert (answer.status, answer.content) == (200, body)
    assert (answer.etag, answer.last_modified) == (row.etag, row.modified_at)
    assert answer.written.pk == stored.pk
    api = drf_response(
        "PUT", profiles_url(stored.pk), admin, body, {"If-Match": quote_etag(row.etag)}
    )
    assert api.status_code == 200
    assert api.json() == answer.content
    row = Resource.objects.get(pk=stored.pk)
    assert {name: api[name] for name in ("ETag", "Last-Modified")} == validators_of(
        row.etag, row.modified_at
    )


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
@pytest.mark.parametrize(
    "headers, status_code",
    [({"If-Match": '"stale"'}, 412), ({}, 428)],
    ids=["stale", "none"],
)
@test_context
def test_item_write_answer_of_a_failed_precondition_is_the_drf_routes(
    headers, status_code, uniform
):
    admin = UserFactory(is_staff=True, is_superuser=True)
    stored = ResourceRegistration.register(PROFILE, "partner-profiles")
    with uniform_errors_set(uniform):
        (answer, refused), api = item_write_by(
            admin, "PUT", stored.pk, {"name": "new", "rbac_context": "a"}, headers
        )
    assert refused is None
    assert answer.status == answer.problem[0] == api.status_code == status_code
    assert answer.content is None
    assert_problem_as_drf(answer.problem, api)
    assert Resource.objects.get(pk=stored.pk).etag == stored.etag


@pytest.mark.django_db
@test_context
def test_item_write_answer_of_a_delete_in_use_is_the_drf_routes():
    admin = UserFactory(is_staff=True, is_superuser=True)
    schema = Resource.objects.get(pk=profiles_type().schema.pk)
    rtype = schema.resource_type
    url = reverse(f"{rtype.slug}-detail", args=[schema.pk])
    headers = {"If-Match": quote_etag(schema.etag)}
    request = core_request("DELETE", url, admin, headers=headers)
    answer, refused = answered(
        lambda: item_write_answer(
            request,
            rtype,
            schema.pk,
            "DELETE",
            None,
            requirement=requirement_for(rtype),
            using="default",
        ),
        request,
    )
    api = drf_response("DELETE", url, admin, headers=headers)
    assert answer is None
    assert refused[0] == 409
    assert_problem_as_drf(refused, api)
    assert Resource.objects.filter(pk=schema.pk).exists()


@pytest.mark.django_db
@test_context
def test_item_write_answer_deletes_as_the_drf_route():
    admin = UserFactory(is_staff=True, is_superuser=True)
    stored = ResourceRegistration.register(PROFILE, "partner-profiles")
    (answer, refused), api = item_write_by(
        admin, "DELETE", stored.pk, headers={"If-Match": quote_etag(stored.etag)}
    )
    assert refused is None
    assert answer == WriteAnswer(204)
    assert api.status_code == 204
    assert not Resource.objects.filter(pk=stored.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize("found", ["missing", "not-granted"])
@test_context
def test_item_write_answer_refuses_as_the_drf_route(method, found):
    stored = ResourceRegistration.register(PROFILE, "partner-profiles")
    if found == "missing":
        user, pk = UserFactory(is_staff=True, is_superuser=True), stored.pk + 1000
        expected = 404
    else:
        user, pk = UserFactory(), stored.pk
        expected = 403
    body = {"name": "new", "rbac_context": "a"} if method == "PUT" else None
    (answer, refused), api = item_write_by(
        user, method, pk, body, {"If-Match": quote_etag(stored.etag)}
    )
    assert answer is None
    assert refused[0] == expected
    assert_problem_as_drf(refused, api)
    assert Resource.objects.get(pk=stored.pk).etag == stored.etag


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("sent", "method"), [("POST", "PUT"), ("PUT", "DELETE"), ("DELETE", "PUT")]
)
def test_item_write_answer_refuses_a_method_not_the_requests(sent, method):
    """`check_write_request` decides from ``request.method`` whether a body is
    checked: a `method` that is not the request's is a programming error,
    refused before anything is checked or written."""
    admin = UserFactory(is_staff=True, is_superuser=True)
    stored = ResourceRegistration.register(PROFILE, "partner-profiles")
    body = {"name": "new", "rbac_context": "a"}
    request = core_request(
        sent,
        profiles_url(stored.pk),
        admin,
        body,
        {"If-Match": quote_etag(stored.etag)},
    )
    rtype = profiles_type()
    with pytest.raises(ValueError, match=f"a {method} answering a {sent} request"):
        item_write_answer(
            request,
            rtype,
            stored.pk,
            method,
            body,
            requirement=requirement_for(rtype),
            using="default",
        )
    assert Resource.objects.get(pk=stored.pk).etag == stored.etag


@pytest.mark.parametrize("body", [{"name": "sent"}, ["sent"], "sent"])
def test_prepared_copy_gives_the_hook_a_copy_and_answers_its_body(monkeypatch, body):
    """`prepared_copy` runs the type's ``prepare_write`` as `create` and
    `update` run it: on a shallow copy of a mapping body (any other body as
    it is), its answer the body from there on, the write's hook state
    cleared first; without the hook, the body itself."""
    from scrud_django.core import writes
    from scrud_django.core.types import TypeOptions

    given = []

    def prepare_write(request, resource_type, sent, *, instance, using):
        given.append((sent, writes.hook_state(request), instance, using))
        return {"prepared": True}

    request = RequestFactory().post("/")
    writes.hook_state(request)["stale"] = True
    monkeypatch.setattr(
        writes, "write_hooks", lambda rtype: TypeOptions(prepare_write=prepare_write)
    )
    stored = object()
    answered = writes.prepared_copy(
        request, None, body, instance=stored, using="default"
    )
    assert answered == {"prepared": True}
    ((sent, state, instance, using),) = given
    assert sent == body
    assert (sent is body) == (not isinstance(body, dict))
    assert state == {}
    assert instance is stored and using == "default"

    monkeypatch.setattr(writes, "write_hooks", lambda rtype: TypeOptions())
    assert writes.prepared_copy(request, None, body, instance=None, using="x") is body
