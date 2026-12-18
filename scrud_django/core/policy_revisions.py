"""The rules of drafting a ``WorkflowPolicyRevision`` (#62), the built-in
type holding a policy's state fields under a revision number.

A revision is drafted by a POST and never changed: every PUT is refused.
Its ``policy`` names a stored ``WorkflowPolicy`` by key (the last segment
of its detail URL), in either form (`_check_drafts_taken`), its
``rbac_context`` is that policy's, its state fields
pass the checks a policy's do, and its ``revision`` is the policy's next
number (`next_revision`), which the client sends. The write validates the
body (`validate_revision_write`, beside ``validate_policy_write``), then
saves it under the ``WorkflowPolicy`` type lock
(``scrud_django.workflow.lock_workflow_policy_type``, which revision writes
take, ``takes_policy_lock``), where `record_revision` checks the number
again on the policy's locked row and records it there as the policy's
``last_revision``: of two drafts racing for one number the second is
refused, and a number is never reused, even once its revision is deleted.
Drafting a revision changes no other write: only the revision its policy
adopts (`adopted_revision`) decides writes, through the policy lookup
(``scrud_django.workflow.workflow_policies_for``).

It also holds the rules a ``WorkflowPolicy`` write follows because of its
revisions: the revisioned form's (`validate_revisioned_policy`: a name, no
state fields, ``adopted`` naming one of its revisions), the server-owned
``last_revision`` (`check_last_revision`), and the delete refusals of a
policy with revisions and of an adopted revision
(`refuse_delete`). ``scrud_django.core.workflow.validate_policy_write`` runs
`check_type_and_context_kept` beside the revisioned form's rules to keep a
policy's type and context fixed."""

from collections.abc import Mapping

from django.core.exceptions import ImproperlyConfigured

from scrud_django.exceptions import (
    WorkflowPolicyInUseError,
    WorkflowPolicyInvalidError,
    WorkflowPolicyRevisionInUseError,
)
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource, ResourceType
from scrud_django.registration import ResourceRegistration
from scrud_django.workflow import (
    LEGACY_STATE_FIELDS,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_URI,
    WorkflowPolicy,
    domain_entries,
    is_domain_form,
    is_revisioned,
    state_fields_of,
)

# The detail of a refused PUT of a revision.
UNCHANGEABLE = "a WorkflowPolicyRevision cannot be changed; draft a new revision"
# The greatest primary key of a resource (``Resource``'s ``AutoField``, a
# 32-bit integer on every database), and its number of digits: a longer
# string of digits is no key (`_is_key`), and is never converted to an int.
MAX_KEY = 2**31 - 1
MAX_KEY_DIGITS = len(str(MAX_KEY))


