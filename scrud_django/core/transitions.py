"""The workflow transitions ``scrud_post_save`` reports, on plain mappings and
a type IRI: `ResourceMixin` (a ``Resource``) and an app's own models both
compute them here, so a resource and an own model report the same way.

An app's own model is governed by a workflow once it is recorded with
`govern` (``scrud_django.ninja.workflow_check`` does it): a save of it that
skips the workflow check, any save but the toolkit's (`checked_save`), is
logged as a resource's is (`log_skipped_check`), not refused.
"""

import logging
import threading
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Model
from django.db.models.signals import post_save, pre_save
from scoped_rbac import access

from scrud_django.core.decisions import (
    WORKFLOW_ERRORS,
    ContextDecision,
    NullContent,
    WorkflowDecision,
    concerned_policies,
    context_transition,
    is_entering,
    normalized_contexts_after,
    snapshot_prior,
)
from scrud_django.core.signals import acting_user
from scrud_django.core.versions import audit_label, check_version_label
from scrud_django.workflow import WorkflowAmbiguousStateError

# `WORKFLOW_ERRORS` is defined in `scrud_django.core.decisions` and stays
# importable from here.

# The workflow errors of saves that skipped the ``WorkflowValidator``.
logger = logging.getLogger("scrud_django.workflow")

# Deprecated: the earlier name of `WorkflowDecision`, which
# `transitions_between` returns (no longer a ``NamedTuple``: it neither
# unpacks nor has ``_replace``). Kept importable for a later release.
Transitions = WorkflowDecision


def contexts_of(contexts_for: Callable[[Model], Sequence[str]], obj: Model) -> list:
    """``contexts_for(obj)``, a governed model's contexts, as a list, read as
    scoped-rbac's checks read them (``access.as_contexts``): a bare ``str``
    is one context, never split into its characters, so the workflow check
    picks the policies of the context the RBAC checks see. Fails closed: a
    ``contexts_for`` giving anything but a ``str`` or an iterable of
    ``str`` (``None``, a number, a model instance, a lazy string, an
    iterable holding another value), which no check could read as the
    contexts meant, is a ``TypeError`` naming the model. A ``contexts_for``
    gives no contexts as ``[]``. A ``str`` is told by its type, as
    scoped-rbac's ``context_name`` tells it (a subclass is one; an object
    passing as one, a ``SimpleLazyObject``, is not). An item ``None`` is
    let through: scoped-rbac's default ``object_contexts`` gives
    ``[obj.rbac_context]``, ``[None]`` for a nullable column without a
    value, which its checks read as naming no context (only a grant in
    every context reaches it) and the workflow check as the settings
    default's context ``None``."""
    given = contexts_for(obj)
    # None stays None; a value that is not iterable (a number, an object)
    # or is lazy comes back as itself, one context, which is no str.
    contexts = access.as_contexts(given)
    if contexts is None:
        found = [given]
    else:
        found = [c for c in contexts if c is not None and not issubclass(type(c), str)]
    if found:
        # The value itself (one context, as_contexts read it) or an item.
        bad = found[0]
        held = "" if bad is given else f" holding {type(bad).__name__}"
        raise TypeError(
            f"contexts_for of {type(obj)._meta.label} gave "
            f"{type(given).__name__}{held}: it must give a str (one context) "
            "or an iterable of str."
        )
    return contexts


def transition_in(
    policy, prior, proposed, *, entering: bool = False, leaving: bool = False
):
    """``(TransitionData or None, workflow error or None)``: a save of
    `proposed` under the `policy` (a workflow) in a context the content
    `entering` moves into, `leaving` moves out of, or else stays in, from
    `prior` (``None``: a create; `NULL_CONTENT`: stored content that is JSON
    null, in no state), as `scrud_django.core.decisions.context_transition`
    computes it for the workflow check: a context the content leaves is the
    transition there from `prior`, flagged ``leaving``. An invalid
    transition (from stored content in no state, too), a create (or move
    in) whose content is in no initial state
    (``WorkflowInvalidInitialStateError``) and content that meets the
    conditions of more than one state (``WorkflowAmbiguousStateError``) are
    reported as ``None`` with the error, never raised."""
    try:
        data = context_transition(
            policy, prior, proposed, entering=entering, leaving=leaving
        )
        return data, None
    except WORKFLOW_ERRORS as error:
        # Workflow validation is the workflow check's: the error is
        # reported, not raised.
        return None, error


