"""The rules of drafting a ``WorkflowPolicyRevision`` (#62), the built-in
type holding a policy's state fields under a revision number.

A revision is drafted by a POST and never changed: every PUT is refused.
Its ``policy`` names a stored ``WorkflowPolicy`` by key (the last segment
of its detail URL), its ``rbac_context`` is that policy's, its state fields
pass the checks a policy's do, and its ``revision`` is the policy's next
number (`next_revision`), which the client sends. The write validates the
body (`validate_revision_write`, beside ``validate_policy_write``), then
saves it under the ``WorkflowPolicy`` type lock
(``scrud_django.workflow.lock_workflow_policy_type``, which revision writes
take, ``takes_policy_lock``), where `record_revision` checks the number
again on the policy's locked row and records it there as the policy's
``last_revision``: of two drafts racing for one number the second is
refused, and a number is never reused, even once its revision is deleted.
Drafting a revision changes no other write: nothing reads a revision to
decide one yet."""

from collections.abc import Mapping

from django.core.exceptions import ImproperlyConfigured

from scrud_django.exceptions import WorkflowPolicyInvalidError
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource, ResourceType
from scrud_django.registration import ResourceRegistration
from scrud_django.workflow import (
    STATE_FIELDS,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_URI,
    WorkflowPolicy,
)

# The detail of a refused PUT of a revision.
UNCHANGEABLE = "a WorkflowPolicyRevision cannot be changed; draft a new revision"


def validate_revision_write(body: Mapping, stored: Resource | None, using: str) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, 400, with the reason as its
    ``detail``) a ``WorkflowPolicyRevision`` write `body` replacing the
    stored revision `stored` (every PUT: a revision cannot be changed), or
    drafting one (``None``) whose ``policy`` names no stored
    ``WorkflowPolicy`` on database `using` (`policy_of_revision`), whose
    ``rbac_context`` is not that policy's (absent is the default context,
    ``""``), whose state fields fail `WorkflowPolicy`'s checks, or whose
    ``revision`` is not the policy's next number (`next_revision`). It
    never changes `body`. The number is checked again under the lock
    (`record_revision`)."""
    if stored is not None:
        raise WorkflowPolicyInvalidError(UNCHANGEABLE)
    policy = policy_of_revision(body, using)
    expected = rbac_contexts_of(policy.content)
    if rbac_contexts_of(body) != expected:
        wanted = expected[0] if len(expected) == 1 else expected
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicyRevision's rbac_context must be its policy's, "
            f"{wanted!r}, not {body.get('rbac_context', '')!r}."
        )
    try:
        WorkflowPolicy({field: body[field] for field in STATE_FIELDS if field in body})
    except ImproperlyConfigured as e:
        raise WorkflowPolicyInvalidError(str(e)) from e
    _check_number(body, next_revision(policy))


def policy_of_revision(body: Mapping, using: str) -> Resource:
    """The stored ``WorkflowPolicy`` (on database `using`) whose key the
    revision `body`'s ``policy`` is, else `WorkflowPolicyInvalidError`
    naming ``policy``."""
    key = body.get("policy")
    policy = None
    if isinstance(key, str) and key.isascii() and key.isdigit():
        policy = (
            Resource.objects.using(using)
            .filter(pk=int(key), resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI)
            .first()
        )
    if policy is None:
        raise _no_policy(key)
    return policy


def next_revision(policy: Resource) -> int:
    """The number of the next revision of the stored `policy`: its
    ``last_revision`` (the number of the last one drafted, which
    `record_revision` writes; absent or ``null``, 0) plus one. A
    ``last_revision`` that is not a number is ``ImproperlyConfigured``."""
    last = policy.content.get("last_revision")
    if last is None:
        return 1
    if type(last) is not int or last < 0:
        raise ImproperlyConfigured(
            f"The WorkflowPolicy {policy.pk}'s last_revision is {last!r}, not "
            "the number of a revision."
        )
    return last + 1


def revisions_of(policy_pk: int, using: str) -> list[Resource]:
    """The stored revisions (on database `using`) of the ``WorkflowPolicy``
    `policy_pk`, in primary key order."""
    key = str(policy_pk)
    return [
        revision
        for revision in Resource.objects.using(using)
        .filter(
            resource_type__type_uri=WORKFLOW_POLICY_REVISION_TYPE_URI,
            content__policy=key,
        )
        .order_by("pk")
        # Compared again exactly: MariaDB compares content as padded text.
        if isinstance(revision.content, dict) and revision.content.get("policy") == key
    ]


def record_revision(saved: Resource, using: str) -> None:
    """Record the revision `saved`, just saved, as its policy's last: in
    the write's transaction on database `using`, under the ``WorkflowPolicy``
    type lock (taken first, by the caller), lock the policy's row
    (``select_for_update``), check again that `saved`'s ``revision`` is the
    policy's next number (`next_revision`), and write it as the policy's
    ``last_revision`` through ``Resource.save()``
    (``ResourceRegistration.update_locked``: a new ETag, ``modified_at`` and
    reversion version, as for any write of the policy). A draft that a
    concurrent one took the number of since its validation, or whose policy
    was deleted since, is refused (`WorkflowPolicyInvalidError`), rolling
    the write back."""
    content = saved.content
    found = policy_of_revision(content, using)
    # Read again with its row locked: the latest committed content, whatever
    # the transaction read before (MySQL's repeatable read).
    policy = (
        Resource.objects.using(using).select_for_update().filter(pk=found.pk).first()
    )
    if policy is None:  # Deleted since its validation.
        raise _no_policy(content.get("policy"))
    expected = next_revision(policy)
    number = content.get("revision")
    if type(number) is not int or number != expected:
        raise WorkflowPolicyInvalidError(
            f"Revision {number!r} of the WorkflowPolicy {policy.pk} was drafted "
            f"by a concurrent write; its next revision number is {expected}."
        )
    resource_type = ResourceType.objects.using(using).get(pk=policy.resource_type_id)
    ResourceRegistration.update_locked(
        policy,
        {**policy.content, "last_revision": expected},
        resource_type=resource_type,
        using=using,
    )


def _no_policy(key) -> WorkflowPolicyInvalidError:
    """The refusal of a revision whose ``policy``, `key`, names no stored
    ``WorkflowPolicy``."""
    sent = "it is missing" if key is None else f"not {key!r}"
    return WorkflowPolicyInvalidError(
        "A WorkflowPolicyRevision's policy must be the key of a stored "
        f"WorkflowPolicy; {sent}."
    )


def _check_number(body: Mapping, expected: int) -> None:
    """Refuse (`WorkflowPolicyInvalidError`) the revision `body` unless its
    ``revision`` is `expected`, the policy's next number."""
    number = body.get("revision")
    if type(number) is int and number == expected:
        return
    sent = f"not {number!r}" if "revision" in body else "it is missing"
    raise WorkflowPolicyInvalidError(
        "A WorkflowPolicyRevision's revision must be its policy's next revision "
        f"number, {expected}; {sent}."
    )