def validate_revision_write(body: Mapping, stored: Resource | None, using: str) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, 400, with the reason as its
    ``detail``) a ``WorkflowPolicyRevision`` write `body` replacing the
    stored revision `stored` (every PUT: a revision cannot be changed), or
    drafting one (``None``) whose ``policy`` names no stored
    ``WorkflowPolicy`` in its ``rbac_context`` on database `using`
    (`policy_of_revision`) or one in neither form (`_check_drafts_taken`),
    whose state fields fail `WorkflowPolicy`'s checks, or whose
    ``revision`` is not the policy's next number (`next_revision`). It
    never changes `body`. The policy and the number are checked again
    under the lock (`record_revision`)."""
    if stored is not None:
        raise WorkflowPolicyInvalidError(UNCHANGEABLE)
    policy = policy_of_revision(body, using)
    _check_drafts_taken(policy)
    try:
        WorkflowPolicy(state_fields_of(body))
    except ImproperlyConfigured as e:
        raise WorkflowPolicyInvalidError(str(e)) from e
    _check_number(body, next_revision(policy))


def policy_of_revision(body: Mapping, using: str) -> Resource:
    """The stored ``WorkflowPolicy`` (on database `using`) whose key the
    revision `body`'s ``policy`` is, in `body`'s ``rbac_context`` (absent
    is the default context, ``""``), else `WorkflowPolicyInvalidError`
    naming ``policy`` and ``rbac_context``.

    A key is the policy's primary key written as `revisions_of` matches it
    (``str(pk)``: ``"007"`` is no key), so that every revision drafted is
    found as its policy's. A policy in another context is refused exactly
    as a key no policy has: the writer was authorized in the body's context
    only, and learns nothing of a policy elsewhere, not even that it
    exists."""
    key = body.get("policy")
    policy = None
    if _is_key(key):
        policy = (
            Resource.objects.using(using)
            .filter(pk=int(key), resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI)
            .first()
        )
    if policy is None or not _in_its_context(policy, body):
        raise _no_policy(key)
    return policy


def next_revision(policy: Resource) -> int:
    """The number of the next revision of the stored `policy`: its
    ``last_revision`` (the number of the last one drafted, which
    `record_revision` writes; absent or ``null``, 0) plus one. A
    ``last_revision`` that is not a non-negative int (a bool or a negative
    number included) is ``ImproperlyConfigured``."""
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


def adopted_revision(
    policy_pk: int, policy_body: Mapping, using: str
) -> Resource | None:
    """The revision of the stored ``WorkflowPolicy`` `policy_pk` that its
    content `policy_body` adopts, read on database `using`: the one of its
    revisions (`revisions_of`) in `policy_body`'s context whose
    ``revision`` is ``adopted``, both ints (a bool is no number). ``None``
    when ``adopted`` is absent or ``null``, or names none of them.

    The one rule of what a policy adopts: an API write's ``adopted`` must
    name one (`validate_revisioned_policy`), and the policy lookup
    (``scrud_django.workflow.workflow_policies_for``) applies the one it
    names. A revision stored past the API in another context is not one of
    its revisions: adopting it would apply it outside its context."""
    adopted = policy_body.get("adopted")
    if type(adopted) is not int:
        return None
    for revision in revisions_of(policy_pk, using):
        number = revision.content.get("revision")
        if (
            type(number) is int
            and number == adopted
            and _in_its_context(revision, policy_body)
        ):
            return revision
    return None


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
    was deleted, moved to another context, or put in neither form
    (`_check_drafts_taken`) since, is refused (`WorkflowPolicyInvalidError`),
    rolling the write back."""
    content = saved.content
    found = policy_of_revision(content, using)
    # Read again with its row locked: the latest committed content, whatever
    # the transaction read before (MySQL's repeatable read).
    policy = (
        Resource.objects.using(using).select_for_update().filter(pk=found.pk).first()
    )
    if policy is None or not _in_its_context(policy, content):
        # Deleted, or moved to another context, since its validation.
        raise _no_policy(content.get("policy"))
    _check_drafts_taken(policy)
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


