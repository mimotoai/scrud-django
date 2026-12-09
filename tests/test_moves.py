"""Which workflow moves a user may make on a resource, as the whole PUT making
each would be decided without its body: yes, no or depends (#61, spec
``2026-12-08-may-act-and-my-work-design`` §1, ``scrud_django.core.moves``).

A two-state flow ``filling --submit--> awaiting`` stored for a type of its
own in "org" (or in the contexts a test names)."""

import json
from uuid import uuid4

import pytest
from django.test import Client, RequestFactory
from django.utils.timezone import now
from scoped_rbac import access, iris

from scrud_django.core import authz, moves
from scrud_django.core.moves import Answer, Move, Moves, may_act
from scrud_django.core.types import TypeOptions, register_type_options, type_options
from scrud_django.models import Resource, ResourceType
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import user_with
from .front_ends import api_url

TODO = "tests://ToDo"

ASSIGNEE_ACTS = (
    "prior_states.exists(s, s in stored.assignees"
    " && stored.assignees[s] == requester.iri)"
)


def scrud_workflow(transitions, **extra):
    return {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": transitions,
            **extra,
        }
    }


def two_states(type_iri, extra=None):
    """The two-state policy of `type_iri`, `extra` keys added to it."""
    return {
        "resource_type": type_iri,
        "initial_states": {"filling": 'state == "filling"'},
        "states": {"awaiting": 'state == "awaiting"'},
        "transitions": {"submit": {"from": "filling", "to": "awaiting"}},
        **(extra or {}),
    }


def store_policy(type_iri, context, extra=None):
    """Store the two-state policy of `type_iri` (`extra` keys added to it)
    in `context`."""
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {**two_states(type_iri, extra), "rbac_context": context},
        "workflow-policies",
    )


@pytest.fixture
def flow(db):
    """A type of a fresh IRI, stored, with the two-state policy stored in
    each of `contexts` ("org" by default; `policy` extra keys added to it)
    and the given hooks; its hooks are registered empty again afterwards."""
    registered = []

    def make(policy=None, contexts=("org",), **hooks):
        suffix = uuid4().hex
        resource_type = ResourceType.objects.create(
            type_uri=f"tests://Flow-{suffix}",
            slug=f"flow-{suffix}",
            revision="1",
            etag=uuid4().hex,
            modified_at=now(),
        )
        register_type_options(
            resource_type.type_uri, TypeOptions(**hooks), slug=resource_type.slug
        )
        registered.append(resource_type)
        for context in contexts:
            store_policy(resource_type.type_uri, context, policy)
        return resource_type.type_uri

    yield make
    for resource_type in registered:
        register_type_options(
            resource_type.type_uri, TypeOptions(), slug=resource_type.slug
        )


def holding(type_iri, put):
    """A user holding `put` as their ``http.PUT`` grant on `type_iri` in
    "org"."""
    return user_with(({"http.PUT": {type_iri: put} if put else [type_iri]}, "org"))


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    return iris.user_iri(RequestFactory().get("/"), user)


def filling(**content):
    return {"rbac_context": "org", "state": "filling", **content}


def exits(moves):
    return {move.name: move.answer for move in moves.exits}


@pytest.mark.django_db
def test_unconditional_put_grant_answers_yes(flow):
    type_iri = flow()
    user = holding(type_iri, None)
    m = may_act(user, type_iri=type_iri, content=filling())
    assert m.states == ("filling",)
    assert m.exits == (Move("submit", "filling", "awaiting", Answer.YES),)
    assert m.in_place is Answer.YES


@pytest.mark.django_db
def test_no_grant_answers_no(flow):
    type_iri = flow()
    m = may_act(UserFactory(), type_iri=type_iri, content=filling())
    assert m.states == ("filling",)
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_listed_without_when_is_yes(flow):
    type_iri = flow()
    user = holding(type_iri, scrud_workflow(["submit"]))
    m = may_act(user, type_iri=type_iri, content=filling())
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_when_on_stored_decides(flow):
    """The README's Participant: the assignee of the stored state may move
    it along; another participant may not."""
    type_iri = flow()
    grant = scrud_workflow(["__SAME_STATE__", "submit"], when=ASSIGNEE_ACTS)
    assignee = holding(type_iri, grant)
    other = holding(type_iri, grant)
    content = filling(assignees={"filling": iri_of(assignee)})
    mine = may_act(assignee, type_iri=type_iri, content=content, pk=7)
    theirs = may_act(other, type_iri=type_iri, content=content, pk=7)
    assert exits(mine) == {"submit": Answer.YES}
    assert mine.in_place is Answer.YES
    assert exits(theirs) == {"submit": Answer.NO}
    assert theirs.in_place is Answer.NO


