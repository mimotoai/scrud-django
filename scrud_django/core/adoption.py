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
context (`stranded_resources`), then the rows in the context of each app's
own model governed under the type's IRI (`stranded_rows`;
``scrud_django.core.transitions.govern``), on the database the model is
written on, each read with its row locked, so that an update of one waits
for the adoption and is then decided under the policy it put in effect.
The rows on another database than the policy's are locked in a
transaction there that the save opens before the policy's and that ends
after it (``scrud_django.core.writes.enclosing``), so their locks are held
until the adoption has committed; the two databases do not commit
atomically (follow-up ``adoption-cross-database-commit``). A create of an
instance committing between the scan and the adoption's commit is not seen
(follow-up ``adoption-create-race``).

A refusal names every stranded instance, up to `STRANDED_CAP` of them, and
how many there are, whatever the adopter may read: an adoption is
administrative, as a ``TypeDefinition``'s schema check is.

A domain-form policy (a flow, #70, spec
``2026-12-16-workflow-policies-by-role-design`` §5) has no type or context
of its own to scan: its adoption checks the types in its domain now
(`domain_types`) in every context it is used in
(``scrud_django.core.flows.contexts_using``: the contexts the roles naming
it are assigned in, or every context holding such an instance when a
settings default or a role assigned in ``"*"`` names it), each instance
named with its ``type`` and ``context`` (`_check_domain_adoption`). It
also logs the properties its states and transition requirements read that
a domain type's schema lacks (`missing_properties`,
`missing_requirement_properties`, ``scrud_django.W022``)."""

import logging
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from itertools import chain

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, router, transaction
from django.db.models import Exists, OuterRef, Q
from django.urls import NoReverseMatch
from scoped_rbac.rbac_contexts import DEFAULT_CONTEXT

from scrud_django.core.flows import ALL_CONTEXTS, PREFIX_ENDINGS, contexts_using
from scrud_django.core.policy_revisions import adopted_revision
from scrud_django.core.transitions import (
    contexts_of,
    governed_iris,
    governed_models,
)
from scrud_django.exceptions import (
    WorkflowPolicyInvalidError,
    WorkflowRevisionStrandsError,
)
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource, ResourceContext, ResourceType
from scrud_django.models.resource import locking_by_key
from scrud_django.workflow import (
    WorkflowPolicy,
    default_workflow_policy_for,
    domain_entries,
    is_domain_form,
    is_revisioned,
    requirement_conditions,
    state_fields_of,
    undeclared_properties,
)

# The workflow's logger (`scrud_django.core.transitions`').
logger = logging.getLogger("scrud_django.workflow")

# The most stranded instances a refusal names (its ``count`` is them all).
STRANDED_CAP = 100
# The most rows one locking read of `stranded_resources` or `stranded_rows`
# locks (a query parameter each).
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
    are its type's resources there (`stranded_resources`), then the rows
    there of the app's own models governed under its type
    (`stranded_rows`, each model's on its own database, in the transaction
    there the save opened, ``scrud_django.core.writes.enclosing``, else in
    one of the check's own, holding their locks until it ends only), each
    instance once, however many of the policy's contexts it is in; the
    refusal names the first `STRANDED_CAP` of them, resources first, with
    links on the API serving `request` (none for a row), and counts them
    all. An ``adopted`` naming none of the
    policy's revisions now, under the lock (one deleted since the write's
    validation), is refused as the validation refuses it
    (`WorkflowPolicyInvalidError`), as is one naming a revision whose
    states do not pass the policy checks (stored past the API,
    ``scrud_django.E005``), naming it."""
    content = saved.content
    if is_domain_form(content):
        _check_domain_adoption(saved, prior, using, request=request)
        return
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
        adopting = f"Revision {number} of workflow policy {content.get('name')!r}"
        policy = _adopted_policy(saved, number, adopting, using)
    contexts = rbac_contexts_of(content)
    scans = [
        stranded_resources(type_uri, context, policy, using, request=request)
        for context in contexts
    ] + [stranded_rows(type_uri, context, policy) for context in contexts]
    stranded, count = _collect(scans, row_databases(type_uri), using)
    if not count:
        return
    raise WorkflowRevisionStrandsError(
        revision=number,
        count=count,
        stranded=stranded,
        detail=_detail(adopting, type_uri, contexts, count, stranded),
    )


