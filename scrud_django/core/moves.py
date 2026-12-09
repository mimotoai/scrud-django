"""Which workflow moves a user may make on a resource now (#61, spec
``2026-12-08-may-act-and-my-work-design`` §1).

`may_act` lists the moves out of a resource's state and answers each as the
whole PUT making it would be decided, as far as that can be told without
its body: `Answer.YES` (allowed whatever the body, provided it sits in the
target state), `Answer.NO` (refused whatever the body) or `Answer.DEPENDS`
(anything else). It asks on a request of its own (`_asking_request`),
never the caller's, under marks that are positively scoped
(`scrud_django.core.facts.asking_move`), with the decision code the write
itself uses:

- the PUT's object check on the stored content
  (`scrud_django.core.resources.stored_write_decision`: the type's hooks,
  then the grants), with ``scrud_workflow`` allowing, as in a write's other
  checks (`scrud_django.core.authz._checking_write`);
- the workflow check of the move in the content's context: the user's
  policy evaluated three-valued for ``http.PUT`` on the type
  (``RootPolicy.evaluate``), with the move as the transition
  (`scrud_django.core.authz._checking_transition`), reading the facts of
  the hypothetical move (``stored`` the content, ``proposed`` unknown) and
  an unknown body: a condition reading what the PUT would write is
  undetermined (`scrud_django.core.authz.answering_undetermined`).

A type with hooks caps every answer at depends: its ``checks`` narrow the
transition by the body (``narrow``) and check the saved resource, neither
of which is known here.
"""

import copy
import enum
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from django.http import HttpRequest
from scoped_rbac import access
from scoped_rbac.policy import Decision, Permission

from scrud_django.core.authz import (
    _checking_transition,
    _checking_write,
    answering_undetermined,
    asking_workflow,
    condition_resource,
)
from scrud_django.core.decisions import normalized_contexts_after
from scrud_django.core.facts import asking_move
from scrud_django.core.requirements import is_hook, requirement_leaves
from scrud_django.core.resources import stored_write_decision
from scrud_django.core.types import requirement_for
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import ResourceType
from scrud_django.registration import latest_revision_first, type_db
from scrud_django.workflow import (
    SAME_STATE,
    default_workflow_policy_for,
    workflow_policies_for,
)

__all__ = ["Answer", "Move", "Moves", "may_act"]


class Answer(enum.Enum):
    """What the PUT making a move would get, without its body."""

    YES = "yes"
    NO = "no"
    DEPENDS = "depends"


@dataclass(frozen=True)
class Move:
    """A move out of the content's state: the transition `name` of the
    policy, from `from_state` to `to_state`, and its `answer`."""

    name: str
    from_state: str
    to_state: str
    answer: Answer


@dataclass(frozen=True)
class Moves:
    """The moves a user may make on a resource's content.

    `states` are the states the content is in; `exits` the moves to another
    state, in the policy's order (``allowed_transitions``); `in_place` the
    answer for an edit that stays in the state, ``None`` when the policy
    has no in-place edit there (a ``restrict_update`` state without an
    in-place transition). A type with no workflow policy where the content
    is has no states, no exits and no in-place edit."""

    states: tuple[str, ...]
    exits: tuple[Move, ...]
    in_place: Answer | None


_ANSWERS = {
    Decision.ALLOWED: Answer.YES,
    Decision.DENIED: Answer.NO,
    Decision.UNDETERMINED: Answer.DEPENDS,
}

# The answers from best to worst: `_worst` keeps the last one any gives.
_ORDER = (Answer.YES, Answer.DEPENDS, Answer.NO)


def _answer(decision: Decision) -> Answer:
    """`decision` as an answer: allowed is yes, denied no, undetermined
    depends."""
    return _ANSWERS[decision]


def _worst(*answers: Answer) -> Answer:
    """The worst of `answers`: no if any is no, else depends if any
    depends, else yes."""
    return max(answers, key=_ORDER.index)


# The keys of a request's ``META`` that tell its host and scheme
# (``HttpRequest.get_host``, ``scheme``), which an asking request copies
# from the live request it is asked like.
_HOST_AND_SCHEME = ("SERVER_NAME", "SERVER_PORT", "HTTP_HOST", "wsgi.url_scheme")


class _AskingRequest(HttpRequest):
    """A request that answers the scheme its ``META`` names, as Django's
    ``WSGIRequest`` does, ``http`` by default."""

    def _get_scheme(self):
        return self.META.get("wsgi.url_scheme", "http")