def transitions_between(
    type_iri: str,
    *,
    prior: Mapping | NullContent | None,
    proposed: Mapping,
    contexts_before: Sequence[str],
    contexts_after: Sequence[str | None],
    stored_pk: object | None = None,
    actor: object | None = None,
) -> WorkflowDecision:
    """The `WorkflowDecision` (``checked=False``) of a save of a `type_iri`
    that skipped the workflow check, which ``scrud_post_save`` reports, by
    `actor` (``None``: the user `scrud_django.core.signals.acting_as` names,
    else unknown) of the stored resource `stored_pk`
    (``None``: a create) from `prior` (the stored content; ``None``: a
    create, or a row not on the database written to; `NULL_CONTENT`: stored
    content that is JSON null, an update from no state) to `proposed`, in
    the contexts `contexts_before` (the stored content's) and
    `contexts_after` (the proposed content's; a write in neither is in
    ``None``, the settings default, `normalized_contexts_after`, as the
    workflow check decides it):

    - ``transition_data``, and ``transition_error``, the workflow error that
      made it ``None`` (an invalid transition, or content that meets the
      conditions of more than one state, which a write that skipped the
      workflow check still saves), else ``None``;
    - ``transitions``, a read-only mapping (``MappingProxyType``): for each
      context the stored content or the proposed content is in (stored ones
      first, as the workflow check checks them) where a policy applies
      (`scrud_django.core.decisions.concerned_policies`), the write there.
      (A ``None`` context, for a write in no context before or after, is
      reported with the settings default, as the workflow check checks it:
      for a resource it is defensive; an own model's ``contexts_for`` may
      give none.) A context it stays in: the
      transition under its policy (``None`` if invalid); one it enters (or
      a create's): its ``__INITIALIZE__`` (``None`` if the content is in no
      initial state there); one it leaves: the transition there from the
      stored content, as for one it stays in, flagged ``leaving`` (``None``
      if invalid, from stored content in no state there too); ``None`` in
      any of them where the state is ambiguous. A context without a policy
      is left out;
    - ``errors``, context -> the workflow error that made its
      ``transitions`` entry ``None``.

    Each context is computed as the workflow check computes it
    (`transition_in`, `scrud_django.core.decisions.is_entering`), so that a
    checked and an unchecked write of the same content decide alike, a
    context it leaves included. Each context's policy is read once."""
    if actor is None:
        actor = acting_user()
    stored_contexts = list(contexts_before)
    contexts = normalized_contexts_after(stored_contexts, contexts_after)
    entries = []
    for context, policy, leaving in concerned_policies(
        type_iri, contexts_before=stored_contexts, contexts_after=contexts
    ):
        entering = is_entering(context, prior=prior, contexts_before=stored_contexts)
        data, error = transition_in(
            policy, prior, proposed, entering=entering, leaving=leaving
        )
        entries.append(
            ContextDecision(
                context=context,
                policy=policy.reference,
                transition=data,
                error=error,
                entering=entering,
                leaving=leaving,
            )
        )
    return WorkflowDecision(
        type_iri=type_iri,
        stored_pk=stored_pk,
        actor=actor,
        checked=False,
        prior=snapshot_prior(prior),
        proposed=proposed,
        contexts_after=contexts,
        contexts=entries,
        api_label=audit_label(),
    )