def _adopted_policy(saved: Resource, number, adopting: str, using: str):
    """The revision `number` of the stored policy `saved`, compiled
    (`WorkflowPolicy`): refused (`WorkflowPolicyInvalidError`) when the
    policy has no such revision on `using` now, or when its states do not
    pass the policy checks, naming it (`adopting`)."""
    revision = adopted_revision(saved.pk, saved.content, using)
    if revision is None:
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy's adopted must be the number of one of its "
            f"revisions, or null; not {number!r}."
        )
    try:
        return WorkflowPolicy(
            state_fields_of(revision.content), resource=saved, revision=revision
        )
    except ImproperlyConfigured as e:
        raise WorkflowPolicyInvalidError(
            f"{adopting} (WorkflowPolicyRevision pk {revision.pk}) is invalid: {e}"
        ) from e


def _collect(scans, databases: set[str], using: str) -> tuple[list[dict], int]:
    """``(stranded, count)`` of the chained `scans`: each instance once (as
    its model, none for a resource, and key), the first `STRANDED_CAP`
    named, all counted. The governed rows' `databases` other than `using`
    the save did not enclose in a transaction are scanned in one of the
    scan's own."""
    stranded, count = [], 0
    with ExitStack() as unenclosed:
        # The save encloses the write in a transaction on each database of
        # the governed rows (`scrud_django.core.writes.save_checked`); one
        # it did not enclose (its type changed under the lock, a caller
        # saving past it) is scanned in a transaction of its own, which
        # holds the rows' locks until the scan ends only.
        for alias in databases - {using}:
            if not transaction.get_connection(alias).in_atomic_block:
                unenclosed.enter_context(transaction.atomic(using=alias))
        # An instance in several of the policy's contexts (a list
        # rbac_context, scrud_django.W001) is found in each: named and
        # counted once, as its model (none: a resource) and key.
        seen = set()
        for found in chain.from_iterable(scans):
            instance = (found.get("model"), found["key"])
            if instance in seen:
                continue
            seen.add(instance)
            count += 1
            if len(stranded) < STRANDED_CAP:
                stranded.append(found)
    return stranded, count


def domain_types(content: Mapping, using: str) -> list[str]:
    """The types in the domain of the domain-form ``WorkflowPolicy``
    content `content` now (#70), on database `using`: its entries in order,
    each family prefix (an entry ending in ``/`` or ``#``) expanded to the
    type IRIs under it, sorted, that a ``ResourceType`` row on `using` has,
    code claims, or an app's own model is governed under
    (``scrud_django.core.transitions.govern``); each IRI once. An entry
    that is a type IRI is kept as it is. A type added to a family later is
    in the domain from then on (`scrud_django.core.flows.covers`)."""
    from scrud_django.registration import claimed_iris

    entries = domain_entries(content)
    if any(entry.endswith(PREFIX_ENDINGS) for entry in entries):
        known = {
            *ResourceType.objects.using(using).values_list("type_uri", flat=True),
            *claimed_iris(),
            *governed_iris(),
        }
    else:
        known = set()
    found: dict[str, None] = {}
    for entry in entries:
        if not entry.endswith(PREFIX_ENDINGS):
            found[entry] = None
            continue
        if entry in known:
            found[entry] = None
        # As `scrud_django.core.flows.covers` reads a family entry.
        for type_iri in sorted(iri for iri in known if iri.startswith(entry)):
            found[type_iri] = None
    return list(found)


def domain_row_databases(content: Mapping, using: str) -> set[str]:
    """`row_databases` of each type in the domain of the domain-form
    content `content` (`domain_types`, on `using`)."""
    found: set[str] = set()
    for type_uri in domain_types(content, using):
        found |= row_databases(type_uri)
    return found


