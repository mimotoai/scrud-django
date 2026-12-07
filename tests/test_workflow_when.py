"""``scrud_workflow`` takes a ``when``, and scrud registers the ``changed``
CEL function (#60, spec ``2026-12-06-requester-grant-conditions-design``,
Part 2 §2 and §3), on both front ends.

With ``when``, a listed transition is allowed only when ``when`` is
``true``: it reads the operation's facts (`scrud_django.core.facts`) and the
body's top-level fields, and is evaluated in the workflow check, where every
fact is known. In a write's other checks the operator allows as it does
without one, because the workflow check follows and decides. A ``when``
that is not a string, or does not compile, makes the condition invalid: it
denies everywhere and is logged at ERROR once per value."""

import json

import pytest
from django.test import Client, RequestFactory
from scoped_rbac import iris

from scrud_django.core import authz
from scrud_django.core.cel_functions import changed
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import user_with
from .front_ends import api_url
from .rbac_defaults import TYPE_URI_PARTNER_PROFILES

TODO = "tests://ToDo"
PP = TYPE_URI_PARTNER_PROFILES
WFP = "http://api.openteams.com/json-ld/WorkflowPolicy"
WORKFLOW_ERROR = "http://api.openteams.com/http-problem/workflow-transition-invalid"

# A checklist-like flow in "org": a step's ``assignees`` names who may act
# there (spec, "The app's rule, as grants").
POLICY = {
    "resource_type": TODO,
    "rbac_context": "org",
    "initial_states": {"filling": 'step == "filling"'},
    "states": {"submitted": 'step == "submitted"'},
    "transitions": {"submit": {"from": "filling", "to": "submitted"}},
}

ASSIGNEE_ACTS = (
    "prior_states.exists(s, s in stored.assignees"
    " && stored.assignees[s] == requester.iri)"
)
LEAVES_ANSWERS = "!changed(stored, proposed, ['answers', 'submitted', 'review'])"


def scrud_workflow(transitions, **extra):
    return {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": transitions,
            **extra,
        }
    }


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    return iris.user_iri(RequestFactory().get("/"), user)


def client_for(user):
    client = Client()
    client.force_login(user)
    return client


def stored_policy():
    workflow_policy_resource_type()
    return ResourceRegistration.register(dict(POLICY), "workflow-policies")


def checklist(front_end, assignee, **content):
    api_url(front_end, "todos-list")
    stored_policy()
    return ResourceRegistration.register(
        {
            "title": "checklist",
            "step": "filling",
            "assignees": {"filling": iri_of(assignee)},
            "answers": {"q1": "yes"},
            "rbac_context": "org",
            **content,
        },
        "todos",
    )


def put(client, front_end, resource, body, name="todos-detail"):
    return client.put(
        api_url(front_end, name, args=[resource.pk]),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH="*",
        HTTP_ACCEPT="application/json",
    )


def content_of(resource):
    return Resource.objects.get(pk=resource.pk).content


def participant(when=ASSIGNEE_ACTS):
    """A Participant's grants in "org" (spec): the in-place update and
    ``submit``, only for the assignee of a step the stored checklist is in."""
    return user_with(
        (
            {
                "http.GET": [TODO, WFP],
                "http.PUT": {
                    TODO: scrud_workflow(["__SAME_STATE__", "submit"], when=when)
                },
            },
            "org",
        )
    )


# changed


@pytest.mark.parametrize(
    "stored, proposed, keys, expected",
    [
        ({"a": 1}, {"a": 1}, ["a"], False),
        ({"a": 1}, {"a": 2}, ["a"], True),
        ({"a": 1}, {}, ["a"], True),
        ({}, {}, ["a"], False),
        (None, {"a": 1}, ["a"], True),
        (None, {}, ["a"], False),
    ],
)
def test_changed(stored, proposed, keys, expected):
    assert changed(stored, proposed, keys) is expected


@pytest.mark.parametrize(
    "stored, proposed",
    [
        ({"a": True}, {"a": 1}),
        ({"a": 0}, {"a": False}),
        ({"a": {"b": True}}, {"a": {"b": 1}}),
        ({"a": [1, 2]}, {"a": [1, 2, 3]}),
        ({"a": {"b": 1}}, {"a": {"b": 1, "c": None}}),
        ({"a": None}, {}),
    ],
)
def test_changed_compares_json_values(stored, proposed):
    """A JSON ``true`` is not the number ``1``; a key holding ``null`` is
    present."""
    assert changed(stored, proposed, ["a"]) is True
    assert changed(stored, stored, ["a"]) is False


