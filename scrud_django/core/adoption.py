"""The stranded-instance check of an adoption (#62, spec
``2026-12-11-workflow-policy-revisions-design`` §3).

A revisioned ``WorkflowPolicy`` is in effect as the revision it adopts
(``scrud_django.workflow.workflow_policies_for``), or, adopting none, as its
type's settings default. A write of it that changes what it adopts
(`adopts`: another revision, none, or the conversion of a legacy policy) is
an adoption, and is refused (`WorkflowRevisionStrandsError`, 409) when an
instance of the policy's type in its context would be in no state, or in
several, of the policy it puts in effect: its next write would be refused
whatever it changed. No check is made when un-adopting leaves no settings
default in effect.

The check (`check_adoption`) runs in the policy's save, in the write's
transaction, under the ``WorkflowPolicy`` type lock
(``scrud_django.core.writes.serialized_policy_save``), for every user,
superusers included: it is an integrity check, not workflow authorization.
Server-side writes (``ResourceRegistration``) skip it, as they skip a
policy's validation. The instances are the type's resources in the
context (`stranded_resources`), read with their rows locked, so that an
update of one waits for the adoption and is then decided under the policy it
put in effect. A create of an instance committing between the scan and the
adoption's commit is not seen (follow-up ``adoption-create-race``).

A refusal names every stranded instance, up to `STRANDED_CAP` of them, and
how many there are, whatever the adopter may read: an adoption is
administrative, as a ``TypeDefinition``'s schema check is."""

from collections.abc import Iterator, Mapping

from django.db.models import Exists, OuterRef, Q
from django.urls import NoReverseMatch
from scoped_rbac.rbac_contexts import DEFAULT_CONTEXT

from scrud_django.core.policy_revisions import adopted_revision
from scrud_django.exceptions import (
    WorkflowPolicyInvalidError,
    WorkflowRevisionStrandsError,
)
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource, ResourceContext, ResourceType
from scrud_django.workflow import (
    WorkflowPolicy,
    default_workflow_policy_for,
    is_revisioned,
    state_fields_of,
)

# The most stranded instances a refusal names (its ``count`` is them all).
STRANDED_CAP = 100
# The most rows one locking read of `stranded_resources` locks (a query
# parameter each).
LOCK_BATCH_SIZE = 1000


def adopts(prior: Mapping | None, saved: Mapping) -> bool:
    """Whether the ``WorkflowPolicy`` content `saved`, replacing `prior`
    (``None`` for a create), is an adoption: `saved` is in the revisioned
    form (``scrud_django.workflow.is_revisioned``) and its ``adopted``
    differs from `prior`'s (absent counting as ``null``, a bool as no
    number), a `prior` in the legacy form counting as different whatever
    `saved` adopts: converting it puts its revisions' states, or the
    settings default, in effect in place of its own."""
    if not isinstance(saved, Mapping) or not is_revisioned(saved):
        return False
    if prior is None:
        prior = {}
    elif not isinstance(prior, Mapping) or not is_revisioned(prior):
        return True
    before, after = prior.get("adopted"), saved.get("adopted")
    return not (type(before) is type(after) and before == after)


def check_adoption(
    saved: Resource, prior: Mapping | None, using: str, *, request=None
) -> None:
    """Refuse (`WorkflowRevisionStrandsError`) the ``WorkflowPolicy``
    `saved`, just saved on database `using` replacing the content `prior`
    (``None`` for a create), when it is an adoption (`adopts`) that leaves
    an instance of its type in its context in no state or in several of the
    policy it puts in effect: the revision it adopts, compiled, or, adopting
    none, the settings default for its type (none: no check). The instances
    are its type's resources there (`stranded_resources`); the refusal
    names the first `STRANDED_CAP` of them, with links on the API serving
    `request`, and counts them all. An ``adopted`` naming none of the
    policy's revisions now, under the lock (one deleted since the write's
    validation), is refused as the validation refuses it
    (`WorkflowPolicyInvalidError`)."""
    content = saved.content
    if not adopts(prior, content):
        return
    type_uri = content.get("resource_type")
    number = content.get("adopted")
    if number is None:
        policy = default_workflow_policy_for(type_uri)
        if policy is None:
            return
        adopting = f"The settings default for {type_uri}"
    else:
        revision = adopted_revision(saved.pk, content, using)
        if revision is None:
            raise WorkflowPolicyInvalidError(
                "A WorkflowPolicy's adopted must be the number of one of its "
                f"revisions, or null; not {number!r}."
            )
        policy = WorkflowPolicy(
            state_fields_of(revision.content), resource=saved, revision=revision
        )
        adopting = f"Revision {number} of workflow policy {content.get('name')!r}"
    contexts = rbac_contexts_of(content)
    stranded, count = [], 0
    for context in contexts:
        for found in stranded_resources(
            type_uri, context, policy, using, request=request
        ):
            count += 1
            if len(stranded) < STRANDED_CAP:
                stranded.append(found)
    if not count:
        return
    raise WorkflowRevisionStrandsError(
        revision=number,
        count=count,
        stranded=stranded,
        detail=_detail(adopting, type_uri, contexts, count, stranded),
    )