def log_skipped_check(errors: Mapping, *, subject: str, type_iri: str) -> None:
    """Log each workflow error of `errors` (context -> error, from
    `transitions_between`) as a WARNING on the ``scrud_django.workflow``
    logger. An API write passed the ``WorkflowValidator`` and has none; a save
    that skipped it (the admin, server code) would otherwise be invalid
    silently in every context but the one ``transition_error`` reports.
    `subject` names what was saved ("resource pk 7")."""
    for context, error in errors.items():
        logger.warning(
            "Saving %s of %s skipped the workflow check, which "
            "it fails in context %r (policy %r): %s (prior state %r, "
            "proposed state %r%s).",
            subject,
            type_iri,
            context,
            error.policy,
            error.message,
            error.prior_state,
            error.proposed_state,
            (
                f", matching states {error.matching_states!r}"
                if isinstance(error, WorkflowAmbiguousStateError)
                else ""
            ),
        )


def log_overrides(decision: WorkflowDecision, *, subject: str) -> None:
    """Log each context where `decision` is a superuser's override of the
    policy (`WorkflowDecision.overrides`) as a WARNING on the
    ``scrud_django.workflow`` logger: the policy that would have refused the
    write and why. `subject` names what was saved ("resource pk 7")."""
    for context in decision.overrides:
        entry = decision.get(context)
        error = entry.overridden
        logger.warning(
            "Saving %s of %s overrode the workflow policy in context %r "
            "(policy %r), a superuser's write it would refuse: %s "
            "(prior state %r, proposed state %r%s).",
            subject,
            decision.type_iri,
            context,
            entry.policy,
            error.message,
            error.prior_state,
            error.proposed_state,
            (
                f", matching states {error.matching_states!r}"
                if isinstance(error, WorkflowAmbiguousStateError)
                else ""
            ),
        )


class Governed(NamedTuple):
    """A governed model's entry in the registry (`govern`)."""

    # The model's type IRI: its policies' ``resource_type``.
    iri: str
    # The content its workflow reads, of an instance.
    state_of: Callable[[Model], Mapping]
    # The contexts an instance is in.
    contexts_for: Callable[[Model], Sequence[str]]
    # What the state was built from, as the caller gave it (the ``state_of``
    # callable, or the ``schema_out`` class whose JSON it is): two
    # registrations read one state when their sources and `contexts_for`
    # are equal, whatever `state_of` wraps them in.
    source: object = None

    def same_state(self, other: "Governed") -> bool:
        """Whether `other` reads the state `self` reads: the same IRI,
        `source` and `contexts_for` (``==``)."""
        return (self.iri, self.source, self.contexts_for) == (
            other.iri,
            other.source,
            other.contexts_for,
        )


# The governed models: model class -> `Governed`. The receivers `govern`
# connects read it at each save, so a model no longer in it is left alone.
_GOVERNED: dict[type[Model], Governed] = {}

# The registrations of the models an API version governs (`govern` with a
# ``label``): model class -> version label (``None`` for an unversioned
# registration once the model has a versioned one) -> its `Governed`, in
# the order the versions first registered it. The first governs
# (`_GOVERNED`); a version registering again (its URLconf imported twice)
# replaces its own entry.
_SERVED_BY: dict[type[Model], dict[str | None, Governed]] = {}

# The registrations that read another state than the one governing their
# model (`Governed.same_state`): model class -> version label -> its
# `Governed`, in `_SERVED_BY`'s order. Each is ``scrud_django.E017``
# (`state_conflicts`); none governs.
_CONFLICTS: dict[type[Model], dict[str | None, Governed]] = {}

# Held over a versioned registration's read-modify-write of the
# registries (`_register_version`, which reads `_SERVED_BY` again under it)
# and over a version's reset (`_forget_version`), so that URLconfs imported
# concurrently lose none.
_VERSIONED_LOCK = threading.Lock()

# The models whose saves are the toolkit's own (`checked_save`) in this
# context (thread, task).
_CHECKED: ContextVar[frozenset[type[Model]]] = ContextVar(
    "scrud_django_checked_saves", default=frozenset()
)

# The attribute a governed instance's pre-save stashes ``(iri,
# WorkflowDecision)`` under for its post-save.
_PENDING = "_scrud_governed_transitions"