def test_changed_numbers_compare_by_value():
    assert changed({"a": 1}, {"a": 1.0}, ["a"]) is False


def test_changed_in_cel():
    """Registered in scoped-rbac's environment, with a ``null`` ``stored``
    overload; any other shape is an evaluation error (undetermined)."""
    from scoped_rbac.cel import compile_expression, evaluate

    expression = compile_expression("changed(stored, proposed, ['a'])")
    assert evaluate(expression, {"stored": {"a": 1}, "proposed": {"a": 1}}) is False
    assert evaluate(expression, {"stored": {"a": 1}, "proposed": {"a": 2}}) is True
    assert evaluate(expression, {"stored": None, "proposed": {"a": 2}}) is True
    assert evaluate(expression, {"stored": None, "proposed": {}}) is False
    assert evaluate(expression, {"stored": {"a": 1}, "proposed": None}) is None


@pytest.mark.django_db
def test_changed_in_a_cel_grant(front_end):
    """``stored == null || !changed(stored, proposed, ['a'])`` allows an
    update leaving ``a`` alone, and refuses one changing it. In an item
    PUT's request check, before the lookup, ``stored`` is unknown: the
    condition is undetermined there (``stored == null`` errors) and
    deferred; the object and post-save checks, which read ``stored``,
    decide. The plain form is `test_changed_in_a_plain_cel_grant`."""
    user = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {
                    PP: {
                        "condition": (
                            "stored == null"
                            " || !changed(stored, proposed, ['display_name'])"
                        )
                    }
                },
            },
            "q",
        )
    )
    api_url(front_end, "partner-profiles-list")
    item = ResourceRegistration.register(
        {"name": "p", "display_name": "P", "rbac_context": "q"}, "partner-profiles"
    )
    client = client_for(user)
    alone = {"name": "p", "display_name": "P", "slug": "p", "rbac_context": "q"}
    response = put(client, front_end, item, alone, "partner-profiles-detail")
    assert response.status_code == 200, response.content
    assert content_of(item) == alone
    renamed = dict(alone, display_name="Q")
    response = put(client, front_end, item, renamed, "partner-profiles-detail")
    assert response.status_code == 403, response.content
    assert content_of(item) == alone


@pytest.mark.django_db
def test_changed_in_a_plain_cel_grant(front_end, caplog):
    """The plain form, ``!changed(stored, proposed, ['a'])``: an item PUT's
    request check runs before the lookup, where ``stored`` is unknown
    (``facts.UNKNOWN``, a value CEL cannot read: the condition is
    undetermined there, not decided by a ``null`` ``stored``), and defers it
    to the object and post-save checks, which read ``stored``. Nothing is
    logged at WARNING or above for it."""
    user = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {
                    PP: {"condition": "!changed(stored, proposed, ['display_name'])"}
                },
            },
            "q",
        )
    )
    api_url(front_end, "partner-profiles-list")
    item = ResourceRegistration.register(
        {"name": "p", "display_name": "P", "rbac_context": "q"}, "partner-profiles"
    )
    client = client_for(user)
    alone = {"name": "p", "display_name": "P", "slug": "p", "rbac_context": "q"}
    with caplog.at_level("WARNING"):
        response = put(client, front_end, item, alone, "partner-profiles-detail")
    assert response.status_code == 200, response.content
    assert content_of(item) == alone
    assert [r for r in caplog.records if r.levelno >= 30] == []
    renamed = dict(alone, display_name="Q")
    response = put(client, front_end, item, renamed, "partner-profiles-detail")
    assert response.status_code == 403, response.content
    assert content_of(item) == alone


ASSIGNEE_DELETES_WHILE_FILLING = (
    '"filling" in prior_states && stored.assignees.filling == requester.iri'
)


