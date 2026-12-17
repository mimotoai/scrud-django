"""The workflow decision types and the per-context computation every
workflow check shares: which contexts a write concerns under which policies
(`concerned_policies`, which says whether it leaves each), whether it enters
one (`is_entering`), its transition there (`context_transition`), and a
superuser's override of a policy that refuses it (`override_transition`).

A `WorkflowDecision` is what a workflow check decided about one write, as
immutable data: it holds snapshots of the stored and proposed content, so that
it describes the write as checked however the caller changes them later. This
module imports only `scrud_django.workflow`, `scrud_django.exceptions`,
`scrud_django.core.versions` (which imports no scrud module) and the standard
library: `core.workflow` and `core.transitions` import it.

A checked write's decision reaches the save that writes it through
`applying` (`core.writes.save_checked` runs the save in it) and
`take_pending` (``Resource.save()`` takes it when it matches the save), so
that ``scrud_post_save`` sends the decision the check made instead of
computing it again.
"""

import copy
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import MappingProxyType

from scrud_django.core.versions import check_api_label
from scrud_django.exceptions import (
    DefaultPolicyReference,
    StoredPolicyReference,
    WorkflowAmbiguousStateError,
    WorkflowInvalidInitialStateError,
    WorkflowInvalidStateError,
    WorkflowTransitionError,
)
from scrud_django.workflow import (
    OVERRIDE,
    TransitionData,
    WorkflowPolicy,
    default_workflow_policy_for,
    workflow_policies_for,
)

# The workflow errors a context's transition raises (`context_transition`):
# a superuser's write overrides them (`override_transition`), and a report
# of a save that skipped the workflow check catches them
# (``scrud_django.core.transitions.transition_in``).
WORKFLOW_ERRORS = (
    WorkflowAmbiguousStateError,
    WorkflowInvalidInitialStateError,
    WorkflowInvalidStateError,
    WorkflowTransitionError,
)


class NullContent:
    """The type of `NULL_CONTENT`, its one instance (``NullContent()`` is
    it): falsy, ``repr`` ``NULL_CONTENT``."""

    __slots__ = ()
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self):
        return False

    def __repr__(self):
        return "NULL_CONTENT"

    def __reduce__(self):
        # Copied or pickled, it stays the one instance.
        return "NULL_CONTENT"


# An `Update`'s stored content (`prior`) when the resource's content is JSON
# null, or not an object (content stored before 0.12.0 could be a list):
# the check reads it in the default context (`rbac_contexts_of`), in no
# state (`WorkflowPolicy.state`), and an error about it is hidden unless the
# stored resource is readable. A create is a `Create`, never null content.
NULL_CONTENT = NullContent()


def decision_key(context: str | None) -> tuple:
    """The key of `context` in a decision's entries. The one place a region
    will be added to it."""
    return (context,)


def states_entered_by(transition: TransitionData | None, entering: bool) -> frozenset:
    """The states a write enters by `transition` (`entering` the context or
    not): its proposed state when the transition is not leaving, has one
    (an ``__OVERRIDE__`` may not), and the write enters the context or
    changes the state; none without a transition."""
    if transition is None or transition.leaving:
        return frozenset()
    state = transition.proposed_state
    if state is None:
        return frozenset()
    if entering or transition.prior_state != state:
        return frozenset({state})
    return frozenset()


@dataclass(frozen=True)
class FlowTransition:
    """A write's valid `transition` under one of the writer's flows (#70: a
    domain-form ``WorkflowPolicy`` a grant of theirs names) in a context:
    the flow's `urn`, the number of its adopted `revision`, and the states
    the write `entered` there (`states_entered_by`)."""

    urn: str
    revision: int
    transition: TransitionData
    entered: frozenset[str]