def govern(
    model: type[Model],
    iri: str,
    *,
    state_of: Callable[[Model], Mapping],
    contexts_for: Callable[[Model], Sequence[str]],
    source: object = None,
    label: str | None = None,
) -> None:
    """Record `model` (an app's own model, not a resource) as governed by
    the workflow policies of the type `iri`: the content they read of an
    instance is `state_of` it, its contexts `contexts_for` it. A save of it
    outside `checked_save` (the admin, server code) skipped the workflow
    check: it is saved, and each context where it is invalid is logged as a
    WARNING on the ``scrud_django.workflow`` logger (`log_skipped_check`),
    as a resource's is; an instance in no context (`contexts_for` gives
    none) is checked under the settings default, in context ``None``, as
    the workflow check applies it. Its pre-save and post-save receivers are
    connected once per model. `state_of` and `contexts_for` must not raise:
    an exception fails the save, as a resource's transition computation
    does. `source` is what `state_of` was built from, as the caller gave it
    (default `state_of` itself): ``workflow_check`` passes its ``state_of``
    or its ``schema_out`` class.

    A model has one type: governing it under another IRI is
    ``ImproperlyConfigured``. Under the same IRI again:

    * Unversioned (`label` ``None``, and no version has governed the
      model): the last registration replaces the callables (a URLconf
      imported twice), as it always has.
    * Versioned (`label`, the API version's label, or a registration of a
      model a version already governs): a model served by several versions
      is governed by one canonical state, the first registration's. A
      later one whose `source` and `contexts_for` equal (``==``) the
      first's changes nothing; any other is recorded as a conflict
      (`_CONFLICTS`, ``scrud_django.E017``) and does not replace it. A
      version registering again (its URLconf imported twice) replaces its
      own registration with the same state only, compared by value as a
      type's hooks are (`_same_registration`; ``ImproperlyConfigured``
      otherwise, nothing recorded), and its conflict is decided again.

    A `label` no version could have is a ``ValueError``
    (``core.versions.check_version_label``), and a `model` that is not a
    Django model class a ``TypeError``, each checked first (the label
    first), nothing recorded."""
    is_model = isinstance(model, type) and issubclass(model, Model)
    shown = model._meta.label if is_model else repr(model)
    check_version_label(label, what=f"govern({shown})")
    if not is_model:
        raise TypeError(
            f"govern({shown}, {iri!r}): the model must be a Django model class."
        )
    if source is None:
        source = state_of
    entry = Governed(iri, state_of, contexts_for, source)
    governed = _GOVERNED.get(model)
    served = _SERVED_BY.get(model)
    first = next(iter(served.values())) if served else governed
    if first is not None and first.iri != iri:
        raise ImproperlyConfigured(
            f"{model._meta.label} is governed as {first.iri!r}; it cannot "
            f"also be governed as {iri!r}."
        )
    # The IRI check above and the choice of branch read the registries
    # before `_VERSIONED_LOCK` is taken. The unversioned branch is
    # deliberately unlocked, as it always was (last registration wins).
    if label is None and served is None:
        _GOVERNED[model] = entry
    else:
        with _VERSIONED_LOCK:
            _register_version(model, entry, label)
    uid = f"scrud_django.governed.{model._meta.label}"
    pre_save.connect(_governed_pre_save, sender=model, dispatch_uid=uid)
    post_save.connect(_governed_post_save, sender=model, dispatch_uid=uid)


def _register_version(model, entry, label):
    """`govern`'s versioned registration of `entry` for `label`, under
    `_VERSIONED_LOCK`: ``ImproperlyConfigured``, and nothing recorded, when
    the version `label` registered the model before with another state
    (`_same_registration`), as every route of the version, whichever
    URLconf built it, checks its writes with the governing one."""
    served = _SERVED_BY.get(model)
    earlier = None if served is None or label is None else served.get(label)
    if earlier is not None and not _same_registration(earlier, entry):
        raise ImproperlyConfigured(
            f"The API version {label!r} governs {model._meta.label} again "
            "with another state (state_of or schema_out, or contexts_for) "
            "than it registered before: the writes of every route of the "
            "version, whichever URLconf built it, would be checked with it. "
            "A label's declaration is fixed for the process: register the "
            "same state (compared by value, as a type's hooks are: the same "
            "code, closed-over values and defaults; a schema_out class the "
            "same class), or give the other declaration a label of its own."
        )
    if served is None:
        # Governed unversioned so far: that registration is the first.
        governed = _GOVERNED.get(model)
        served = _SERVED_BY[model] = {} if governed is None else {None: governed}
    served[label] = entry
    _settle(model, served)