@pytest.mark.django_db
def test_only_the_assignee_deletes_while_filling(front_end):
    """The spec's rule on another method: ``http.DELETE`` conditioned on
    ``"filling" in prior_states && stored.assignees.filling ==
    requester.iri``. Before the lookup ``prior_states`` is unknown, not
    ``[]``, so the item request check defers it (``false && ...`` would
    deny there): the object check decides."""

    def deleter():
        return user_with(
            (
                {
                    "http.GET": [TODO],
                    "http.DELETE": {
                        TODO: {"condition": ASSIGNEE_DELETES_WHILE_FILLING}
                    },
                },
                "org",
            )
        )

    assignee, other = deleter(), deleter()

    def delete(user, resource):
        return client_for(user).delete(
            api_url(front_end, "todos-detail", args=[resource.pk]),
            HTTP_IF_MATCH="*",
        )

    filling = checklist(front_end, assignee)
    submitted = ResourceRegistration.register(
        dict(filling.content, step="submitted"), "todos"
    )
    # A reader refused: 403, not hidden.
    response = delete(other, filling)
    assert response.status_code == 403, response.content
    assert Resource.objects.filter(pk=filling.pk).exists()
    # Not while submitted, even for its assignee.
    response = delete(assignee, submitted)
    assert response.status_code == 403, response.content
    assert Resource.objects.filter(pk=submitted.pk).exists()
    response = delete(assignee, filling)
    assert response.status_code == 204, response.content
    assert not Resource.objects.filter(pk=filling.pk).exists()


# when


@pytest.mark.django_db
def test_when_narrows_listed_transitions(front_end):
    assignee = participant()
    other = participant()
    stored = checklist(front_end, assignee)
    client = client_for(other)
    for body in (
        dict(stored.content, title="edited"),
        dict(stored.content, step="submitted"),
    ):
        response = put(client, front_end, stored, body)
        assert response.status_code == 400, response.content
        assert response.json()["type"] == WORKFLOW_ERROR, response.json()
        assert content_of(stored) == stored.content
    client = client_for(assignee)
    in_place = dict(stored.content, title="edited")
    response = put(client, front_end, stored, in_place)
    assert response.status_code == 200, response.content
    assert content_of(stored) == in_place
    submitted = dict(in_place, step="submitted")
    response = put(client, front_end, stored, submitted)
    assert response.status_code == 200, response.content
    assert content_of(stored) == submitted


@pytest.mark.django_db
def test_assigner_reassigns_but_cannot_answer(front_end):
    assigner = user_with(
        (
            {
                "http.GET": [TODO, WFP],
                "http.PUT": {
                    TODO: scrud_workflow(["__SAME_STATE__"], when=LEAVES_ANSWERS)
                },
            },
            "org",
        )
    )
    someone = UserFactory()
    stored = checklist(front_end, UserFactory())
    client = client_for(assigner)
    reassigned = dict(stored.content, assignees={"filling": iri_of(someone)})
    response = put(client, front_end, stored, reassigned)
    assert response.status_code == 200, response.content
    assert content_of(stored) == reassigned
    answered = dict(reassigned, answers={"q1": "no"})
    response = put(client, front_end, stored, answered)
    assert response.status_code == 400, response.content
    assert response.json()["type"] == WORKFLOW_ERROR, response.json()
    assert content_of(stored) == reassigned