@pytest.mark.django_db
def test_when_on_proposed_is_depends(flow):
    """The README's Assigner: an in-place edit that leaves the answers
    alone depends on the body."""
    type_iri = flow()
    user = holding(
        type_iri,
        scrud_workflow(
            ["__SAME_STATE__"], when="!changed(stored, proposed, ['answers'])"
        ),
    )
    m = may_act(user, type_iri=type_iri, content=filling(answers={}))
    assert m.in_place is Answer.DEPENDS
    assert exits(m) == {"submit": Answer.NO}


@pytest.mark.django_db
def test_plain_body_field_grant_is_depends_for_owner_and_no_for_other(flow):
    """A plain-field condition reads the stored content in the object check
    (a definite no for a non-owner) and an unknown body in the workflow
    check (depends)."""
    type_iri = flow()
    owner = holding(type_iri, {"condition": "owner == requester.iri"})
    other = holding(type_iri, {"condition": "owner == requester.iri"})
    content = filling(owner=iri_of(owner))
    mine = may_act(owner, type_iri=type_iri, content=content)
    theirs = may_act(other, type_iri=type_iri, content=content)
    assert exits(mine) == {"submit": Answer.DEPENDS}
    assert mine.in_place is Answer.DEPENDS
    assert exits(theirs) == {"submit": Answer.NO}
    assert theirs.in_place is Answer.NO


def refuse(request, resource_type, body, context):
    return False


def allow(request, resource_type, body, context):
    return True


@pytest.mark.django_db
def test_checks_hook_refusal_is_no(flow):
    type_iri = flow(checks=(refuse,))
    user = holding(type_iri, None)
    m = may_act(user, type_iri=type_iri, content=filling())
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_checks_hook_refuses_superusers_too(flow):
    type_iri = flow(checks=(refuse,))
    superuser = UserFactory(is_superuser=True)
    m = may_act(superuser, type_iri=type_iri, content=filling())
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_hooked_type_caps_yes_at_depends(flow):
    """The type's hooks narrow a transition by its body (``narrow``) and
    check the saved resource: an allowed move depends on the body."""
    type_iri = flow(checks=(allow,))
    user = holding(type_iri, None)
    m = may_act(user, type_iri=type_iri, content=filling())
    assert exits(m) == {"submit": Answer.DEPENDS}
    assert m.in_place is Answer.DEPENDS


@pytest.mark.django_db
def test_a_hook_that_fails_propagates(flow):
    """A hook raising anything but a refusal is an error, as on the
    route."""

    def broken(request, resource_type, body, context):
        raise RuntimeError("the hook failed")

    type_iri = flow(checks=(broken,))
    with pytest.raises(RuntimeError, match="the hook failed"):
        may_act(holding(type_iri, None), type_iri=type_iri, content=filling())


@pytest.mark.django_db
def test_restrict_update_without_in_place_is_none(flow):
    type_iri = flow({"restrict_update": ["filling"]})
    m = may_act(holding(type_iri, None), type_iri=type_iri, content=filling())
    assert m.in_place is None
    assert exits(m) == {"submit": Answer.YES}


@pytest.mark.django_db
def test_restrict_update_asks_its_in_place_transition(flow):
    """A ``restrict_update`` state is edited in place only through the
    transition leading from it to itself alone, asked by its name."""
    type_iri = flow(
        {
            "restrict_update": ["filling"],
            "transitions": {
                "submit": {"from": "filling", "to": "awaiting"},
                "amend": {"from": "filling", "to": "filling"},
            },
        }
    )
    amender = holding(type_iri, scrud_workflow(["amend"]))
    submitter = holding(type_iri, scrud_workflow(["submit"]))
    amends = may_act(amender, type_iri=type_iri, content=filling())
    submits = may_act(submitter, type_iri=type_iri, content=filling())
    assert amends.in_place is Answer.YES
    assert exits(amends) == {"submit": Answer.NO}
    assert submits.in_place is Answer.NO
    assert exits(submits) == {"submit": Answer.YES}