def validate_revisioned_policy(
    body: Mapping, stored_pk: int | None, stored: Mapping | None, using: str
) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, naming the field) the
    ``WorkflowPolicy`` write `body` in the revisioned form
    (``scrud_django.workflow.is_revisioned``), replacing the stored policy
    `stored_pk` whose content is `stored` (both ``None`` for a create),
    unless it has no ``restrict_update`` (its revisions hold the state
    fields), its ``name`` is a non-empty string, and its ``adopted`` is
    absent, ``null`` or, on a PUT, the number of one of the policy's own
    revisions in its context on database `using` (`revisions_of`); a create
    adopts none, as no revision can name a policy not yet stored. It does not
    check that ``resource_type`` and ``rbac_context`` are kept: its caller,
    ``scrud_django.core.workflow.validate_policy_write``, runs
    `check_type_and_context_kept` for that. `stored` is unused (kept so the
    two checks share a signature). It never changes `body`."""
    _check_revisioned_fields(body, stored_pk, using)


def validate_domain_policy(
    body: Mapping, stored_pk: int | None, stored: Mapping | None, using: str
) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, naming the field) the
    ``WorkflowPolicy`` write `body` in the domain form
    (``scrud_django.workflow.is_domain_form``, #70) unless it has no
    ``resource_type`` (its ``domain`` names its types) and no state fields,
    its ``domain`` is a non-empty list of distinct strings each a type IRI
    registered on database `using` (``ResourceType``), claimed by code or
    governing an app's own model, or the prefix of a type family (stored or
    declared in code), and it passes the revisioned
    form's own checks (name, no ``restrict_update``, ``adopted``). It does not
    check that ``rbac_context`` is kept (`check_type_and_context_kept`).
    `stored` is unused (kept so the checks share a signature). It never
    changes `body`."""
    if "resource_type" in body:
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy has a domain or a resource_type, not both."
        )
    present = [field for field in LEGACY_STATE_FIELDS if field in body]
    if present:
        raise WorkflowPolicyInvalidError(
            "A domain WorkflowPolicy has no state fields of its own "
            f"({present[0]}); its revisions hold them."
        )
    domain = body.get("domain")
    if not isinstance(domain, list) or not domain:
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy's domain must be a non-empty list of type IRIs "
            f"and family prefixes, not {domain!r}."
        )
    for entry in domain:
        if not isinstance(entry, str) or not entry:
            raise WorkflowPolicyInvalidError(
                f"A WorkflowPolicy's domain entries are strings, not {entry!r}."
            )
    if len(set(domain)) != len(domain):
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy's domain names an entry more than once."
        )
    for entry in domain_entries(body):
        if not _is_domain_entry(entry, using):
            raise WorkflowPolicyInvalidError(
                f"The domain entry {entry!r} is neither a registered type IRI "
                "nor the prefix of a type family."
            )
    _check_revisioned_fields(body, stored_pk, using)


def _is_domain_entry(entry: str, using: str) -> bool:
    """Whether `entry` is a type IRI registered (a ``ResourceType`` row on the
    type database, claimed by code, or the IRI an app's own model is
    governed under, ``scrud_django.core.transitions.govern``) or a type
    family's prefix, stored or declared in code."""
    from scrud_django.core import families
    from scrud_django.core.transitions import governed_models
    from scrud_django.registration import claimed_iris

    if entry in claimed_iris() or governed_models(entry):
        return True
    if (
        ResourceType.objects.using(families._types_db(using))
        .filter(type_uri=entry)
        .exists()
    ):
        return True
    return entry in {family.prefix for family in families.all_families(using=using)}


def _check_revisioned_fields(body: Mapping, stored_pk: int | None, using: str) -> None:
    """The checks the revisioned and the domain forms share: no
    ``restrict_update``, a non-empty ``name`` and a valid ``adopted``."""
    if "restrict_update" in body:
        raise WorkflowPolicyInvalidError(
            "A revisioned WorkflowPolicy (one without initial_states, states "
            "and transitions) has no restrict_update; its revisions hold it."
        )
    name = body.get("name")
    if not isinstance(name, str) or not name:
        sent = f"not {name!r}" if "name" in body else "it is missing"
        raise WorkflowPolicyInvalidError(
            "A revisioned WorkflowPolicy (one without initial_states, states "
            f"and transitions) needs a name, a non-empty string; {sent}."
        )
    _check_adopted(body, stored_pk, using)