def _asking_request(user, *, grants_only: bool, like) -> HttpRequest:
    """A fresh PUT request carrying `user`, with no body or session, on
    which `may_act` asks (its policy is built and cached there, never on a
    live request). Its host and scheme are `like`'s (a live request, read,
    never written to), so a ``USER_IRI`` hook building URLs names the user
    as there.

    With `grants_only`, a superuser is asked as a copy of them with
    ``is_superuser`` false: ``access.policy_for`` then builds their policy
    from their grants and the settings and staff defaults (scoped-rbac's
    builder, without its superuser bypass), and the workflow check does not
    take them for a superuser (`is_workflow_superuser`). The copy is never
    saved, and never leaves the asking request."""
    request = _AskingRequest()
    request.method = "PUT"
    if like is not None:
        for key in _HOST_AND_SCHEME:
            if key in like.META:
                request.META[key] = like.META[key]
    if grants_only and getattr(user, "is_superuser", False):
        user = copy.copy(user)
        user.is_superuser = False
    request.user = user
    return request


def may_act(
    user,
    *,
    type_iri: str,
    content: Mapping,
    contexts: Sequence[str] | None = None,
    pk=None,
    grants_only: bool = False,
    like=None,
) -> Moves:
    """The moves `user` may make on a resource of the type `type_iri` whose
    stored content is `content` (or the content about to be written), the
    item `pk` when it is stored, in `contexts` (by default its own,
    `rbac_contexts_of`), each answered as the PUT making it would be.

    The content's states are those of the type's workflow policy in its
    context (`workflow_policies_for`, as the workflow check looks it up).
    Each move out of its state, and its in-place edit, is answered with the
    worst of: the PUT's object check on the content (a refusal there is no
    for every move); the workflow check of the move there; and, for a type
    with hooks, depends. A superuser's moves are all yes (but where the
    type's hooks refuse) unless `grants_only`, which asks their grants
    alone (`_asking_request`). `like`, a live request, lends the asking
    request its host and scheme.

    A hook raising anything but a refusal propagates, as on the route.
    Content in several contexts, in a context without a policy beside one
    with, in no context, or in no state or several is not answered yet
    (``NotImplementedError``)."""
    contexts = rbac_contexts_of(content) if contexts is None else list(contexts)
    in_contexts = normalized_contexts_after(contexts, contexts)
    if in_contexts == (None,):
        policies = [(None, default_workflow_policy_for(type_iri))]
    else:
        policies = list(workflow_policies_for(type_iri, in_contexts))
    if all(policy is None for _, policy in policies):
        return Moves((), (), None)
    if len(policies) != 1 or policies[0][0] is None:
        raise NotImplementedError(
            "may_act answers content in one context with a workflow policy."
        )
    ((context, policy),) = policies
    states = tuple(policy.matching_states(content, policy.state_expressions))
    if len(states) != 1:
        raise NotImplementedError("may_act answers content in exactly one state.")
    (state,) = states

    asking = _asking_request(user, grants_only=grants_only, like=like)
    resource_type = _resource_type(type_iri)
    permission = Permission("http.PUT", type_iri)

    def asking_the_move():
        return asking_move(
            asking, stored=content, type_iri=type_iri, pk=pk, stored_contexts=contexts
        )

    def workflow(name):
        with (
            _checking_transition(name),
            asking_the_move(),
            asking_workflow(asking, permission, context),
            answering_undetermined(),
        ):
            return _answer(
                access.policy_for(asking).evaluate(
                    permission,
                    context,
                    condition_resource({}, context, every=True),
                )
            )

    with _checking_write(), asking_the_move():
        object_check = _answer(stored_write_decision(asking, resource_type, content))
    hooked = any(
        is_hook(leaf) for leaf in requirement_leaves(requirement_for(resource_type))
    )
    cap = Answer.DEPENDS if hooked else Answer.YES

    targets = policy.allowed_transitions.get(state, {})
    exits = tuple(
        Move(name, state, to, _worst(object_check, workflow(name), cap))
        for to, name in targets.items()
        if to != state
    )
    if state in policy.restrict_update:
        in_place_name = policy.in_place_transitions.get(state)
    else:
        in_place_name = targets.get(state, SAME_STATE)
    in_place = (
        None
        if in_place_name is None
        else _worst(object_check, workflow(in_place_name), cap)
    )
    return Moves(states, exits, in_place)


def _resource_type(type_iri: str) -> ResourceType:
    """The latest revision of the stored type `type_iri`, read where types
    are written (`registration.type_db`), with no registration retried:
    asking writes nothing. ``LookupError`` when none is stored."""
    row = latest_revision_first(
        ResourceType.objects.using(type_db()).filter(type_uri=type_iri)
    ).first()
    if row is None:
        raise LookupError(f"No resource type {type_iri!r} is stored.")
    return row