def _same_registration(earlier: Governed, entry: Governed) -> bool:
    """Whether `entry`, a version's registration of a model it registered
    before as `earlier`, reads the same state, compared by value as a
    type's hooks are (``core.types._same_hook_code``: the same code,
    closed-over values and defaults, a bound method's object, all compared
    type-strictly: ``1`` is not ``True``): its `contexts_for`, and its
    `source` when both are functions (a ``schema_out`` class is compared
    with ``==``). A URLconf imported again, or a second URLconf building the
    version alike, builds new, equal functions. (``scrud_django.E017``,
    across versions, compares `Governed.same_state`.)"""
    # Imported here: core.types imports what imports this module
    # (scrud_django.mixins.resource_mixin).
    from scrud_django.core.types import _same_hook_code

    def functions(*found):
        return all(isinstance(x, types.FunctionType | types.MethodType) for x in found)

    old_source, new_source = earlier.source, entry.source
    same_source = (
        _same_hook_code(old_source, new_source)
        if functions(old_source, new_source)
        else old_source is new_source or old_source == new_source
    )
    return (
        earlier.iri == entry.iri
        and same_source
        and _same_hook_code(earlier.contexts_for, entry.contexts_for)
    )


def _settle(model, served):
    """Decide again which of `model`'s registrations `served` (its
    `_SERVED_BY` entry) governs it, and which conflict: the first governs.
    With none left, `model` is no longer governed; with only an unversioned
    one, it is governed unversioned, as before versions."""
    if not served or list(served) == [None]:
        # The conflicts first: `state_conflicts` reads `_SERVED_BY` of each.
        _CONFLICTS.pop(model, None)
        _SERVED_BY.pop(model, None)
        if served:
            _GOVERNED[model] = served[None]
        else:
            _GOVERNED.pop(model, None)
        return
    first = next(iter(served.values()))
    _GOVERNED[model] = first
    conflicts = {
        label: other for label, other in served.items() if not first.same_state(other)
    }
    if conflicts:
        _CONFLICTS[model] = conflicts
    else:
        _CONFLICTS.pop(model, None)


def _forget_version(label: str) -> None:
    """Forget each registration of the API version `label` (`_SERVED_BY`,
    `_CONFLICTS`; the governing one decided again, `_settle`), when
    ``scrud_django.ninja.api._forget_version`` resets it (a test's reset,
    or the label's first build failing). A version built again keeps them,
    as its declaration is fixed for the process, and each registration it
    makes again replaces its own in place."""
    with _VERSIONED_LOCK:
        for model, served in list(_SERVED_BY.items()):
            if label in served:
                del served[label]
                _settle(model, served)


def state_conflicts() -> list[tuple[type[Model], list[str | None]]]:
    """The models governed with more than one state (`govern`): each with
    the labels of the versions registering it (``None`` for an unversioned
    registration), the governing one first, then those reading another
    state (`_CONFLICTS`)."""
    return [
        (model, [next(iter(_SERVED_BY[model])), *conflicts])
        for model, conflicts in _CONFLICTS.items()
    ]


def governing(
    model: type[Model], iri: str, *, versioned: bool = False
) -> Governed | None:
    """The registration whose state and contexts decide a checked write of
    `model` under the type `iri`, made by a workflow registered for an API
    version (`versioned`) or not: once an API version governs the model
    (`govern` with a ``label``), or for a `versioned` workflow, the
    governing registration (the first; ``scrud_django.E017`` reports the
    others), whatever state the writing workflow registered, so that a
    transition is decided alike whichever version or hand-written route
    carries the write, whether or not the system checks ran. ``None`` when
    the writer decides with its own state: a model governed unversioned
    only (as before versions, each workflow its own), or one not governed
    under `iri`."""
    if not versioned and model not in _SERVED_BY:
        return None
    governed = _GOVERNED.get(model)
    if governed is None or governed.iri != iri:
        return None
    return governed