@dataclass(frozen=True)
class ContextDecision:
    """What a workflow check decided in one context: the `transition` under
    `policy` (`WorkflowPolicy.reference`), or the workflow `error` that made
    it invalid, never both. `entering` says the write moves the resource
    into the context (a create enters every context), so that `transition`
    is an ``__INITIALIZE__``; `leaving` that it moves the resource out of
    the context (one the stored content is in and the proposed content is
    not), so that `transition` is the transition there from the stored
    content, flagged as `leaving` too. `overridden` is the workflow error
    the policy raised there that a superuser's write overrode: it is set
    exactly when `transition` is an ``__OVERRIDE__`` (`override`).

    `flows` (#70) are the write's `FlowTransition` under each of the
    writer's flows in the context under which it is a valid transition,
    ordered by URN, whichever grant authorized the write; ``()`` for a
    superuser's write and a save no workflow check decided. A context
    where no type-bound policy applies has a decision only when it has
    flows (`flows_only`): its `policy`, `transition` and `error` are
    ``None``. `WorkflowDecision.transitions`, ``transition_data`` and
    ``transition_error`` read only the type-bound decisions."""

    context: str | None
    policy: StoredPolicyReference | DefaultPolicyReference | None
    transition: TransitionData | None
    error: WorkflowTransitionError | None
    entering: bool
    leaving: bool = False
    overridden: WorkflowTransitionError | None = None
    flows: tuple[FlowTransition, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "flows", tuple(self.flows))
        if self.policy is None:
            if (
                self.transition is not None
                or self.error is not None
                or self.overridden is not None
                or not self.flows
            ):
                raise ValueError(
                    "A ContextDecision without a policy records flows only: "
                    "no transition, error or override, and at least one flow; "
                    f"got transition={self.transition!r}, error={self.error!r}, "
                    f"overridden={self.overridden!r}, flows={self.flows!r}."
                )
            return
        if (self.transition is None) == (self.error is None):
            raise ValueError(
                "A ContextDecision has a transition or an error, exactly one: "
                f"got transition={self.transition!r}, error={self.error!r}."
            )
        if self.transition is not None and self.transition.leaving != self.leaving:
            raise ValueError(
                "A ContextDecision's transition is leaving exactly when it is: "
                f"got leaving={self.leaving!r}, transition={self.transition!r}."
            )
        is_override = (
            self.transition is not None and self.transition.transition == OVERRIDE
        )
        if is_override != (self.overridden is not None):
            raise ValueError(
                "A ContextDecision names the error it overrode exactly when its "
                f"transition is {OVERRIDE}: got transition={self.transition!r}, "
                f"overridden={self.overridden!r}."
            )

    @property
    def flows_only(self) -> bool:
        """Whether only the writer's flows decided here: no type-bound
        policy applies (`policy` is ``None``)."""
        return self.policy is None

    @property
    def override(self) -> bool:
        """Whether the write is a superuser's override of the policy here:
        its transition is ``__OVERRIDE__``, and `overridden` the error the
        policy raised."""
        return self.overridden is not None


