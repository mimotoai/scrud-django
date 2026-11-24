"""`scrud_django.core.transitions` on plain mappings and a type IRI."""

import logging

import pytest

from scrud_django.core.decisions import NULL_CONTENT, WorkflowDecision
from scrud_django.core.transitions import (
    Transitions,
    log_skipped_check,
    transitions_between,
)
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import (
    INITIALIZE,
    LEAVE,
    SAME_STATE,
    TransitionData,
    WorkflowTransitionError,
)

from .fixtures import register_test_types

TYPE_IRI = "tests://ToDo"
NO_DEFAULT = "tests://NoDefault"
NOT_STARTED = {"status": "not started"}
DONE = {"status": "done", "priority": "high", "assignee": "me"}


@pytest.mark.django_db
def test_a_create_reports_initialize_in_each_context():
    result = transitions_between(
        TYPE_IRI,
        prior=None,
        proposed=NOT_STARTED,
        contexts_before=[],
        contexts_after=["a"],
    )
    assert result.errors == {}
    data = result.transitions["a"]
    assert (data.proposed_state, data.transition) == ("not started", INITIALIZE)
    assert result.transition_data == data


@pytest.mark.django_db
def test_an_invalid_transition_is_reported_not_raised():
    result = transitions_between(
        TYPE_IRI,
        prior=DONE,
        proposed=NOT_STARTED,
        contexts_before=["a"],
        contexts_after=["a"],
    )
    assert result.transition_data is None
    assert type(result.transition_error) is WorkflowTransitionError
    assert "a" in result.errors


@pytest.mark.django_db
def test_leaving_a_context_reports_the_transition_there():
    # #36, option (b): a left context is reported as the transition the
    # check computes there, from the stored content, flagged leaving; no
    # longer __LEAVE__.
    result = transitions_between(
        TYPE_IRI,
        prior=NOT_STARTED,
        proposed=NOT_STARTED,
        contexts_before=["a"],
        contexts_after=["b"],
    )
    left = result.transitions["a"]
    assert left == TransitionData(
        "not started", "not started", SAME_STATE, leaving=True
    )
    assert result.get("a").leaving is True
    entered = result.transitions["b"]
    assert (entered.proposed_state, entered.transition) == ("not started", INITIALIZE)
    assert entered.leaving is False and result.get("b").leaving is False
    assert result.errors == {}
    assert LEAVE not in {t.transition for t in result.transitions.values()}


@pytest.mark.django_db
def test_leaving_from_no_state_unchecked_is_an_error():
    # Stored content in no state in the context it leaves: no transition
    # leads from there, so the unchecked save reports None with the error
    # there (logged), as the check would refuse it; not __LEAVE__.
    result = transitions_between(
        TYPE_IRI,
        prior={"status": "nowhere"},
        proposed=NOT_STARTED,
        contexts_before=["a"],
        contexts_after=["b"],
    )
    assert result.transitions["a"] is None
    assert isinstance(result.errors["a"], WorkflowTransitionError)
    assert result.errors["a"].prior_state is None
    assert result.get("a").leaving is True
    assert set(result.errors) == {"a"}


def test_log_skipped_check_keeps_the_resource_wording(caplog):
    error = WorkflowTransitionError(None, "a", "b", message="nope")
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        log_skipped_check({"a": error}, subject="resource pk 7", type_iri=TYPE_IRI)
    records = [r for r in caplog.records if r.name == "scrud_django.workflow"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert (
        records[0]
        .getMessage()
        .startswith("Saving resource pk 7 of tests://ToDo skipped the workflow check")
    )


@pytest.mark.django_db
def test_leaving_into_a_context_without_a_policy():
    # A type with no settings default: only its stored policy, in "a", applies.
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {
            "resource_type": NO_DEFAULT,
            "initial_states": {"any": "true"},
            "states": {},
            "transitions": {},
            "rbac_context": "a",
        },
        "workflow-policies",
    )
    result = transitions_between(
        NO_DEFAULT,
        prior={"rbac_context": "a"},
        proposed={"rbac_context": "b"},
        contexts_before=["a"],
        contexts_after=["b"],
    )
    # The left context is reported as the transition there, flagged
    # leaving (#36), not __LEAVE__.
    assert result.transitions["a"] == TransitionData(
        "any", "any", SAME_STATE, leaving=True
    )
    assert "b" not in result.transitions
    assert result.transition_data is None
    assert result.errors == {}


