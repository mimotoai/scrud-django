"""`may_act`'s answers agree with real PUTs (#61, spec
``2026-12-08-may-act-and-my-work-design``, "Testing", parity with the write
path): for each grant of a grid and each move of a two-state policy, a yes
is every tested body allowed, a no every tested body refused. A depends
asserts nothing of the bodies (over-reporting depends is accepted), but the
grants whose answer reads the body must answer depends. Then the same
across two contexts: one without a policy, or with one lacking the move.

The PUTs go through the ninja front end's test client, each in a savepoint
rolled back after it, so every body starts from the same stored content."""

import json
from contextlib import contextmanager

import pytest
from django.db import transaction
from django.test import Client, RequestFactory
from scoped_rbac import iris

from scrud_django.core.moves import Answer, may_act
from scrud_django.core.types import TypeOptions, register_type_options, type_options
from scrud_django.core.urls import type_reverse
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    get_resource_type_for_iri,
    workflow_policy_resource_type,
)

from .fixtures import user_with
from .front_ends import api_url

TODO = "tests://ToDo"
WFP = "http://api.openteams.com/json-ld/WorkflowPolicy"

POLICY = {
    "resource_type": TODO,
    "rbac_context": "org",
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"submitted": 'step == "submitted"'},
    "transitions": {"submit": {"from": "filling", "to": "submitted"}},
}

BOTH = ["__SAME_STATE__", "submit"]


def scrud_workflow(transitions, **extra):
    return {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": transitions,
            **extra,
        }
    }


def refuse(request, resource_type, body, context):
    """A type hook refusing every check it is asked."""
    return False


# Each grant: its ``http.PUT`` condition on the to-do (``None``:
# unconditional), and the type's hooks.
GRID = {
    "unconditional": (None, ()),
    "wf_listed_no_when": (scrud_workflow(["submit"]), ()),
    "wf_when_stored": (scrud_workflow(BOTH, when='stored.answers.q1 == "yes"'), ()),
    "wf_when_requester": (
        scrud_workflow(BOTH, when="stored.owner == requester.iri"),
        (),
    ),
    "wf_when_prior_states": (
        scrud_workflow(BOTH, when='"filling" in prior_states'),
        (),
    ),
    "wf_when_proposed": (
        scrud_workflow(BOTH, when="!changed(stored, proposed, ['answers'])"),
        (),
    ),
    "cel_on_stored": ({"condition": 'stored.answers.q1 == "yes"'}, ()),
    "cel_owner_plain_field": ({"condition": "owner == requester.iri"}, ()),
    "refusing_checks_hook": (None, (refuse,)),
}

# The grants whose answer reads the body: depends, not yes or no, for the
# holder the stored to-do names.
DEPENDS = {"wf_when_proposed", "cel_owner_plain_field"}

# Whom the stored to-do names as its owner, and its stored answers: the
# grants' holder, or someone else (their conditions on ``stored`` and
# ``requester`` then refuse).
HOLDERS = {
    "owner": lambda user: {"owner": iri_of(user), "answers": {"q1": "yes"}},
    "stranger": lambda user: {"owner": "urn:the-owner", "answers": {"q1": "no"}},
}

# Each move: its target step, and how its answer is read from the moves.
MOVES = {
    "submit": (
        "submitted",
        lambda moves: {m.name: m.answer for m in moves.exits}["submit"],
    ),
    "in_place": ("filling", lambda moves: moves.in_place),
}


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    return iris.user_iri(RequestFactory().get("/"), user)


@contextmanager
def todo_checks(checks):
    """The block in which the to-do type has the hook `checks`; its hooks as
    they were registered before once it ends."""
    before = type_options(TODO)
    register_type_options(TODO, TypeOptions(checks=checks), slug="todos")
    try:
        yield
    finally:
        register_type_options(TODO, before, slug="todos")


def put(client, url, body):
    """PUT `body` to `url` in a savepoint rolled back after it: the stored
    resource is as it was."""
    savepoint = transaction.savepoint()
    try:
        return client.put(
            url,
            json.dumps(body),
            content_type="application/json",
            HTTP_IF_MATCH="*",
            HTTP_ACCEPT="application/json",
        )
    finally:
        transaction.savepoint_rollback(savepoint)