@pytest.mark.django_db
def test_in_place_named_by_a_transition_listing_several_states(flow):
    """A transition leading from a state to itself among others names the
    in-place edit of a state not in ``restrict_update``."""
    type_iri = flow(
        {
            "transitions": {
                "rework": {
                    "from": ["filling", "awaiting"],
                    "to": ["filling", "awaiting"],
                },
            },
        }
    )
    user = holding(type_iri, scrud_workflow(["rework"]))
    m = may_act(user, type_iri=type_iri, content=filling())
    assert m.exits == (Move("rework", "filling", "awaiting", Answer.YES),)
    assert m.in_place is Answer.YES
    same_state = holding(type_iri, scrud_workflow(["__SAME_STATE__"]))
    assert may_act(same_state, type_iri=type_iri, content=filling()).in_place is (
        Answer.NO
    )


@pytest.mark.django_db
def test_type_without_policy_has_no_moves(db):
    user = UserFactory()
    m = may_act(user, type_iri=f"tests://Unruled-{uuid4().hex}", content=filling())
    assert m == Moves((), (), None)


@pytest.mark.django_db
def test_grants_only_superuser_gets_their_grants(flow):
    type_iri = flow()
    su = UserFactory(is_superuser=True)
    m = may_act(su, type_iri=type_iri, content=filling(), grants_only=True)
    assert m.exits and all(e.answer is Answer.NO for e in m.exits)
    assert m.in_place is Answer.NO
    assert su.is_superuser  # the caller's object is not mutated
    assert type(su).objects.get(pk=su.pk).is_superuser  # the copy was never saved


@pytest.mark.django_db
def test_grants_only_superuser_keeps_their_grants(flow):
    type_iri = flow()
    su = holding(type_iri, scrud_workflow(["submit"]))
    su.is_superuser = True
    su.save()
    m = may_act(su, type_iri=type_iri, content=filling(), grants_only=True)
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_superuser_without_grants_only_is_yes(flow):
    type_iri = flow()
    su = UserFactory(is_superuser=True)
    m = may_act(su, type_iri=type_iri, content=filling())
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.YES


def url_iri(request, user):
    """A ``USER_IRI`` hook building a URL from the request."""
    return request.build_absolute_uri(f"/users/{user.pk}")


@pytest.mark.django_db
def test_like_gives_the_live_requests_host_and_scheme(flow, settings):
    """The asking request copies `like`'s host and scheme, so a
    ``USER_IRI`` hook building URLs names the requester as the live request
    does; nothing is written to `like`."""
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "USER_IRI": url_iri}
    type_iri = flow()
    owner = holding(type_iri, {"condition": "stored.owner == requester.iri"})
    like = RequestFactory().get("/", secure=True, HTTP_HOST="testserver")
    content = filling(owner=url_iri(like, owner))
    assert content["owner"].startswith("https://testserver/")
    before = dict(vars(like))
    m = may_act(owner, type_iri=type_iri, content=content, like=like)
    assert exits(m) == {"submit": Answer.YES}
    assert vars(like) == before


# Contexts (spec §1, "States and moves, per context, as the write"): those an
# update keeping the stored contexts asks, each answering as the write would
# be decided there; a move's answer is the worst over them.


def in_contexts(*contexts, **content):
    return {"rbac_context": list(contexts), "state": "filling", **content}


@pytest.mark.django_db
def test_a_context_that_says_no_makes_no(flow):
    type_iri = flow(contexts=("a", "b"))
    user = user_with(({"http.PUT": [type_iri]}, "a"))
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert m.states == ("filling",)
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO
    both = user_with(({"http.PUT": [type_iri]}, "a"), ({"http.PUT": [type_iri]}, "b"))
    m = may_act(both, type_iri=type_iri, content=in_contexts("a", "b"))
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.YES


@pytest.mark.django_db
def test_a_context_whose_policy_lacks_the_move_is_no(flow):
    """The policy in "b" has no ``submit``: the write making it would be
    refused there, unless a superuser's, which overrides it there."""
    type_iri = flow(contexts=("a",))
    store_policy(
        type_iri,
        "b",
        {"transitions": {"reopen": {"from": "awaiting", "to": "filling"}}},
    )
    grant = {"http.PUT": [type_iri]}
    user = user_with((grant, "a"), (grant, "b"))
    content = in_contexts("a", "b")
    m = may_act(user, type_iri=type_iri, content=content)
    assert m.states == ("filling",)
    assert m.exits == (Move("submit", "filling", "awaiting", Answer.NO),)
    assert m.in_place is Answer.YES
    superuser = UserFactory(is_superuser=True)
    assert exits(may_act(superuser, type_iri=type_iri, content=content)) == {
        "submit": Answer.YES
    }


