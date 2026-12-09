"""Which workflow moves a user may make on a resource, as the whole PUT making
each would be decided without its body: yes, no or depends (#61, spec
``2026-12-08-may-act-and-my-work-design`` §1, ``scrud_django.core.moves``).

Content in one context with a policy: a two-state flow ``filling --submit-->
awaiting`` stored for a type of its own in "org"."""

from uuid import uuid4

import pytest
from django.test import RequestFactory
from django.utils.timezone import now
from scoped_rbac import iris

from scrud_django.core.moves import Answer, Move, Moves, may_act
from scrud_django.core.types import TypeOptions, register_type_options
from scrud_django.models import ResourceType
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import user_with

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


@pytest.fixture
def flow(db):
    """A type of a fresh IRI, stored, with the two-state policy stored in
    "org" (`policy` extra keys added to it) and the given hooks; its hooks
    are registered empty again afterwards."""
    registered = []

    def make(policy=None, **hooks):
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
        workflow_policy_resource_type()
        ResourceRegistration.register(
            {
                "resource_type": resource_type.type_uri,
                "rbac_context": "org",
                "initial_states": {"filling": 'state == "filling"'},
                "states": {"awaiting": 'state == "awaiting"'},
                "transitions": {"submit": {"from": "filling", "to": "awaiting"}},
                **(policy or {}),
            },
            "workflow-policies",
        )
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
