"""The database system checks for policy revisions (#62): E005 also covers
a stored WorkflowPolicyRevision that fails WorkflowPolicy's checks, and
E021 reports a revisioned policy adopting a revision it does not have."""

import pytest
from django.core import checks
from django.urls import reverse

from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
    workflow_policy_revision_resource_type,
)

TODO = "tests://ToDo"
OPEN = {"initial_states": {"any": "true"}, "states": {}, "transitions": {}}


def store_policy(content):
    reverse("todos-list")
    workflow_policy_resource_type()
    return ResourceRegistration.register(content, "workflow-policies")


def store_revision(policy, number, context="", **fields):
    workflow_policy_revision_resource_type()
    content = {
        "policy": str(policy.pk),
        "revision": number,
        **(OPEN if not fields else fields),
    }
    if context:
        content["rbac_context"] = context
    return ResourceRegistration.register(content, "workflow-policy-revisions")


def revisioned(**fields):
    return {"name": "Review", "resource_type": TODO, **fields}


def found(check_id):
    return [m for m in checks.run_checks(databases=["default"]) if m.id == check_id]


@pytest.mark.django_db
def test_a_valid_revisioned_policy_and_revision_report_nothing():
    policy = store_policy(revisioned(adopted=1, last_revision=1))
    store_revision(policy, 1)
    assert found("scrud_django.E005") == []
    assert found("scrud_django.E021") == []


@pytest.mark.django_db
def test_a_revision_failing_the_policy_checks_is_e005():
    policy = store_policy(revisioned(last_revision=1))
    revision = store_revision(
        policy,
        1,
        initial_states={"any": "true"},
        states={
            "a": "((",
        },
        transitions={},
    )
    [error] = found("scrud_django.E005")
    assert error.msg.startswith(
        f"WorkflowPolicyRevision pk {revision.pk} (revision 1 of policy "
        f"{policy.pk}) does not pass WorkflowPolicy's checks: "
    )


@pytest.mark.django_db
def test_a_legacy_policy_without_state_fields_is_still_e005():
    store_policy({"resource_type": TODO, "initial_states": {"any": "("}})
    assert len(found("scrud_django.E005")) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields, missing",
    [
        ({}, "initial_states, states, transitions"),
        ({"restrict_update": []}, "initial_states, states, transitions"),
        ({"initial_states": {"any": "true"}, "states": {}}, "transitions"),
    ],
    ids=["none", "restrict-update-only", "one-missing"],
)
def test_a_legacy_policy_lacking_state_fields_is_w015(fields, missing):
    # Neither form's fields (stored past the API), or some state fields
    # only: the legacy form, in effect, refusing what its missing fields
    # would have allowed (with none, every write of its type there). It
    # fails closed, so a Warning; E005 is as it was before revisions.
    policy = store_policy({"resource_type": TODO, "rbac_context": "acme", **fields})
    assert found("scrud_django.E005") == []
    [error] = found("scrud_django.W015")
    assert error.msg == (
        f"WorkflowPolicy pk {policy.pk} for {TODO!r} in context 'acme' lacks "
        f"{missing}: a policy with state fields of its own (the legacy form) "
        "needs all of initial_states, states and transitions."
    )
    assert error.hint == (
        "PUT it with all three (or in the revisioned form, with a name), or "
        "delete it (through the API or ResourceRegistration.delete) on this "
        "migrated database. Until then it is in effect as stored and fails "
        "closed: a missing field is read as empty (none of the three: no "
        "content is in a state, and every write of its type in its contexts "
        "is refused)."
    )
    assert error.level == checks.WARNING


@pytest.mark.django_db
def test_a_policy_not_an_object_is_e003_as_before():
    policy = store_policy({"resource_type": TODO})
    Resource.objects.filter(pk=policy.pk).update(content=["not", "an", "object"])
    assert [error.msg for error in found("scrud_django.E003")] == [
        f"WorkflowPolicy pk {policy.pk} has resource_type None; it must be a type "
        "URI (a string)."
    ]
    assert found("scrud_django.E005") == []


@pytest.mark.django_db
def test_a_revisioned_policy_is_not_e005_for_lacking_state_fields():
    store_policy(revisioned())
    assert found("scrud_django.E005") == []


@pytest.mark.django_db
def test_adopting_a_missing_revision_is_e021():
    policy = store_policy(revisioned(adopted=2, last_revision=1))
    store_revision(policy, 1)
    [error] = found("scrud_django.E021")
    assert error.msg == (
        f"WorkflowPolicy pk {policy.pk} for {TODO!r} in context '' adopts "
        "revision 2, which it does not have."
    )
    assert "PUT it adopting one of its revisions (or null)" in error.hint
    assert "ImproperlyConfigured" in error.hint


@pytest.mark.django_db
def test_adopting_a_revision_stored_in_another_context_is_e021():
    policy = store_policy(revisioned(adopted=1, last_revision=1))
    store_revision(policy, 1, context="elsewhere")
    assert len(found("scrud_django.E021")) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("adopted", [None, "absent"])
def test_no_adopted_is_not_e021(adopted):
    content = revisioned() if adopted == "absent" else revisioned(adopted=None)
    store_policy(content)
    assert found("scrud_django.E021") == []


@pytest.mark.django_db
def test_e002_still_applies_to_revisioned_policies():
    store_policy(revisioned())
    store_policy(revisioned())
    assert len(found("scrud_django.E002")) == 1


@pytest.mark.django_db
def test_a_revision_of_a_missing_policy_is_checked_without_error():
    policy = store_policy(revisioned(last_revision=1))
    store_revision(policy, 1)
    Resource.objects.filter(pk=policy.pk).delete()
    assert found("scrud_django.E005") == []