@pytest.mark.django_db
def test_a_move_is_named_in_each_context_by_its_policy(flow):
    """The policy in "b" defines the same states and names the move between
    them ``park``: the PUT making ``submit`` in "a" makes ``park`` in "b".
    Each move is listed once per ``(from, to, name)``, in the order first
    seen."""
    type_iri = flow(contexts=("a",))
    store_policy(
        type_iri,
        "b",
        {"transitions": {"park": {"from": "filling", "to": "awaiting"}}},
    )
    grant = {"http.PUT": [type_iri]}
    user = user_with((grant, "a"), (grant, "b"))
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert m.exits == (
        Move("submit", "filling", "awaiting", Answer.YES),
        Move("park", "filling", "awaiting", Answer.YES),
    )
    assert m.in_place is Answer.YES
    submitter = user_with(
        ({"http.PUT": {type_iri: scrud_workflow(["submit"])}}, "a"),
        ({"http.PUT": {type_iri: scrud_workflow(["submit"])}}, "b"),
    )
    m = may_act(submitter, type_iri=type_iri, content=in_contexts("a", "b"))
    assert exits(m) == {"submit": Answer.NO, "park": Answer.NO}


# The policy in "b" defines its states otherwise ("open" and "closed"): a
# body in "awaiting" in "a" may be in either there.
OTHER_STATES = {
    "initial_states": {"open": 'state == "filling"'},
    "states": {"closed": 'state == "awaiting"'},
    "transitions": {"close": {"from": "open", "to": "closed"}},
}


@pytest.mark.django_db
def test_a_context_defining_its_states_otherwise_depends(flow):
    type_iri = flow(contexts=("a",))
    store_policy(type_iri, "b", OTHER_STATES)
    user = user_with(
        ({"http.PUT": [type_iri]}, "a"),
        ({"http.PUT": {type_iri: scrud_workflow(["close"])}}, "b"),
    )
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert m.states == ("filling", "open")
    assert m.exits == (
        Move("submit", "filling", "awaiting", Answer.DEPENDS),
        Move("close", "open", "closed", Answer.DEPENDS),
    )
    assert m.in_place is Answer.DEPENDS


@pytest.mark.django_db
def test_a_context_defining_its_states_otherwise_refusing_each_is_no(flow):
    type_iri = flow(contexts=("a",))
    store_policy(type_iri, "b", OTHER_STATES)
    user = user_with(
        ({"http.PUT": [type_iri]}, "a"),
        ({"http.PUT": {type_iri: scrud_workflow(["reopen"])}}, "b"),
    )
    content = in_contexts("a", "b")
    m = may_act(user, type_iri=type_iri, content=content)
    assert exits(m) == {"submit": Answer.NO, "close": Answer.NO}
    assert m.in_place is Answer.NO
    superuser = UserFactory(is_superuser=True)
    m = may_act(superuser, type_iri=type_iri, content=content)
    assert exits(m) == {"submit": Answer.YES, "close": Answer.YES}
    assert m.in_place is Answer.YES


@pytest.mark.django_db
def test_a_context_defining_its_states_otherwise_with_one_allowed_never_yes(flow):
    """Every transition "b" allows from "open" is allowed, yet a body may be
    in a state "b" has no transition to: depends, not yes."""
    type_iri = flow(contexts=("a",))
    store_policy(type_iri, "b", OTHER_STATES)
    grant = {"http.PUT": [type_iri]}
    user = user_with((grant, "a"), (grant, "b"))
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert exits(m) == {"submit": Answer.DEPENDS, "close": Answer.DEPENDS}
    assert m.in_place is Answer.DEPENDS


@pytest.mark.django_db
def test_a_context_without_policy_and_a_scrud_workflow_grant_is_no(flow):
    """In "b" no policy applies: a grant conditioned on ``scrud_workflow``
    allows nothing there (`authorize_without_policy`)."""
    type_iri = flow(contexts=("a",))
    grant = {"http.PUT": {type_iri: scrud_workflow(["__SAME_STATE__", "submit"])}}
    user = user_with((grant, "a"), (grant, "b"))
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert m.states == ("filling",)
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_a_context_without_policy_and_an_unconditional_grant_is_yes(flow):
    type_iri = flow(contexts=("a",))
    user = user_with(
        ({"http.PUT": {type_iri: scrud_workflow(["__SAME_STATE__", "submit"])}}, "a"),
        ({"http.PUT": [type_iri]}, "b"),
    )
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.YES


@pytest.mark.django_db
def test_a_context_without_policy_and_no_grant_there_is_no(flow):
    """Without a grant in "b" the write's request check refuses there."""
    type_iri = flow(contexts=("a",))
    user = user_with(({"http.PUT": [type_iri]}, "a"))
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO


@pytest.mark.django_db
def test_a_context_without_policy_and_a_body_grant_depends(flow):
    """A plain-field grant in "b" reads the body, unknown there."""
    type_iri = flow(contexts=("a",))
    user = user_with(
        ({"http.PUT": [type_iri]}, "a"),
        ({"http.PUT": {type_iri: {"condition": "x == 1"}}}, "b"),
    )
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b", x=1))
    assert exits(m) == {"submit": Answer.DEPENDS}
    assert m.in_place is Answer.DEPENDS


def overlapping(**extra):
    """``filling`` content that is ``flagged`` is in "review" too."""
    return {
        "states": {
            "awaiting": 'state == "awaiting"',
            "review": "flagged == true",
        },
        "transitions": {
            "submit": {"from": "filling", "to": "awaiting"},
            "approve": {"from": "review", "to": "awaiting"},
        },
        **extra,
    }


@pytest.mark.django_db
def test_overlapping_states_answer_no_and_list_states(flow):
    """Today's write refuses an update of content in several states
    (``WorkflowAmbiguousStateError``) for all but superusers."""
    type_iri = flow(overlapping())
    user = holding(type_iri, None)
    m = may_act(user, type_iri=type_iri, content=filling(flagged=True))
    assert set(m.states) == {"filling", "review"}
    assert m.exits == (
        Move("submit", "filling", "awaiting", Answer.NO),
        Move("approve", "review", "awaiting", Answer.NO),
    )
    assert m.in_place is None


@pytest.fixture
def asked_transitions(monkeypatch):
    """The transitions `may_act`'s workflow part asks, in order."""
    asked = []
    checking = moves._checking_transition

    def recording(transition):
        asked.append(transition)
        return checking(transition)

    monkeypatch.setattr(moves, "_checking_transition", recording)
    return asked


@pytest.mark.django_db
def test_overlapping_states_superuser_override_is_yes(flow, asked_transitions):
    """A superuser's write overrides the refusal: each move is asked as
    ``__OVERRIDE__``."""
    type_iri = flow(overlapping())
    superuser = UserFactory(is_superuser=True)
    m = may_act(superuser, type_iri=type_iri, content=filling(flagged=True))
    assert set(m.states) == {"filling", "review"}
    assert exits(m) == {"submit": Answer.YES, "approve": Answer.YES}
    assert m.in_place is Answer.YES
    assert set(asked_transitions) == {"__OVERRIDE__"}


@pytest.mark.django_db
def test_overlapping_states_superuser_answers_as_the_hooks(flow):
    """The type's hooks still apply to a superuser's override."""
    content = filling(flagged=True)
    superuser = UserFactory(is_superuser=True)
    refused = may_act(
        superuser, type_iri=flow(overlapping(), checks=(refuse,)), content=content
    )
    capped = may_act(
        superuser, type_iri=flow(overlapping(), checks=(allow,)), content=content
    )
    assert set(exits(refused).values()) == {Answer.NO}
    assert refused.in_place is Answer.NO
    assert set(exits(capped).values()) == {Answer.DEPENDS}
    assert capped.in_place is Answer.DEPENDS


@pytest.mark.django_db
def test_overlapping_states_grants_only_superuser_is_no(flow):
    type_iri = flow(overlapping())
    superuser = UserFactory(is_superuser=True)
    m = may_act(
        superuser, type_iri=type_iri, content=filling(flagged=True), grants_only=True
    )
    assert set(exits(m).values()) == {Answer.NO}
    assert m.in_place is None


@pytest.mark.django_db
def test_content_in_no_state_has_no_moves(flow):
    type_iri = flow()
    content = {"rbac_context": "org", "state": "nonsense"}
    assert may_act(holding(type_iri, None), type_iri=type_iri, content=content) == (
        Moves((), (), None)
    )


@pytest.mark.django_db
def test_content_in_no_state_superuser_overrides_in_place(flow, asked_transitions):
    type_iri = flow()
    content = {"rbac_context": "org", "state": "nonsense"}
    superuser = UserFactory(is_superuser=True)
    assert may_act(superuser, type_iri=type_iri, content=content) == (
        Moves((), (), Answer.YES)
    )
    assert asked_transitions == ["__OVERRIDE__"]


@pytest.mark.django_db
def test_restrict_update_superuser_overrides_in_place(flow, asked_transitions):
    """A ``restrict_update`` state without an in-place transition: the
    superuser's edit in place is an override."""
    type_iri = flow({"restrict_update": ["filling"]})
    superuser = UserFactory(is_superuser=True)
    m = may_act(superuser, type_iri=type_iri, content=filling())
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.YES
    assert asked_transitions == ["submit", "__OVERRIDE__"]