def _check_domain_adoption(saved: Resource, prior, using: str, *, request) -> None:
    """`check_adoption` of the domain-form ``WorkflowPolicy`` `saved` (#70,
    spec §5). An adoption of a revision (`adopts`; adopting none puts
    nothing in effect, so nothing is checked) is refused
    (`WorkflowRevisionStrandsError`) when an instance of a type in its
    domain now (`domain_types`) is in no state, or in several, of the
    revision, in a context the policy is used in (`contexts_using`: those
    the roles naming it are assigned in; every context holding an instance
    of a domain type when a settings default, or a role assigned in
    ``"*"``, names it, `_every_context`). The instances are scanned, locked
    and counted as a type-bound adoption's are, each named once, with its
    ``type`` and the first ``context`` it was found stranded in. Then, an
    adoption or a write changing the domain of a policy adopting a revision
    logs each property a state condition or transition requirement of it
    reads that a domain type's schema lacks (`missing_properties`,
    `missing_requirement_properties`, ``scrud_django.W022``)."""
    content = saved.content
    number = content.get("adopted")
    adopting_now = adopts(prior, content)
    domain_changed = not isinstance(prior, Mapping) or domain_entries(
        prior
    ) != domain_entries(content)
    if number is None or not (adopting_now or domain_changed):
        return
    urn = saved.urn or content.get("urn")
    adopting = f"Revision {number} of workflow policy {content.get('name')!r} ({urn})"
    policy = _adopted_policy(saved, number, adopting, using)
    types = domain_types(content, using)
    if adopting_now:
        used = contexts_using(saved)
        if used is ALL_CONTEXTS:
            contexts = _every_context(types, using)
        else:
            contexts = sorted(used)
        scans = [
            _tagged(
                stranded_resources(type_uri, context, policy, using, request=request),
                type_uri,
                context,
            )
            for type_uri in types
            for context in contexts
        ] + [
            _tagged(stranded_rows(type_uri, context, policy), type_uri, context)
            for type_uri in types
            for context in contexts
        ]
        stranded, count = _collect(scans, domain_row_databases(content, using), using)
        if count:
            raise WorkflowRevisionStrandsError(
                revision=number,
                count=count,
                stranded=stranded,
                detail=_domain_detail(
                    adopting,
                    used if used is ALL_CONTEXTS else contexts,
                    count,
                    stranded,
                ),
            )
    missing = [
        (type_uri, f"state {state!r}", name)
        for type_uri, state, name in missing_properties(policy.policy, types, using)
    ] + missing_requirement_properties(policy.policy, types, using)
    for type_uri, where, name in missing:
        logger.warning(
            "Revision %s of workflow policy %s (WorkflowPolicy pk %s): the "
            "condition of %s reads %r, which the JSON Schema of %s, a "
            "type in its domain, does not define: content of that type never "
            "meets it (scrud_django.W022).",
            number,
            urn,
            saved.pk,
            where,
            name,
            type_uri,
        )


def _tagged(scan: Iterator[dict], type_uri: str, context: str) -> Iterator[dict]:
    """Each instance `scan` finds, naming its `type_uri` and `context`."""
    for found in scan:
        yield {"type": type_uri, "context": context, **found}


def _every_context(types: list[str], using: str) -> list[str]:
    """The contexts, sorted, holding an instance of one of `types`: the
    contexts of their resources' ``ResourceContext`` rows on `using`, those
    a resource with no row names in its content, and those of the rows of
    the app's own models governed under them (their ``contexts_for``; one
    that raises adds none, and is found in whichever context is scanned,
    `stranded_rows`, the default context if none is)."""
    type_pks = [
        row.pk
        for row in ResourceType.objects.using(using).filter(type_uri__in=types)
        if row.type_uri in types
    ]
    contexts = set(
        ResourceContext.objects.using(using)
        .filter(resource__resource_type__in=type_pks)
        .values_list("rbac_context", flat=True)
        .distinct()
    )
    rows = ResourceContext.objects.filter(resource=OuterRef("pk"))
    for content in (
        Resource._base_manager.using(using)
        .filter(~Exists(rows), resource_type__in=type_pks)
        .values_list("content", flat=True)
    ):
        contexts.update(rbac_contexts_of(content))
    raised = False
    for type_uri in types:
        for model, governed in governed_models(type_uri):
            rows_of = model._default_manager.using(router.db_for_write(model))
            for row in rows_of.iterator(chunk_size=LOCK_BATCH_SIZE):
                try:
                    contexts.update(contexts_of(governed.contexts_for, row))
                except DatabaseError:
                    raise
                except Exception:
                    raised = True
    if raised and not contexts:
        contexts.add(DEFAULT_CONTEXT)
    return sorted(contexts)


def missing_properties(
    states: Mapping, types: list[str], using: str
) -> list[tuple[str, str, str]]:
    """``(type IRI, state, property)`` for each top-level property a state
    condition of `states` (a revision's state fields) reads
    (``scrud_django.workflow.undeclared_properties``: CEL selections on the
    content's top-level fields; what cannot be told is skipped) that the
    JSON Schema of a type of `types`, as stored on `using`, does not define
    (``rbac_context`` always allowed): types in order, then states
    (``initial_states``, then ``states``). A type whose schema is not
    stored there, or may allow other properties
    (``scrud_django.checks.schema_properties``), is not judged."""
    conditions = [
        (state, condition)
        for key in ("initial_states", "states")
        if isinstance(states.get(key), Mapping)
        for state, condition in states[key].items()
        if isinstance(condition, str)
    ]
    return _undeclared(conditions, types, using)