def check_type_and_context_kept(
    body: Mapping, stored_pk: int | None, stored: Mapping | None, using: str
) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, naming the field) a PUT of the
    stored ``WorkflowPolicy`` `stored_pk` (whose content is `stored`;
    ``None`` for a create, which is not refused) with the ``WorkflowPolicy``
    write `body` changing its ``resource_type`` or ``rbac_context`` while
    the policy is, or `body` makes it, revisioned
    (``scrud_django.workflow.is_revisioned``), or while it has revisions on
    database `using` (`revisions_of`), legacy or not: its revisions were
    drafted in its context, for its type, and would otherwise detach from
    it, or be adopted in another. A legacy policy without revisions may
    change both, as before. It never changes `body`."""
    if stored is None:
        return
    if is_domain_form(body) != is_domain_form(stored):
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy cannot change between the domain form (a "
            "domain) and the forms bound to one resource_type."
        )
    changed = [
        field
        for field, differs in (
            ("resource_type", body.get("resource_type") != stored.get("resource_type")),
            ("rbac_context", rbac_contexts_of(body) != rbac_contexts_of(stored)),
        )
        if differs
    ]
    if not changed:
        return
    if is_domain_form(body) or is_domain_form(stored):
        # A domain policy has no resource_type: only its context is fixed.
        changed = [field for field in changed if field == "rbac_context"]
        if not changed:
            return
    if is_revisioned(body) or is_revisioned(stored) or revisions_of(stored_pk, using):
        raise WorkflowPolicyInvalidError(
            f"The {changed[0]} of a WorkflowPolicy that is revisioned or has "
            "revisions cannot be changed."
        )


def check_last_revision(body: Mapping, stored: Mapping | None) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, naming it) a ``WorkflowPolicy``
    write `body` (of either form) that sets ``last_revision``, the number
    of the policy's last revision drafted, which only drafting a revision
    writes (`record_revision`): a create (`stored`, the stored content, is
    ``None``) that sends one, and a PUT that does not send it exactly as
    `stored` has it (left out when `stored` has none). It never changes
    `body`."""
    if stored is None:
        if "last_revision" in body:
            raise WorkflowPolicyInvalidError(
                "A WorkflowPolicy's last_revision is set by drafting its "
                "revisions; a new policy has none, so leave it out."
            )
        return
    sent, kept = body.get("last_revision"), stored.get("last_revision")
    if type(sent) is type(kept) and sent == kept:
        return
    raise WorkflowPolicyInvalidError(
        "A WorkflowPolicy's last_revision is set by drafting its revisions; "
        "send it as stored, unchanged (left out if it has none)."
    )


def refuse_delete(instance: Resource, using: str) -> None:
    """Refuse the delete of `instance`, read with its row locked under the
    ``WorkflowPolicy`` type lock on database `using`: a domain-form
    ``WorkflowPolicy`` a stored role's ``scrud_workflow`` grant names
    (`scrud_django.core.flows.roles_naming`; `WorkflowPolicyInUseError`,
    naming the roles' pks: change them first; role writes are scoped-rbac's
    and take no lock of ours), a ``WorkflowPolicy``
    with revisions (`revisions_of`; `WorkflowPolicyInUseError`, naming how
    many: delete them first), and the ``WorkflowPolicyRevision`` its policy
    adopts (`adopted_revision`, the rule the policy lookup applies;
    `WorkflowPolicyRevisionInUseError`: adopt another, or none, first).
    Revisions in any context count (`revisions_of`): one stored past the API
    in another context still blocks a policy's delete. Any other resource is
    not refused. Run by
    ``scrud_django.core.writes.destroy`` once the delete is authorized."""
    type_uri = instance.resource_type.type_uri
    if type_uri == WORKFLOW_POLICY_TYPE_URI:
        if isinstance(instance.content, Mapping) and is_domain_form(instance.content):
            # Imported here: `flows` imports this module.
            from scrud_django.core.flows import roles_naming

            roles = [role.pk for role in roles_naming(instance)]
            if roles:
                raise WorkflowPolicyInUseError(
                    "This WorkflowPolicy is named by the scrud_workflow grants "
                    f"of roles {roles}; change those roles before deleting it."
                )
        count = len(revisions_of(instance.pk, using))
        if count:
            revisions = "revision" if count == 1 else "revisions"
            raise WorkflowPolicyInUseError(
                f"This WorkflowPolicy has {count} {revisions}; delete its "
                "revisions before deleting it."
            )
    elif type_uri == WORKFLOW_POLICY_REVISION_TYPE_URI:
        content = instance.content
        if not isinstance(content, Mapping):
            return
        key, number = content.get("policy"), content.get("revision")
        if not _is_key(key) or type(number) is not int:
            return
        # Read after the type lock its caller holds: the latest committed.
        policy = (
            Resource.objects.using(using)
            .filter(pk=int(key), resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI)
            .first()
        )
        if policy is None or not isinstance(policy.content, Mapping):
            return
        # The revision the lookup applies, by the one rule of adoption: not
        # one of its number in another context, or a later one of it.
        in_effect = adopted_revision(policy.pk, policy.content, using)
        if in_effect is not None and in_effect.pk == instance.pk:
            raise WorkflowPolicyRevisionInUseError(
                f"Revision {number} is adopted by its WorkflowPolicy; adopt "
                "another revision, or none, before deleting it."
            )