@pytest.mark.django_db
def test_no_context_is_superuser_only(flow, settings):
    """Content in no context (an empty ``rbac_context``; none at all is the
    default context ``""``) is checked under the settings default, and only
    a superuser may make its transitions."""
    type_iri = flow(contexts=())
    settings.SCRUD_WORKFLOW = {
        "DEFAULT_WORKFLOW_POLICIES": {type_iri: two_states(type_iri)}
    }
    content = {"state": "filling", "rbac_context": []}
    grant = {"http.PUT": [type_iri]}
    user = user_with((grant, "org"), (grant, ""))
    m = may_act(user, type_iri=type_iri, content=content)
    assert m.states == ("filling",)
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO
    superuser = UserFactory(is_superuser=True)
    m = may_act(superuser, type_iri=type_iri, content=content)
    assert exits(m) == {"submit": Answer.YES}
    assert m.in_place is Answer.YES
    m = may_act(superuser, type_iri=type_iri, content=content, grants_only=True)
    assert exits(m) == {"submit": Answer.NO}


@pytest.mark.django_db
def test_no_context_decides_superusers_as_the_write(flow, settings):
    """In context ``None`` the write asks ``access.may_act_on`` with no
    contexts, which reads ``is_superuser`` alone: an inactive superuser is
    answered as it decides, yes."""
    type_iri = flow(contexts=())
    settings.SCRUD_WORKFLOW = {
        "DEFAULT_WORKFLOW_POLICIES": {type_iri: two_states(type_iri)}
    }
    content = {"state": "filling", "rbac_context": []}
    inactive = UserFactory(is_superuser=True, is_active=False)
    request = RequestFactory().put("/")
    request.user = inactive
    assert access.may_act_on(request, access.Permission("http.PUT", type_iri), {}, [])
    m = may_act(inactive, type_iri=type_iri, content=content)
    assert exits(m) == {"submit": Answer.YES}


@pytest.mark.django_db
def test_a_policy_for_a_type_not_stored_is_a_lookup_error(flow):
    type_iri = flow()
    ResourceType.objects.filter(type_uri=type_iri).delete()
    with pytest.raises(LookupError, match=type_iri):
        may_act(holding(type_iri, None), type_iri=type_iri, content=filling())


@pytest.mark.django_db
def test_an_object_refusal_asks_no_workflow(flow, asked_transitions, monkeypatch):
    """A definite refusal of the object check answers every move no: the
    workflow part is not asked."""
    whens = []
    when_result = authz._when_result
    monkeypatch.setattr(
        authz, "_when_result", lambda *a: whens.append(a) or when_result(*a)
    )
    type_iri = flow(contexts=("a",), checks=(refuse,))
    grant = {"http.PUT": {type_iri: scrud_workflow(["submit"], when="true")}}
    user = user_with((grant, "a"), (grant, "b"))
    m = may_act(user, type_iri=type_iri, content=in_contexts("a", "b"))
    assert exits(m) == {"submit": Answer.NO}
    assert m.in_place is Answer.NO
    assert asked_transitions == []
    assert whens == []


@pytest.mark.django_db
def test_like_gives_the_host_django_resolved(flow, settings):
    """The asking request takes `like`'s host as Django resolves it
    (``get_host``), a forwarded host included where the settings trust
    it."""
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "USER_IRI": url_iri}
    settings.ALLOWED_HOSTS = ["internal.example", "public.example"]
    type_iri = flow()
    owner = holding(type_iri, {"condition": "stored.owner == requester.iri"})
    like = RequestFactory().get(
        "/", HTTP_HOST="internal.example", HTTP_X_FORWARDED_HOST="public.example"
    )
    content = filling(owner=f"http://public.example/users/{owner.pk}")
    settings.USE_X_FORWARDED_HOST = True
    m = may_act(owner, type_iri=type_iri, content=content, like=like)
    assert exits(m) == {"submit": Answer.YES}
    settings.USE_X_FORWARDED_HOST = False
    m = may_act(owner, type_iri=type_iri, content=content, like=like)
    assert exits(m) == {"submit": Answer.NO}


def assert_untouched(request, before):
    """`request` holds what it held (`before`, its ``vars``), the same
    objects, and nothing of scrud's."""
    after = vars(request)
    assert not [name for name in after if name.startswith("_scrud")]
    assert after.keys() == before.keys()
    assert all(after[name] is before[name] for name in before)