@pytest.mark.django_db
def test_null_stored_content_is_an_update_from_no_state():
    # Stored content that is JSON null (NULL_CONTENT) is decided as the
    # workflow check decides it: an update from no state (no transition
    # leads from there), not a create. transitions_between already decided
    # NULL_CONTENT so; what changed is that Resource.get_transitions now
    # passes it for a stored null row, which it reported as a create
    # (test_a_resource_stored_with_null_content_is_an_update_from_no_state).
    result = transitions_between(
        TYPE_IRI,
        prior=NULL_CONTENT,
        proposed=NOT_STARTED,
        contexts_before=[""],
        contexts_after=[""],
    )
    assert result.transitions[""] is None
    assert type(result.errors[""]) is WorkflowTransitionError
    assert (result.errors[""].prior_state, result.errors[""].proposed_state) == (
        None,
        "not started",
    )
    assert result.prior is None
    assert not result.checked
    assert not result.get("").entering


@pytest.mark.django_db
def test_transitions_between_builds_an_unchecked_decision():
    result = transitions_between(
        TYPE_IRI,
        prior=NOT_STARTED,
        proposed=NOT_STARTED,
        contexts_before=["a"],
        contexts_after=["a"],
        stored_pk=7,
        actor="someone",
    )
    assert isinstance(result, WorkflowDecision)
    assert isinstance(result, Transitions)
    assert (result.type_iri, result.stored_pk, result.actor) == (
        TYPE_IRI,
        7,
        "someone",
    )
    assert not result.checked
    assert result.transitions["a"].prior_state == "not started"


@pytest.mark.django_db
def test_a_resource_stored_with_null_content_is_an_update_from_no_state():
    from django.db.models import JSONField, Value

    from scrud_django.models import Resource

    register_test_types()
    resource = ResourceRegistration.register(dict(NOT_STARTED), "todos")
    # A row whose content is JSON null (only stored before 0.12.0) is an
    # update from no state in the default context, as the workflow check
    # decides it; it was reported as a create (__INITIALIZE__). So is
    # content stored then that is not an object.
    for stored in (Value(None, output_field=JSONField()), ["x"]):
        Resource.objects.filter(pk=resource.pk).update(content=stored)
        resource.content = dict(NOT_STARTED)
        result = resource.get_transitions()
        assert result.transitions[""] is None
        assert type(result.errors[""]) is WorkflowTransitionError
        assert result.stored_pk == resource.pk
        assert result.prior is None
    assert Resource.objects.get(pk=resource.pk).content == ["x"]
    # A create (no row) is still a create.
    created = Resource(resource_type=resource.resource_type, content=NOT_STARTED)
    result = created.get_transitions()
    assert result.transitions[""].transition == INITIALIZE
    assert result.stored_pk is None


@pytest.fixture
def governed_registries(monkeypatch):
    """The governed-model registries, empty, restored afterwards."""
    from scrud_django.core import transitions

    monkeypatch.setattr(transitions, "_GOVERNED", {})
    monkeypatch.setattr(transitions, "_SERVED_BY", {})
    monkeypatch.setattr(transitions, "_CONFLICTS", {})


def _state_a(post):
    return {"state": post.state}


def _state_b(post):
    return {"status": post.state}


def _contexts(post):
    return [post.rbac_context]


@pytest.mark.django_db
def test_governing_is_the_first_version_s_registration(governed_registries):
    from scrud_django.core.transitions import govern, governing

    from .models import Post

    # Governed unversioned only: no registration decides for a workflow
    # built without a version (each decides with its own, as before
    # versions); a versioned one's is the governing registration.
    govern(Post, "tests://Post", state_of=_state_a, contexts_for=_contexts)
    assert governing(Post, "tests://Post") is None
    assert governing(Post, "tests://Post", versioned=True).state_of is _state_a
    # Served by versions: the first registration decides for every
    # workflow, versioned or not, whatever state the later ones register.
    govern(
        Post,
        "tests://Post",
        state_of=_state_b,
        contexts_for=_contexts,
        version="gov-b",
    )
    for versioned in (False, True):
        found = governing(Post, "tests://Post", versioned=versioned)
        assert found is not None and found.state_of is _state_a
    # Under another IRI, or for a model nothing governs: none.
    assert governing(Post, "tests://Other", versioned=True) is None
    from .models import Event

    assert governing(Event, "tests://Event", versioned=True) is None