def governed_iris() -> frozenset[str]:
    """The type IRIs an app's own model is governed under (`govern`)."""
    return frozenset(governed.iri for governed in list(_GOVERNED.values()))


def governed_models(iri: str) -> list[tuple[type[Model], Governed]]:
    """Each model governed under the type `iri` (`govern`), with the
    registration whose state and contexts decide its checked writes: for a
    model API versions govern, `governing` it (``versioned=True``: the
    first registration); else its unversioned registration (the last; a
    workflow registered unversioned may decide its own writes with a state
    of its own, as before versions). In the order the models were first
    governed."""
    found = []
    for model, governed in list(_GOVERNED.items()):
        if governed.iri != iri:
            continue
        if model in _SERVED_BY:
            governed = governing(model, iri, versioned=True)
        if governed is not None:  # (A version reset since the read.)
            found.append((model, governed))
    return found


def governed_state(obj: Model, iri: str) -> Mapping | None:
    """The content the workflow policies of the type `iri` read of `obj`,
    a row of a model governed under `iri` (`govern`): its governing
    registration's ``state_of(obj)`` (the first an API version registered,
    else the last unversioned one), what a checked write of it records as
    ``stored`` (``scrud_django.core.facts``). ``None`` for an object of a
    model not governed, or governed under another IRI."""
    governed = _GOVERNED.get(type(obj))
    if governed is None or governed.iri != iri:
        return None
    return governed.state_of(obj)


def governed_type_iris() -> frozenset[str]:
    """The type IRIs of the governed models (`govern`)."""
    return frozenset(governed.iri for governed in _GOVERNED.values())


@contextmanager
def checked_save(model: type[Model]) -> Iterator[None]:
    """While open, the saves of `model` (that class only: a save of another
    governed model it makes is still logged) are the toolkit's, which
    checked them against the workflow first: none is logged."""
    token = _CHECKED.set(_CHECKED.get() | {model})
    try:
        yield
    finally:
        _CHECKED.reset(token)


def _governed_pre_save(sender, instance, raw=False, using=None, **kwargs):
    """Before a save of a governed model that skipped the workflow check:
    stash its unchecked `WorkflowDecision` (`transitions_between`) on the
    instance, from the stored row (re-read on the database the save writes
    to, `using`; a create or a row not there has no prior state and no
    contexts) to the instance. A raw save (``loaddata``) is not logged, as
    a resource's is not."""
    # One a save that raised before its post-save left behind is dropped.
    instance.__dict__.pop(_PENDING, None)
    governed = _GOVERNED.get(sender)
    if governed is None or raw or sender in _CHECKED.get():
        return
    stored = (
        None
        if instance._state.adding
        else sender._base_manager.using(using).filter(pk=instance.pk).first()
    )
    found = transitions_between(
        governed.iri,
        prior=None if stored is None else governed.state_of(stored),
        proposed=governed.state_of(instance),
        # Read as the workflow check reads them (contexts_of): a bare str
        # is one context, and no str contexts fail the save.
        contexts_before=(
            [] if stored is None else contexts_of(governed.contexts_for, stored)
        ),
        # In no context before or after: the settings default under None,
        # as the workflow check applies it (as for a resource).
        contexts_after=contexts_of(governed.contexts_for, instance),
        stored_pk=None if stored is None else stored.pk,
    )
    setattr(instance, _PENDING, (governed.iri, found))


def _governed_post_save(sender, instance, **kwargs):
    """Once the row is written: log the workflow errors its pre-save found
    (`log_skipped_check`)."""
    pending = instance.__dict__.pop(_PENDING, None)
    if pending is None:
        return
    iri, found = pending
    log_skipped_check(
        found.errors, subject=f"{sender._meta.label} pk {instance.pk}", type_iri=iri
    )