def missing_requirement_properties(
    states: Mapping, types: list[str], using: str
) -> list[tuple[str, str, str]]:
    """``(type IRI, where, property)`` for each property a transition
    requirement of `states` reads that a type's schema lacks, `where` naming
    the requirement (``scrud_django.workflow.requirement_conditions``), by
    the rules of `missing_properties`: types in order, then
    requirements."""
    return _undeclared(requirement_conditions(states), types, using)


def _undeclared(
    conditions: list[tuple[str, str]], types: list[str], using: str
) -> list[tuple[str, str, str]]:
    """``(type IRI, label, property)`` for each property a condition of the
    ``(label, condition)`` pairs `conditions` reads that the schema of a type
    of `types` on `using` lacks (`missing_properties`)."""
    from scrud_django.checks import schema_properties

    schemas: dict[str, object] = {}
    for type_uri, schema in (
        ResourceType.objects.using(using)
        .filter(type_uri__in=types, schema__isnull=False)
        .order_by("pk")
        .values_list("type_uri", "schema__content")
    ):
        schemas.setdefault(type_uri, schema)
    found = []
    for type_uri in types:
        properties = schema_properties(schemas.get(type_uri))
        if properties is None:
            continue
        properties.add("rbac_context")
        for label, condition in conditions:
            for name in undeclared_properties(condition, properties):
                found.append((type_uri, label, name))
    return found


def stranded_resources(
    type_uri: str, context: str, policy: WorkflowPolicy, using: str, *, request=None
) -> Iterator[dict]:
    """Each resource of the type `type_uri` in `context` on database
    `using` that is in no state, or in several, of `policy`
    (``WorkflowPolicy.matching_states`` of its content: content that is not
    a mapping, or lacks what a condition reads, is in none), in key order,
    as ``{"key": str, "href": str | None, "states": list[str]}``: its key,
    its detail URL on the API serving `request` (``None`` when none
    reverses, or that API version serves the type under no slug), and the
    names of the states it is in, sorted.

    The candidates are the resources of every ``ResourceType`` row of
    `type_uri` (an IRI may have several: follow-up
    ``type-registration-race``), each linked through its own row (the
    slug its item route finds it under), selected as
    ``scrud_django.workflow.stored_policies_in`` selects a context's
    policies: by their ``ResourceContext`` rows, and by
    their content when those rows may be stale (no row at all, a list
    ``rbac_context``, or one naming `context`). Their rows are then locked
    by key (``scrud_django.models.resource.locking_by_key``,
    `LOCK_BATCH_SIZE` at a time), and each is checked on its content as
    locked, its contexts compared again exactly (``rbac_contexts_of``)."""
    # An IRI may have several rows (follow-up ``type-registration-race``),
    # resources stored under any of them; compared again exactly (MySQL's
    # collations ignore case). Each resource is linked through its own row,
    # under which its item route finds it (as ``core.my_work`` links).
    type_rows = {
        row.pk: row
        for row in ResourceType.objects.using(using).filter(type_uri=type_uri)
        if row.type_uri == type_uri
    }
    if not type_rows:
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
        .filter(in_context, resource_type__in=list(type_rows))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for locked in locking_by_key(Resource, keys, using, batch_size=LOCK_BATCH_SIZE):
        for resource in locked:
            if context not in rbac_contexts_of(resource.content):
                continue
            states = policy.matching_states(resource.content, policy.state_expressions)
            if len(states) == 1:
                continue
            yield {
                "key": str(resource.pk),
                "href": _href(
                    type_rows[resource.resource_type_id], resource.pk, request
                ),
                "states": sorted(states),
            }


def row_databases(type_uri: str) -> set[str]:
    """The databases the rows of the app's own models governed under the
    type `type_uri` are written on (``router.db_for_write`` of each model
    ``scrud_django.core.transitions.governed_models`` answers), where
    `stranded_rows` scans and locks them."""
    return {router.db_for_write(model) for model, _ in governed_models(type_uri)}