@pytest.mark.django_db
def test_may_act_leaves_nothing_on_like(flow):
    type_iri = flow()
    live_user = holding(type_iri, None)
    like = RequestFactory().put("/")
    like.user = live_user
    cached = access.policy_for(like)
    before = dict(vars(like))
    other = holding(type_iri, scrud_workflow(["submit"], when=ASSIGNEE_ACTS))
    content = filling(assignees={"filling": iri_of(other)})
    m = may_act(other, type_iri=type_iri, content=content, like=like)
    assert exits(m) == {"submit": Answer.YES}
    assert_untouched(like, before)
    assert like.user is live_user
    assert access.policy_for(like) is cached


@pytest.mark.drf
@pytest.mark.django_db
def test_may_act_leaves_nothing_on_a_drf_like(flow):
    from rest_framework.request import Request

    type_iri = flow()
    live_user = holding(type_iri, None)
    like = Request(RequestFactory().put("/"))
    like.user = live_user
    cached = access.policy_for(like)
    before, before_inner = dict(vars(like)), dict(vars(like._request))
    other = holding(type_iri, scrud_workflow(["submit"]))
    m = may_act(other, type_iri=type_iri, content=filling(), like=like)
    assert exits(m) == {"submit": Answer.YES}
    assert_untouched(like, before)
    assert_untouched(like._request, before_inner)
    assert like.user is live_user
    assert access.policy_for(like) is cached


@pytest.mark.django_db
@pytest.mark.parametrize("front_end", ["ninja"], indirect=True)
def test_asking_inside_a_live_write_leaves_its_facts(flow, front_end):
    """A type hook of a real PUT asks `may_act` for another user about
    another resource: each check of the PUT gets the answer asked outside
    it, and the PUT's own conditions read its own facts (``proposed.x``)."""
    flow_iri = flow()
    other = holding(
        flow_iri, scrud_workflow(["__SAME_STATE__", "submit"], when=ASSIGNEE_ACTS)
    )
    flow_content = filling(assignees={"filling": iri_of(other)})
    outside = may_act(other, type_iri=flow_iri, content=flow_content, pk=7)
    assert exits(outside) == {"submit": Answer.YES}
    assert outside.in_place is Answer.YES

    inside = []

    def asks_for_another(request, resource_type, body, context):
        inside.append(may_act(other, type_iri=flow_iri, content=flow_content, pk=7))
        return True

    writer = user_with(
        (
            {"http.GET": [TODO], "http.PUT": {TODO: {"condition": "proposed.x == 1"}}},
            "org",
        )
    )
    todo = ResourceRegistration.register(
        {"title": "t", "status": "not started", "x": 0, "rbac_context": "org"},
        "todos",
    )
    client = Client()
    client.force_login(writer)

    def put(x):
        return client.put(
            api_url(front_end, "todos-detail", args=[todo.pk]),
            json.dumps(
                {"title": "t", "status": "not started", "x": x, "rbac_context": "org"}
            ),
            content_type="application/json",
            HTTP_IF_MATCH="*",
            HTTP_ACCEPT="application/json",
        )

    before = type_options(TODO)
    register_type_options(TODO, TypeOptions(checks=(asks_for_another,)), slug="todos")
    try:
        refused = put(2)
        assert refused.status_code == 403, refused.content
        allowed = put(1)
        assert allowed.status_code == 200, allowed.content
    finally:
        register_type_options(TODO, before, slug="todos")
    assert len(inside) >= 4
    assert all(answer == outside for answer in inside)
    assert type(todo).objects.get(pk=todo.pk).content["x"] == 1


def stored_flow_resource(type_iri, user, **content):
    """A stored resource of `type_iri` in "org" in the state filling."""
    resource_type = ResourceType.objects.get(type_uri=type_iri)
    return Resource.objects.create(
        resource_type=resource_type,
        content=filling(**content),
        etag=uuid4().hex,
        modified_at=now(),
    )


@pytest.mark.django_db
def test_may_act_on_reads_the_stored_resource(flow):
    type_iri = flow()
    user = holding(type_iri, None)
    resource = stored_flow_resource(type_iri, user)
    assert moves.may_act_on(user, resource) == may_act(
        user, type_iri=type_iri, content=resource.content, pk=resource.pk
    )
    assert exits(moves.may_act_on(user, resource)) == {"submit": Answer.YES}