def stranded_resources(
    type_uri: str, context: str, policy: WorkflowPolicy, using: str, *, request=None
) -> Iterator[dict]:
    """Each resource of the type `type_uri` in `context` on database
    `using` that is in no state, or in several, of `policy`
    (``WorkflowPolicy.matching_states`` of its content: content that is not
    a mapping, or lacks what a condition reads, is in none), in key order,
    as ``{"key": str, "href": str | None, "states": list[str]}``: its key,
    its detail URL on the API serving `request` (``None`` when none
    reverses), and the names of the states it is in, sorted.

    The candidates are selected as ``scrud_django.workflow.stored_policies_in``
    selects a context's policies: by their ``ResourceContext`` rows, and by
    their content when those rows may be stale (no row at all, a list
    ``rbac_context``, or one naming `context`). Their rows are then locked
    by key (``select_for_update``, `LOCK_BATCH_SIZE` at a time, never
    through a join, so that MySQL locks no ``ResourceType`` row), and each
    is checked on its content as locked, its contexts compared again
    exactly (``rbac_contexts_of``)."""
    resource_type = ResourceType.objects.using(using).filter(type_uri=type_uri).first()
    if resource_type is None:
        return
    rows = ResourceContext.objects.filter(resource=OuterRef("pk"))
    in_context = Exists(rows.filter(rbac_context=context)) | ~Exists(rows)
    # A list (as JSON text; a string starting with "[" too).
    in_context |= Q(content__rbac_context__startswith="[")
    in_context |= Q(content__rbac_context=context)
    if context == DEFAULT_CONTEXT:
        in_context |= Q(content__rbac_context__isnull=True)
        in_context |= Q(content__rbac_context=None)
    keys = list(
        Resource._base_manager.using(using)
        .filter(in_context, resource_type=resource_type)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for start in range(0, len(keys), LOCK_BATCH_SIZE):
        locked = (
            Resource._base_manager.using(using)
            .filter(pk__in=keys[start : start + LOCK_BATCH_SIZE])
            .order_by("pk")
            .select_for_update()
        )
        for resource in locked:
            if context not in rbac_contexts_of(resource.content):
                continue
            states = policy.matching_states(resource.content, policy.state_expressions)
            if len(states) == 1:
                continue
            yield {
                "key": str(resource.pk),
                "href": _href(resource_type, resource.pk, request),
                "states": sorted(states),
            }


def _href(resource_type, key, request) -> str | None:
    """The detail URL of `resource_type`'s item `key` on the API serving
    `request`, or ``None`` when none reverses."""
    from scrud_django.core.urls import type_reverse

    try:
        return type_reverse(resource_type, "detail", key=key, request=request)
    except NoReverseMatch:
        return None


def _detail(adopting, type_uri, contexts, count, stranded) -> str:
    """The refusal's ``detail``: what `adopting` leaves stranded, of
    `type_uri` in `contexts`, `count` instances, naming those of
    `stranded`."""
    instances = "resource" if count == 1 else "resources"
    where = "context" if len(contexts) == 1 else "contexts"
    named = ", ".join(_name(found) for found in stranded)
    if count > len(stranded):
        named += f", and {count - len(stranded)} more"
    return (
        f"{adopting} leaves {count} {instances} of {type_uri} in {where} "
        f"{', '.join(map(repr, contexts))} in no state or in several: {named}."
    )


def _name(found: Mapping) -> str:
    """A stranded instance as the detail names it: its key, after its model
    when it names one (an app's own model's row)."""
    model = found.get("model")
    return found["key"] if model is None else f"{model} {found['key']}"
