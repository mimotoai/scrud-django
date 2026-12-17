"""Which of a write's workflow decisions trigger an action policy's rule
(#63): the states a write enters, and the `Trigger` a rule's ``on`` makes of
one context's decision, type-bound or under one of the writer's flows
(#70)."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass

from scrud_django.core.decisions import ContextDecision


def states_entered(entry: ContextDecision) -> frozenset[str]:
    """The states the write enters in `entry`'s context: its transition's
    proposed state when the transition is not leaving, has one (an
    ``__OVERRIDE__`` may not), and the write enters the context or changes the
    state. An error entry enters none."""
    transition = entry.transition
    if transition is None or transition.leaving:
        return frozenset()
    state = transition.proposed_state
    if state is None:
        return frozenset()
    if entry.entering or transition.prior_state != state:
        return frozenset({state})
    return frozenset()


@dataclass(frozen=True)
class Trigger:
    """Why a rule fired: the `context` and `state` (``None`` when a
    transition entered none or several), the `transition` and its
    `prior_state`, whether the write was `leaving` and its `actor` (an IRI,
    or ``None``). A trigger from one of the writer's flows (#70) names it:
    `workflow`, the flow's URN, and `revision`, the number of the revision
    the write was decided under; ``None`` both for the type-bound policy."""

    context: str | None
    state: str | None
    transition: str
    prior_state: str | None
    leaving: bool
    actor: str | None
    workflow: str | None = None
    revision: int | None = None

    def as_json(self) -> dict:
        """The trigger as an ``ActionRun`` stores it: ``workflow`` and
        ``revision`` only for a flow's (a type-bound trigger's JSON is as
        before #70)."""
        found = asdict(self)
        if self.workflow is None:
            del found["workflow"], found["revision"]
        return found


def valid_on(on) -> bool:
    """Whether `on` is exactly one of ``{"transition": name}`` or
    ``{"enter": state}`` with a non-empty string (the shape the policy's
    validation allows; a stored one may be otherwise)."""
    if not isinstance(on, Mapping) or len(on) != 1:
        return False
    ((key, name),) = on.items()
    return key in ("transition", "enter") and isinstance(name, str) and bool(name)


def triggers_for(
    on: Mapping, entry: ContextDecision, actor: str | None
) -> list[Trigger]:
    """The triggers of the rule condition `on` (``{"transition": name}``,
    or ``{"enter": state}`` where ``"*"`` is any state entered; a
    transition named ``"*"`` is refused when a policy is written, and a
    stored one matches only a transition of that name) in `entry`: its
    type-bound transition's first, then those of each of its flows (#70,
    `ContextDecision.flows`, by URN), each naming its flow. A transition of
    the same name under several of them triggers once under each."""
    if not valid_on(on):
        return []
    found = []
    if entry.transition is not None:
        found.extend(
            _triggers(on, entry, entry.transition, states_entered(entry), actor)
        )
    for flow in entry.flows:
        found.extend(
            _triggers(
                on, entry, flow.transition, flow.entered, actor, flow.urn, flow.revision
            )
        )
    return found


def _triggers(
    on, entry, transition, entered, actor, workflow=None, revision=None
) -> list[Trigger]:
    """The triggers of `on` by `transition`, which entered the states
    `entered`, in `entry`'s context, under the flow `workflow` (``None``:
    the type-bound policy)."""

    def trigger(state):
        return Trigger(
            context=entry.context,
            state=state,
            transition=transition.transition,
            prior_state=transition.prior_state,
            leaving=entry.leaving,
            actor=actor,
            workflow=workflow,
            revision=revision,
        )

    if "transition" in on:
        if transition.transition != on["transition"]:
            return []
        return [trigger(next(iter(entered)) if len(entered) == 1 else None)]
    wanted = on.get("enter")
    if wanted == "*":
        return [trigger(state) for state in sorted(entered)]
    return [trigger(wanted)] if wanted in entered else []