def stranded_rows(
    type_uri: str, context: str, policy: WorkflowPolicy
) -> Iterator[dict]:
    """Each row of an app's own model governed under the type `type_uri`
    (``scrud_django.core.transitions.governed_models``: the registration
    deciding its checked writes), on the database the model is written on
    (``router.db_for_write``, `row_databases`), that is in `context` and
    in no state, or in several, of `policy`, model by model, in key order,
    as ``{"model": str, "key": str, "href": None, "states": list[str]}``:
    its model's label (``app_label.Model``), its key, no link (the core
    cannot reverse an app's hand-written routes), and the names of the
    states its ``state_of`` is in, sorted. A row whose ``state_of`` or
    ``contexts_for`` raises (a ``contexts_for`` giving no ``str`` contexts
    included, as a write's check refuses it, ``contexts_of``) could not be
    written either: it is stranded in no state, with ``"error"``, the
    exception's class name, and the exception is logged (a warning on
    ``scrud_django.workflow``, with its traceback). A database error is
    raised, not reported. A row
    in no context (``contexts_for`` gives none) is under the settings
    default only and is not checked.

    Own models have no context index: the keys come from a scan of each
    model's rows through its ``_default_manager`` (so a row its filter
    hides is not checked), kept when their ``contexts_for`` includes
    `context` (or raises); the rows are then locked by key (in the caller's
    transaction on the model's database, `check_adoption`) and read again
    through its ``_base_manager``
    (``scrud_django.models.resource.locking_by_key``, `LOCK_BATCH_SIZE` at a
    time: the model's table alone, no joins, no ``select_related`` or
    annotation of the default manager), and each is checked on the row as
    locked, its contexts read again. So ``state_of`` and ``contexts_for``
    must not rely on the default manager's annotations: the locked row has
    none (one read raises ``AttributeError``, and the row is stranded with
    it); a related row the default manager would join is loaded lazily, a
    query each."""
    for model, governed in governed_models(type_uri):
        using = router.db_for_write(model)
        rows = model._default_manager.using(using)
        keys = [
            row.pk
            for row in rows.iterator(chunk_size=LOCK_BATCH_SIZE)
            if _row_in_context(governed, row, context)
        ]
        for locked in locking_by_key(model, keys, using, batch_size=LOCK_BATCH_SIZE):
            for row in locked:
                try:
                    if context not in contexts_of(governed.contexts_for, row):
                        continue
                    content = governed.state_of(row)
                except DatabaseError:
                    raise
                except Exception as error:
                    logger.warning(
                        "Adopting a policy for %s: the governed row %s pk %s "
                        "could not be checked in context %r (its contexts_for "
                        "or state_of raised); it is stranded.",
                        type_uri,
                        model._meta.label,
                        row.pk,
                        context,
                        exc_info=True,
                    )
                    states, failed = [], type(error).__name__
                else:
                    states = policy.matching_states(content, policy.state_expressions)
                    if len(states) == 1:
                        continue
                    failed = None
                found = {
                    "model": model._meta.label,
                    "key": str(row.pk),
                    "href": None,
                    "states": sorted(states),
                }
                if failed is not None:
                    found["error"] = failed
                yield found


def _row_in_context(governed, row, context) -> bool:
    """Whether `governed`'s ``contexts_for`` of `row` includes `context`, or
    raises (other than a database error): such a row is decided once
    locked."""
    try:
        return context in contexts_of(governed.contexts_for, row)
    except DatabaseError:
        raise
    except Exception:
        return True


def _href(resource_type, key, request) -> str | None:
    """The detail URL of `resource_type`'s item `key` on the API serving
    `request`, or ``None`` when none reverses (``NoReverseMatch``) or the
    API version serving it serves the type under no slug
    (``LookupError``)."""
    from scrud_django.core.urls import type_reverse

    try:
        return type_reverse(resource_type, "detail", key=key, request=request)
    except (NoReverseMatch, LookupError):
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


def _domain_detail(adopting, contexts, count, stranded) -> str:
    """A domain-form adoption's refusal ``detail``: what `adopting` leaves
    stranded in `contexts` (or `ALL_CONTEXTS`), `count` instances, naming
    those of `stranded` with their type and context."""
    instances = "resource" if count == 1 else "resources"
    if contexts is ALL_CONTEXTS:
        where = (
            "every context (a settings default, or a role assigned in '*', "
            "names the policy)"
        )
    else:
        where = "context" if len(contexts) == 1 else "contexts"
        where += " " + ", ".join(map(repr, contexts))
    named = ", ".join(
        f"{_name(found)} ({found['type']} in {found['context']!r})"
        for found in stranded
    )
    if count > len(stranded):
        named += f", and {count - len(stranded)} more"
    return (
        f"{adopting} leaves {count} {instances} of its domain in {where} in no "
        f"state or in several: {named}."
    )
