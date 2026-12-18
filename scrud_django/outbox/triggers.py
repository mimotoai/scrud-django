"""Which of a write's workflow decisions trigger an action policy's rule
(#63): the states a write enters, and the `Trigger` a rule's ``on`` makes of
one context's decision."""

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
    or ``None``)."""

    context: str | None
    state: str | None
    transition: str
    prior_state: str | None
    leaving: bool
    actor: str | None

    def as_json(self) -> dict:
        return asdict(self)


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
    stored one matches only a transition of that name) in `entry`."""
    transition = entry.transition
    if transition is None or not valid_on(on):
        return []

    def trigger(state):
        return Trigger(
            context=entry.context,
            state=state,
            transition=transition.transition,
            prior_state=transition.prior_state,
            leaving=entry.leaving,
            actor=actor,
        )

    if "transition" in on:
        if transition.transition != on["transition"]:
            return []
        entered = states_entered(entry)
        return [trigger(next(iter(entered)) if len(entered) == 1 else None)]
    entered = states_entered(entry)
    wanted = on.get("enter")
    if wanted == "*":
        return [trigger(state) for state in sorted(entered)]
    return [trigger(wanted)] if wanted in entered else []