@pytest.fixture
def three_rows(flow):
    """A user whose ``http.PUT`` grant is the plain condition ``owner ==
    requester.iri``, and three stored resources, in pk order: theirs
    (submit depends: the workflow check reads the unknown body), another's
    (no: the object check reads the stored owner) and theirs again
    (depends)."""
    type_iri = flow()
    user = holding(type_iri, {"condition": "owner == requester.iri"})
    mine = iri_of(user)
    rows = [
        stored_flow_resource(type_iri, user, owner=mine),
        stored_flow_resource(type_iri, user, owner="someone-else"),
        stored_flow_resource(type_iri, user, owner=mine),
    ]
    return user, rows


@pytest.mark.django_db
def test_actionable_yields_only_rows_with_a_real_exit(flow):
    type_iri = flow()
    user = holding(type_iri, scrud_workflow(["submit"], when=ASSIGNEE_ACTS))
    mine = iri_of(user)
    yes = stored_flow_resource(type_iri, user, assignees={"filling": mine})
    stored_flow_resource(type_iri, user, assignees={"filling": "someone-else"})
    qs = Resource.objects.filter(resource_type__type_uri=type_iri).order_by("pk")
    found = list(moves.actionable(user, qs))
    assert [r.pk for r, _ in found] == [yes.pk]
    assert exits(found[0][1]) == {"submit": Answer.YES}


@pytest.mark.django_db
def test_actionable_yields_depends_rows(three_rows):
    user, rows = three_rows
    qs = Resource.objects.filter(pk__in=[r.pk for r in rows]).order_by("pk")
    found = {r.pk: exits(m)["submit"] for r, m in moves.actionable(user, qs)}
    assert found == {
        rows[0].pk: Answer.DEPENDS,
        rows[2].pk: Answer.DEPENDS,
    }


@pytest.mark.django_db
def test_actionable_keeps_queryset_order(three_rows):
    user, rows = three_rows
    qs = Resource.objects.filter(pk__in=[r.pk for r in rows])
    ascending = [r.pk for r, _ in moves.actionable(user, qs.order_by("pk"))]
    descending = [r.pk for r, _ in moves.actionable(user, qs.order_by("-pk"))]
    assert ascending == [rows[0].pk, rows[2].pk]
    assert descending == ascending[::-1]


@pytest.mark.django_db
def test_actionable_takes_any_iterable(three_rows):
    user, rows = three_rows
    found = moves.actionable(user, (r for r in reversed(rows)))
    assert [r.pk for r, _ in found] == [rows[2].pk, rows[0].pk]


@pytest.mark.django_db
def test_actionable_cap_counts_examined_rows(three_rows):
    user, rows = three_rows
    qs = Resource.objects.filter(pk__in=[r.pk for r in rows]).order_by("pk")
    examined = moves.Examined()
    found = list(moves.actionable(user, qs, limit=2, examined=examined))
    assert examined.count == 2 and examined.capped is True
    assert [r.pk for r, _ in found] == [rows[0].pk]


@pytest.mark.django_db
def test_actionable_exactly_at_the_cap_is_not_capped(three_rows):
    user, rows = three_rows
    qs = Resource.objects.filter(pk__in=[r.pk for r in rows[:2]]).order_by("pk")
    examined = moves.Examined()
    list(moves.actionable(user, qs, limit=2, examined=examined))
    assert examined.count == 2 and examined.capped is False


@pytest.mark.django_db
def test_actionable_builds_the_policy_once(three_rows, monkeypatch):
    user, rows = three_rows
    built = []
    real = access._build_policy_for

    def counting(request):
        built.append(request)
        return real(request)

    monkeypatch.setattr(access, "_build_policy_for", counting)
    qs = Resource.objects.filter(pk__in=[r.pk for r in rows]).order_by("pk")
    assert len(list(moves.actionable(user, qs))) == 2
    assert len(built) == 1


@pytest.mark.django_db
def test_actionable_looks_up_each_type_and_policy_once(flow):
    """`actionable` reads a type's row, and its workflow policies in the
    rows' contexts, once for all its rows: not once per row."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    type_iri = flow()
    user = holding(type_iri, None)
    rows = [stored_flow_resource(type_iri, user) for _ in range(5)]

    def reading(captured, table):
        quoted = connection.ops.quote_name(table)
        return [q for q in captured if f"FROM {quoted}" in q["sql"]]

    # The first ask registers what the process has not yet (once).
    list(moves.actionable(user, rows[:1]))
    with CaptureQueriesContext(connection) as captured:
        assert len(list(moves.actionable(user, rows))) == 5

    types = reading(captured.captured_queries, "scrud_django_resourcetype")
    policies = reading(captured.captured_queries, "scrud_django_resource")
    assert len(types) == 1, [q["sql"] for q in types]
    assert len(policies) == 1, [q["sql"] for q in policies]