def snapshot_content(value):
    """A copy of `value` that its later changes do not reach: a mapping (any
    ``Mapping``, a ``MappingProxyType`` included, which ``copy.deepcopy``
    cannot copy) as a plain ``dict``, a list or tuple as a ``list``, each
    item copied alike; anything else deep-copied (`NULL_CONTENT` stays the
    one instance)."""
    if isinstance(value, Mapping):
        return {key: snapshot_content(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [snapshot_content(item) for item in value]
    return copy.deepcopy(value)


@dataclass(frozen=True)
class WorkflowDecision:
    """What a workflow check decided about a write of the type `type_iri`
    of the stored resource `stored_pk` (``None``: a create) by `actor`:
    `checked` says the workflow check ran. `prior` and `proposed` are
    snapshots (`snapshot_content`: plain dicts and lists) of the stored and
    proposed content; `contexts_after` are the contexts the proposed content
    names, as its builder gives them (`normalized_contexts_after`:
    ``(None,)``, the settings default, for a write in no context at all),
    and `contexts` the decision in each context concerned. `api_label` is
    the API version that carried the write (``"v1"``; ``None``: an
    unversioned API, or server code), for audit only: it never changes what
    is decided. It is checked as ``audit_as`` checks it (``ValueError``,
    `scrud_django.core.versions.check_api_label`: a plain ``str`` of 1 to
    64 characters without a control character): the outbox records it."""

    type_iri: str
    stored_pk: object | None
    actor: object | None
    checked: bool
    prior: Mapping | None
    proposed: Mapping
    contexts_after: tuple[str | None, ...]
    contexts: tuple[ContextDecision, ...]
    api_label: str | None = None

    def __post_init__(self):
        if self.api_label is not None:
            check_api_label(self.api_label)
        object.__setattr__(self, "prior", snapshot_content(self.prior))
        object.__setattr__(self, "proposed", snapshot_content(self.proposed))
        object.__setattr__(self, "contexts_after", tuple(self.contexts_after))
        object.__setattr__(self, "contexts", tuple(self.contexts))

    def get(self, context: str | None) -> ContextDecision | None:
        """The decision in `context`, ``None`` where none applies."""
        key = decision_key(context)
        for entry in self.contexts:
            if decision_key(entry.context) == key:
                return entry
        return None

    @property
    def transitions(self) -> Mapping[str | None, TransitionData | None]:
        """Context -> its transition (``None``: invalid there), for each
        context with a type-bound decision (not `ContextDecision.flows_only`);
        a read-only view."""
        return MappingProxyType(
            {e.context: e.transition for e in self.contexts if not e.flows_only}
        )

    @property
    def errors(self) -> Mapping[str | None, WorkflowTransitionError]:
        """Context -> the workflow error that made it invalid, for each such
        context; a read-only view."""
        return MappingProxyType(
            {e.context: e.error for e in self.contexts if e.error is not None}
        )

    @property
    def overrides(self) -> tuple[str | None, ...]:
        """The contexts where the write is a superuser's override of the
        policy (`ContextDecision.override`), in the decision's order."""
        return tuple(e.context for e in self.contexts if e.override)

    def _first_entry(self) -> ContextDecision | None:
        for context in self.contexts_after:
            entry = self.get(context)
            if entry is not None and not entry.flows_only:
                return entry
        return None

    @property
    def transition_data(self) -> TransitionData | None:
        """The transition in the first of `contexts_after` that has a
        type-bound decision; ``None`` if there is none or it is invalid."""
        entry = self._first_entry()
        return None if entry is None else entry.transition

    @property
    def transition_error(self) -> WorkflowTransitionError | None:
        """The workflow error in the first of `contexts_after` that has a
        type-bound decision, ``None`` if there is none or it is valid."""
        entry = self._first_entry()
        return None if entry is None else entry.error


def normalized_contexts_after(
    contexts_before: Sequence[str | None], contexts_after: Sequence[str | None]
) -> tuple[str | None, ...]:
    """`contexts_after` as a decision holds them: ``(None,)``, the settings
    default, when the write is in no context at all (neither
    `contexts_before` nor `contexts_after` names one), as the workflow check
    decides it; else `contexts_after` itself, as a tuple (an update out of
    every context it was in concerns those contexts alone)."""
    after = tuple(contexts_after)
    if not after and not list(contexts_before):
        return (None,)
    return after


def same_transitions(checked: WorkflowDecision, saved: WorkflowDecision) -> bool:
    """Whether `saved` (the decision recomputed from what a save wrote)
    describes the same transitions as `checked` (the workflow check's): the
    same contexts, and equal `TransitionData` in each (a left context's
    included, ``leaving`` and all). A context `checked` overrode (a
    superuser's write the policy refuses) counts as the same when `saved`
    has an error there between the same states as the error the check
    overrode (`ContextDecision.overridden`): the recompute carries no
    override, and a save that wrote another invalid state there is another
    write. Only the type-bound decisions are compared: a recompute knows no
    writer, hence no flows (`ContextDecision.flows_only` contexts)."""
    checked_entries = [e for e in checked.contexts if not e.flows_only]
    saved_entries = [e for e in saved.contexts if not e.flows_only]
    if {e.context for e in checked_entries} != {e.context for e in saved_entries}:
        return False
    for entry in checked_entries:
        other = saved.get(entry.context)
        if entry.override and other is not None and other.error is not None:
            if _error_states(other.error) != _error_states(entry.overridden):
                return False
            continue
        if (
            other is None
            or entry.transition is None
            or entry.transition != other.transition
        ):
            return False
    return True


def _error_states(error: WorkflowTransitionError) -> tuple:
    """The ``(prior_state, proposed_state)`` of a workflow error."""
    return (
        getattr(error, "prior_state", None),
        getattr(error, "proposed_state", None),
    )


def concerned_policies(
    type_iri: str,
    *,
    contexts_before: Sequence[str],
    contexts_after: Sequence[str | None],
) -> list[tuple[str | None, WorkflowPolicy, bool]]:
    """``(context, policy, leaving)`` for each context a write concerns
    that has a policy: `contexts_before` (the stored content's), then
    `contexts_after` (the proposed content's, `normalized_contexts_after`),
    duplicates dropped: a write in no context at all concerns ``None``, the
    settings default. `leaving` says the write moves the resource out of
    the context: it is in `contexts_before` and not in `contexts_after`.
    The stored policies of the named contexts are read in one query."""
    before = list(contexts_before)
    after = normalized_contexts_after(before, contexts_after)
    concerned = list(dict.fromkeys([*before, *after]))
    named = [context for context in concerned if context is not None]
    found = dict(workflow_policies_for(type_iri, named)) if named else {}
    pairs = [
        (
            context,
            default_workflow_policy_for(type_iri)
            if context is None
            else found[context],
        )
        for context in concerned
    ]
    return [
        (context, policy, context in before and context not in after)
        for context, policy in pairs
        if policy is not None
    ]


def is_entering(
    context: str | None, *, prior: object, contexts_before: Sequence[str]
) -> bool:
    """Whether a write moves the resource into `context`: a create (no
    `prior`) enters every context, an update only a named one the stored
    content is not in."""
    return prior is None or (context is not None and context not in contexts_before)


def context_transition(
    policy: WorkflowPolicy,
    prior: Mapping | NullContent | None,
    proposed: Mapping,
    *,
    entering: bool,
    leaving: bool = False,
) -> TransitionData:
    """The `TransitionData` of writing `proposed` under `policy`: a create's
    ``__INITIALIZE__`` when there is no `prior` or the write is `entering`
    the context, else the transition from `prior`, flagged `leaving` when
    the write moves the resource out of the context (an ordinary transition
    there all the same). Raises the workflow errors; the caller decides
    what to do with them."""
    if prior is None or entering:
        data = policy.initial_transition(proposed)
    else:
        data = policy.determine_transition(proposed, prior)
    return replace(data, leaving=True) if leaving else data


def _single_state(policy: WorkflowPolicy, content) -> str | None:
    """The one state (initial or not) of `policy` whose condition `content`
    meets, or ``None`` when it meets none or several (or is not a mapping)."""
    matches = policy.matching_states(content, policy.state_expressions)
    return matches[0] if len(matches) == 1 else None


def override_transition(
    policy: WorkflowPolicy,
    prior: Mapping | NullContent | None,
    proposed: Mapping,
    *,
    entering: bool,
    leaving: bool = False,
) -> TransitionData:
    """The ``__OVERRIDE__`` (`OVERRIDE`) `TransitionData` of a superuser's
    write of `proposed` under `policy`, where `context_transition` raised a
    workflow error: from the one state `prior` is in (none when there is no
    `prior` or the write is `entering` the context) to the one state
    `proposed` is in, each ``None`` when the content is in no state or in
    several; flagged `leaving` as `context_transition` flags it."""
    prior_state = None if prior is None or entering else _single_state(policy, prior)
    return TransitionData(
        _single_state(policy, proposed), prior_state, OVERRIDE, leaving=leaving
    )


def snapshot_prior(prior: Mapping | NullContent | None) -> Mapping | None:
    """`prior` as a decision's: ``None`` for ``None`` and `NULL_CONTENT`."""
    return None if prior is None or isinstance(prior, NullContent) else prior


# The checked decision of the save running (`applying`), until a save it
# matches takes it (`take_pending`).
_PENDING: ContextVar[WorkflowDecision | None] = ContextVar(
    "scrud_pending_workflow_decision", default=None
)


@contextmanager
def applying(decision: WorkflowDecision | None) -> Iterator[None]:
    """The block in which `decision` (the workflow check's of the write the
    block saves; ``None``: no check ran) is pending, for the save it
    matches to take (`take_pending`). It is reset to what was pending
    before however the block ends: a decision no save took is discarded."""
    token = _PENDING.set(decision)
    try:
        yield
    finally:
        _PENDING.reset(token)


def take_pending(*, type_iri: str, pk, content) -> WorkflowDecision | None:
    """The pending decision (`applying`) when it is the one of saving
    `content` as the resource `pk` (``None``: a create) of the type
    `type_iri`: its ``type_iri``, ``stored_pk`` and ``proposed`` are those.
    A match is consumed, so that a second save in the same block (an
    ``after_write`` hook saving again) computes its own decision; no match
    leaves it pending and answers ``None``."""
    decision = _PENDING.get()
    if (
        decision is not None
        and decision.type_iri == type_iri
        and decision.stored_pk == pk
        and decision.proposed == content
    ):
        _PENDING.set(None)
        return decision
    return None