def bodies(stored, step):
    """The bodies tried, each in `step`: one plain, one with ``owner``
    changed, one with ``answers`` changed."""
    target = dict(stored, step=step)
    return {
        "plain": target,
        "owner": dict(target, owner="urn:someone-else"),
        "answers": dict(target, answers={"q1": "changed"}),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("front_end", ["ninja"], indirect=True)
@pytest.mark.parametrize("move", list(MOVES))
@pytest.mark.parametrize("holder", list(HOLDERS))
@pytest.mark.parametrize("grant", list(GRID))
def test_answer_agrees_with_real_puts(grant, holder, move, front_end):
    condition, checks = GRID[grant]
    user = user_with(
        (
            {
                "http.GET": [TODO, WFP],
                "http.PUT": {TODO: condition} if condition else [TODO],
            },
            "org",
        )
    )
    workflow_policy_resource_type()
    ResourceRegistration.register(dict(POLICY), "workflow-policies")
    todo = ResourceRegistration.register(
        {
            "title": "checklist",
            "step": "filling",
            **HOLDERS[holder](user),
            "rbac_context": "org",
        },
        "todos",
    )
    stored = dict(todo.content)
    url = api_url(front_end, "todos-detail", args=[todo.pk])
    client = Client()
    client.force_login(user)
    step, answer_of = MOVES[move]
    with todo_checks(checks):
        answer = answer_of(may_act(user, type_iri=TODO, content=stored, pk=todo.pk))
        results = {
            name: put(client, url, body).status_code
            for name, body in bodies(stored, step).items()
        }
    assert Resource.objects.get(pk=todo.pk).content == stored
    allowed = {status < 300 for status in results.values()}
    if answer is Answer.YES:
        assert allowed == {True}, results
    elif answer is Answer.NO:
        assert allowed == {False}, results
    if grant in DEPENDS and holder == "owner":
        assert answer is Answer.DEPENDS, (answer, results)


# Content in "org" and "b", of a type of a family (its schema takes a list of
# contexts; it has no settings default policy): the policy stored in "org"
# and, for some, in "b" (``True`` the same policy; a mapping, the policy with
# these keys replaced; ``None`` none); the grants' ``http.PUT`` condition in
# "org" and in "b" (``None`` unconditional, ``False`` none); the answer of
# each move.
PREFIX = "https://may-act-t4.test/types/"
CHECKLIST = PREFIX + "Checklist"
CHECKLIST_SLUG = "may-act-t4-checklists"
UNCONDITIONAL = None
NONE = False
# States defined otherwise than `POLICY`'s.
OTHER_STATES = {
    "initial_states": {"open": 'step == "filling"'},
    "states": {"closed": 'step == "submitted"'},
    "transitions": {"close": {"from": "open", "to": "closed"}},
}
CONTEXTS_GRID = {
    "no_in_one_context": (True, UNCONDITIONAL, NONE, "no"),
    "lacking_the_move": (
        {"transitions": {"reopen": {"from": "submitted", "to": "filling"}}},
        UNCONDITIONAL,
        UNCONDITIONAL,
        {"submit": Answer.NO, "in_place": Answer.YES},
    ),
    "named_otherwise": (
        {"transitions": {"park": {"from": "filling", "to": "submitted"}}},
        UNCONDITIONAL,
        UNCONDITIONAL,
        "yes",
    ),
    "states_otherwise_one_allowed": (
        OTHER_STATES,
        UNCONDITIONAL,
        scrud_workflow(["close"]),
        "depends",
    ),
    "states_otherwise_each_refused": (
        OTHER_STATES,
        UNCONDITIONAL,
        scrud_workflow(["reopen"]),
        "no",
    ),
    "no_policy_workflow_grant": (
        None,
        scrud_workflow(BOTH),
        scrud_workflow(BOTH),
        "no",
    ),
    "no_policy_unconditional": (None, scrud_workflow(BOTH), UNCONDITIONAL, "yes"),
    "no_policy_no_grant": (None, UNCONDITIONAL, NONE, "no"),
    "no_policy_body_grant": (
        None,
        UNCONDITIONAL,
        {"condition": "owner == requester.iri"},
        "depends",
    ),
}

# The depends whose bodies are decided both ways: a depends elsewhere asserts
# nothing of the bodies (over-reporting depends is accepted).
MIXED = {"no_policy_body_grant"}


@pytest.fixture
def checklist_type(monkeypatch):
    """The family type `CHECKLIST`, stored and defined, its family declared
    for this test alone."""
    from scrud_django import families

    from .fixtures import isolate_code_families, store_defined_type

    isolate_code_families(monkeypatch)
    families.type_family(PREFIX)
    store_defined_type(
        CHECKLIST,
        CHECKLIST_SLUG,
        {"type": "object"},
        {"@context": {"step": "https://may-act-t4.test/terms/step"}},
    )
    return CHECKLIST


@pytest.mark.django_db
@pytest.mark.parametrize("front_end", ["ninja"], indirect=True)
@pytest.mark.parametrize("move", list(MOVES))
@pytest.mark.parametrize("case", list(CONTEXTS_GRID))
def test_answers_across_contexts_agree_with_real_puts(
    case, move, front_end, checklist_type
):
    in_b, in_org, b, expected = CONTEXTS_GRID[case]

    def role(put):
        grants = {"http.GET": [CHECKLIST, WFP]}
        if put is not NONE:
            grants["http.PUT"] = {CHECKLIST: put} if put else [CHECKLIST]
        return grants

    user = user_with((role(in_org), "org"), (role(b), "b"))
    workflow_policy_resource_type()
    policy = dict(POLICY, resource_type=CHECKLIST)
    ResourceRegistration.register(policy, "workflow-policies")
    if in_b is True:
        ResourceRegistration.register(
            dict(policy, rbac_context="b"), "workflow-policies"
        )
    elif in_b:
        ResourceRegistration.register(
            dict(policy, rbac_context="b", **in_b), "workflow-policies"
        )
    checklist = ResourceRegistration.register_instance(
        Resource(
            content={
                "title": "checklist",
                "step": "filling",
                "owner": iri_of(user),
                "answers": {"q1": "yes"},
                "rbac_context": ["org", "b"],
            },
            resource_type=get_resource_type_for_iri(CHECKLIST),
        )
    )
    stored = dict(checklist.content)
    url = type_reverse(checklist.resource_type, "detail", key=checklist.pk)
    client = Client()
    client.force_login(user)
    step, answer_of = MOVES[move]
    answer = answer_of(
        may_act(user, type_iri=CHECKLIST, content=stored, pk=checklist.pk)
    )
    results = {
        name: put(client, url, body).status_code
        for name, body in bodies(stored, step).items()
    }
    assert Resource.objects.get(pk=checklist.pk).content == stored
    expected = expected[move] if isinstance(expected, dict) else Answer(expected)
    assert answer is expected, (answer, results)
    allowed = {status < 300 for status in results.values()}
    if answer is Answer.YES:
        assert allowed == {True}, results
    elif answer is Answer.NO:
        assert allowed == {False}, results
    elif case in MIXED:
        assert allowed == {True, False}, results