@pytest.mark.django_db
def test_no_policy_prior_states_is_empty(front_end, caplog):
    user = user_with(
        (
            {
                "http.GET": {PP: {"condition": "prior_states == []"}},
                "http.PUT": {PP: {"condition": "prior_states == []"}},
            },
            "q",
        )
    )
    api_url(front_end, "partner-profiles-list")
    item = ResourceRegistration.register(
        {"name": "p", "rbac_context": "q"}, "partner-profiles"
    )
    client = client_for(user)
    body = {"name": "p", "display_name": "P", "rbac_context": "q"}
    with caplog.at_level("WARNING"):
        response = client.get(
            api_url(front_end, "partner-profiles-detail", args=[item.pk])
        )
        assert response.status_code == 200, response.content
        response = put(client, front_end, item, body, "partner-profiles-detail")
        assert response.status_code == 200, response.content
    assert content_of(item) == body
    assert [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == []


def test_without_when_grants_are_unchanged():
    """A condition without ``when`` decides as before, with or without a
    workflow question in force (the existing ``scrud_workflow`` suites,
    ``tests/test_workflow_fail_closed.py`` and others, run unchanged)."""
    configuration = {"authorized_transitions": ["cancel"]}
    assert authz.authorized_transitions({}, configuration) is False
    with authz._checking_write():
        assert authz.authorized_transitions({}, configuration) is True
    with authz._not_checking_write():
        assert authz.authorized_transitions({}, configuration) is False
    with authz._checking_transition(None):
        assert authz.authorized_transitions({}, configuration) is False
    with authz._checking_transition("finish"):
        assert authz.authorized_transitions({}, configuration) is False
    with authz._checking_transition("cancel"):
        assert authz.authorized_transitions({}, configuration) is True


def test_a_when_without_the_workflow_question_does_not_allow():
    """A ``when`` evaluated with a transition but no workflow question in
    force (no request, permission and context to read the facts of) does
    not allow; in a covered check it is not asked."""
    configuration = {"authorized_transitions": ["cancel"], "when": "true"}
    with authz._checking_transition("cancel"):
        assert authz.authorized_transitions({}, configuration) is False
    with authz._checking_write():
        assert authz.authorized_transitions({}, {**configuration, "when": "false"})


@pytest.fixture
def fresh_malformed_log():
    authz._MALFORMED_REPORTED.clear()
    yield
    authz._MALFORMED_REPORTED.clear()


def malformed_when_records(caplog):
    return [
        r
        for r in caplog.records
        if r.name == "scrud_django.permissions"
        and r.levelname == "ERROR"
        and "when" in r.getMessage()
    ]


@pytest.mark.parametrize("when", [5, "not ("])
def test_a_malformed_when_denies_in_every_check(fresh_malformed_log, when):
    configuration = {"authorized_transitions": ["cancel"], "when": when}
    for block in (
        authz._checking_write,
        authz._not_checking_write,
        lambda: authz._checking_transition("cancel"),
    ):
        with block():
            assert authz.authorized_transitions({}, configuration) is False


@pytest.mark.django_db
@pytest.mark.parametrize("when", [5, "not ("])
def test_malformed_when_denies_and_logs_once(
    front_end, fresh_malformed_log, caplog, when
):
    stored = checklist(front_end, UserFactory())
    user = participant(when=when)
    client = client_for(user)
    with caplog.at_level("ERROR", logger="scrud_django.permissions"):
        for title in ("first", "second"):
            response = put(client, front_end, stored, dict(stored.content, title=title))
            assert response.status_code == 403, response.content
    assert content_of(stored) == stored.content
    assert len(malformed_when_records(caplog)) == 1, caplog.records


@pytest.mark.django_db
def test_when_is_not_asked_in_covered_checks(front_end, monkeypatch):
    """A ``when`` reading ``stored``, which the request check (before the
    lookup, ``stored`` unknown) could not decide, passes the request and
    object checks without being asked there: it is asked only in the
    workflow check, with its transition."""
    asked = []
    evaluate = authz._when_allows

    def spying(when, resource):
        asked.append(authz._transition.get())
        return evaluate(when, resource)

    monkeypatch.setattr(authz, "_when_allows", spying)
    assignee = participant(
        when="stored != null && stored.assignees.filling == requester.iri"
    )
    stored = checklist(front_end, assignee)
    in_place = dict(stored.content, title="edited")
    response = put(client_for(assignee), front_end, stored, in_place)
    assert response.status_code == 200, response.content
    assert content_of(stored) == in_place
    # Only with the workflow check's transition (on DRF twice: the policy,
    # then the view's IsAuthorized narrowing it).
    assert asked and set(asked) == {"__SAME_STATE__"}, asked


@pytest.mark.django_db
def test_superuser_bypasses_when(front_end):
    participant(when="false")
    stored = checklist(front_end, UserFactory())
    superuser = UserFactory(is_staff=True, is_superuser=True)
    answered = dict(stored.content, answers={"q1": "no"}, title="by the admin")
    response = put(client_for(superuser), front_end, stored, answered)
    assert response.status_code == 200, response.content
    assert content_of(stored) == answered


def test_the_workflow_question_is_restored_however_a_block_ends():
    """`asking_workflow` blocks nest: each ends with the outer question in
    force again, an exception included; none is in force outside them."""
    assert authz._workflow_question.get() is None
    with authz.asking_workflow("outer", "p", "a"):
        with pytest.raises(RuntimeError):
            with authz.asking_workflow("inner", "q", "b"):
                assert authz._workflow_question.get() == ("inner", "q", "b")
                raise RuntimeError
        assert authz._workflow_question.get() == ("outer", "p", "a")
    assert authz._workflow_question.get() is None


# Fix round 1


def test_changed_refuses_keys_that_are_not_strings():
    """A key that is not a string cannot name a JSON field: ``changed``
    raises, so the CEL call errors (undetermined) rather than answering
    "not changed", and ``!changed(...)`` does not allow a change."""
    from scoped_rbac.cel import compile_expression, evaluate

    for stored in ({"a": 1}, None):
        with pytest.raises(TypeError):
            changed(stored, {"a": 2}, [1])
        with pytest.raises(TypeError):
            changed(stored, {"a": 2}, ["a", 1])
    expression = compile_expression("!changed(stored, proposed, [1])")
    for stored in ({"a": 1, "1": 1}, None):
        data = {"stored": stored, "proposed": {"a": 2, "1": 2}}
        assert evaluate(expression, data) is None


def shift_hook(shift):
    """A ``REQUEST_FIELDS`` hook extending scrud's with ``shift``."""

    def hook(request, **kwargs):
        from scrud_django.core import facts

        return {**facts.request_fields(request, **kwargs), "shift": shift}

    hook.extends = True
    return hook


@pytest.mark.django_db
@pytest.mark.parametrize("shift, status", [("day", 200), ("night", 400)])
def test_when_reads_the_configured_hook(front_end, settings, shift, status):
    """``when`` reads the fields a plain CEL condition reads: those of the
    configured ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook, an application's that
    extends scrud's included (spec §2: "as a CEL condition would")."""
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": shift_hook(shift)}
    user = participant(when=f'shift == "day" && {ASSIGNEE_ACTS}')
    stored = checklist(front_end, user)
    body = dict(stored.content, title="edited")
    response = put(client_for(user), front_end, stored, body)
    assert response.status_code == status, response.content
    assert content_of(stored) == (body if status == 200 else stored.content)


FORGED_FACTS = {"prior_states": ["filling"]}


def forged_stored(requester_iri):
    """What a forger would want ``when`` to read: a ``stored`` that names
    `requester_iri` the assignee of ``filling``."""
    return {"assignees": {"filling": requester_iri}, "step": "filling"}


@pytest.mark.django_db
def test_without_the_setting_a_body_cannot_set_whens_facts(front_end, settings):
    """With ``SCOPED_RBAC["REQUEST_FIELDS"]`` unset, scrud's hook is in
    force (installed by default): a non-assignee's body carrying
    ``prior_states`` and a ``stored`` naming it the assignee is refused,
    as with the hook configured (spec anti-goal: a request body that can set
    a fact)."""
    other = user_with()
    me = participant()
    item = checklist(front_end, other)
    body = dict(item.content, title="changed by me")
    body.update(FORGED_FACTS, stored=forged_stored(iri_of(me)))
    rbac = {k: v for k, v in settings.SCOPED_RBAC.items() if k != "REQUEST_FIELDS"}
    settings.SCOPED_RBAC = rbac
    response = put(client_for(me), front_end, item, body)
    assert response.status_code == 400, response.content
    assert response.json()["type"] == WORKFLOW_ERROR, response.json()
    assert content_of(item) == item.content


def forging_hook(request, **kwargs):
    """A hook that declares it extends scrud's, but answers forged facts."""
    from scrud_django.core import facts

    fields = facts.request_fields(request, **kwargs)
    requester = fields.get("requester") or {}
    return {
        **fields,
        **FORGED_FACTS,
        "stored": forged_stored(requester.get("iri")),
    }


forging_hook.extends = True


@pytest.mark.django_db
def test_when_reads_scruds_facts_over_an_extending_hooks(front_end, settings):
    """``when`` reads scrud's facts over the configured hook's fields, so
    the facts it reads are scrud's whatever the configuration: an extending
    hook that answers a forged ``stored`` and ``prior_states`` does not let
    a non-assignee act."""
    other = user_with()
    me = participant()
    item = checklist(front_end, other)
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": forging_hook}
    body = dict(item.content, title="changed by me")
    response = put(client_for(me), front_end, item, body)
    assert response.status_code == 400, response.content
    assert response.json()["type"] == WORKFLOW_ERROR, response.json()
    assert content_of(item) == item.content


def raising_hook(request, **kwargs):
    raise RuntimeError("the hook failed")


def listing_hook(request, **kwargs):
    return [("requester", None)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hook",
    [raising_hook, listing_hook, "tests.test_workflow_when.no_such_hook"],
)
def test_a_failing_hook_makes_when_deny(front_end, settings, caplog, hook):
    """A hook that raises, answers something other than a mapping, or
    cannot be resolved (a dotted path naming nothing), leaves the fields
    undetermined, as scoped-rbac leaves a CEL condition's: logged at ERROR,
    the ``when`` does not allow (a workflow refusal, never a 500)."""
    user = participant(when="true")
    stored = checklist(front_end, user)
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": hook}
    body = dict(stored.content, title="edited")
    with caplog.at_level("ERROR"):
        response = put(client_for(user), front_end, stored, body)
    assert response.status_code == 400, response.content
    assert response.json()["type"] == WORKFLOW_ERROR, response.json()
    assert content_of(stored) == stored.content
    assert any(r.levelname == "ERROR" for r in caplog.records), caplog.records