def _check_adopted(body: Mapping, stored_pk: int | None, using: str) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, naming it) the revisioned
    policy `body`'s ``adopted`` unless it is absent, ``null``, or (a PUT of
    the stored policy `stored_pk`) the number of one of its revisions in
    `body`'s context on database `using`. A bool is no number."""
    adopted = body.get("adopted")
    if adopted is None:
        return
    if stored_pk is None:
        raise WorkflowPolicyInvalidError(
            "A new WorkflowPolicy adopts no revision (none can name it yet): "
            f"its adopted must be null or left out, not {adopted!r}. Draft a "
            "revision, then adopt it."
        )
    if adopted_revision(stored_pk, body, using) is not None:
        return
    raise WorkflowPolicyInvalidError(
        "A WorkflowPolicy's adopted must be the number of one of its revisions, "
        f"or null; not {adopted!r}."
    )


def _is_key(key) -> bool:
    """Whether `key` is a primary key as `revisions_of` matches it: its
    decimal digits, without leading zeros, at most `MAX_KEY`. A longer
    string of digits is not converted (Python refuses one over 4300
    digits)."""
    return (
        isinstance(key, str)
        and key.isascii()
        and key.isdigit()
        and len(key) <= MAX_KEY_DIGITS
        and key == str(int(key))
        and int(key) <= MAX_KEY
    )


def _in_its_context(stored: Resource, body: Mapping) -> bool:
    """Whether the stored resource `stored` (a policy, or a revision) is in
    exactly the contexts of `body` (a revision's, or a policy's)."""
    return rbac_contexts_of(stored.content) == rbac_contexts_of(body)


def _no_policy(key) -> WorkflowPolicyInvalidError:
    """The refusal of a revision whose ``policy``, `key`, names no stored
    ``WorkflowPolicy`` in its ``rbac_context``: the same whether no policy
    has the key or one has it in another context. It names the revision's
    own key, never anything of a stored policy."""
    sent = "it is missing" if key is None else f"not {key!r}"
    return WorkflowPolicyInvalidError(
        "A WorkflowPolicyRevision's policy must be the key of a stored "
        f"WorkflowPolicy in the revision's rbac_context; {sent}."
    )


def _check_drafts_taken(policy: Resource) -> None:
    """Refuse (`WorkflowPolicyInvalidError`) a draft of a revision of the
    stored `policy` unless it is revisioned
    (``scrud_django.workflow.is_revisioned``) or has all of the legacy state
    fields (`LEGACY_STATE_FIELDS`). A policy in neither form, stored past
    the API (no state fields, or some only, or content that is not an
    object), is the legacy form; its ``last_revision``, recorded by the
    draft (`record_revision`), would make one with no state fields
    revisioned, adopting nothing: in place of the empty policy refusing
    every write it governs, no workflow or the settings default, reported
    by no check. It must be put, in either form, first."""
    content = policy.content
    if is_revisioned(content):
        return
    have = content if isinstance(content, Mapping) else {}
    missing = [field for field in LEGACY_STATE_FIELDS if field not in have]
    if not missing:
        return
    raise WorkflowPolicyInvalidError(
        "A WorkflowPolicyRevision's policy must be revisioned or have all of "
        "initial_states, states and transitions; it is in neither form "
        f"(missing: {', '.join(missing)}). PUT the policy, in either form, "
        "before drafting a revision."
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
