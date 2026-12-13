"""Which states a write enters and which rules it triggers (#63)."""

from scrud_django.core.decisions import ContextDecision
from scrud_django.exceptions import (
    DefaultPolicyReference,
    WorkflowTransitionError,
)
from scrud_django.outbox.triggers import Trigger, states_entered, triggers_for
from scrud_django.workflow import (
    INITIALIZE,
    OVERRIDE,
    SAME_STATE,
    TransitionData,
)


def entry(transition=None, *, entering=False, leaving=False, context="org", error=None):
    overridden = None
    if transition is not None and transition.transition == OVERRIDE:
        overridden = WorkflowTransitionError(
            DefaultPolicyReference("tests://ToDo"), "a", "b"
        )
    return ContextDecision(
        context=context,
        policy=DefaultPolicyReference("tests://ToDo"),
        transition=transition,
        error=error,
        entering=entering,
        leaving=leaving,
        overridden=overridden,
    )


def test_create_enters_its_initial_state():
    e = entry(TransitionData("a", None, INITIALIZE), entering=True)
    assert states_entered(e) == {"a"}


def test_a_transition_enters_its_target():
    assert states_entered(entry(TransitionData("b", "a", "go"))) == {"b"}


def test_same_state_enters_nothing_but_triggers_same_state():
    e = entry(TransitionData("a", "a", SAME_STATE))
    assert states_entered(e) == frozenset()
    (t,) = triggers_for({"transition": SAME_STATE}, e, None)
    assert t.state is None and t.transition == SAME_STATE
    assert triggers_for({"enter": "*"}, e, None) == []


def test_leaving_enters_nothing_and_triggers_its_transition():
    e = entry(TransitionData("b", "a", "go", leaving=True), leaving=True)
    assert states_entered(e) == frozenset()
    (t,) = triggers_for({"transition": "go"}, e, None)
    assert t.leaving is True and t.state is None


def test_move_in_enters():
    e = entry(TransitionData("b", None, INITIALIZE), entering=True)
    assert states_entered(e) == {"b"}


def test_override_enters_only_with_a_proposed_state():
    assert states_entered(entry(TransitionData("b", "a", OVERRIDE))) == {"b"}
    assert states_entered(entry(TransitionData(None, "a", OVERRIDE))) == frozenset()


def test_an_error_entry_triggers_nothing():
    e = entry(
        error=WorkflowTransitionError(DefaultPolicyReference("tests://ToDo"), "a", "b")
    )
    assert states_entered(e) == frozenset()
    assert triggers_for({"enter": "*"}, e, None) == []
    assert triggers_for({"transition": "go"}, e, None) == []


def test_a_transition_rule_names_the_one_state_entered():
    e = entry(TransitionData("b", "a", "go"))
    (t,) = triggers_for({"transition": "go"}, e, "iri")
    assert (t.state, t.prior_state, t.actor) == ("b", "a", "iri")
    assert triggers_for({"transition": "other"}, e, None) == []


def test_enter_a_named_state():
    e = entry(TransitionData("b", "a", "go"))
    assert len(triggers_for({"enter": "b"}, e, None)) == 1
    assert triggers_for({"enter": "c"}, e, None) == []


def test_enter_star_fires_once_per_state_entered(monkeypatch):
    e = entry(TransitionData("b", "a", "go"))
    monkeypatch.setattr(
        "scrud_django.outbox.triggers.states_entered", lambda _: frozenset({"b", "a"})
    )
    assert [t.state for t in triggers_for({"enter": "*"}, e, None)] == ["a", "b"]
    assert triggers_for({"transition": "go"}, e, None)[0].state is None


def test_trigger_json_keys():
    t = Trigger("org", "b", "go", "a", False, None)
    assert t.as_json() == {
        "context": "org",
        "state": "b",
        "transition": "go",
        "prior_state": "a",
        "leaving": False,
        "actor": None,
    }


def test_a_malformed_on_gives_no_triggers_and_no_error():
    e = entry(TransitionData("b", "a", "go"))
    for on in (
        {"enter": ["a"]},
        {"transition": {"x": 1}},
        {"enter": "b", "transition": "go"},
        {"other": "b"},
        {},
        None,
        "enter",
    ):
        assert triggers_for(on, e, None) == []
