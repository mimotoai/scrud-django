"""Which workflow moves a user may make on a resource now (#61, spec
``2026-12-08-may-act-and-my-work-design`` §1).

`may_act` lists the moves out of a resource's state and answers each as the
whole PUT making it would be decided, as far as that can be told without
its body: `Answer.YES` (allowed whatever the body, provided it sits in the
target state and keeps the content's contexts), `Answer.NO` (refused
whatever the body) or `Answer.DEPENDS` (anything else). It asks on a
request of its own (`_asking_request`), never the caller's, under marks
that are positively scoped (`scrud_django.core.facts.asking_move`), with
the decision code the write itself uses:

- the PUT's object check on the stored content
  (`scrud_django.core.resources.stored_write_decision`: the type's hooks,
  then the grants), with ``scrud_workflow`` allowing, as in a write's other
  checks (`scrud_django.core.authz._checking_write`);
- the workflow check of the move in each of the content's contexts, as
  ``scrud_django.core.workflow.workflow_check`` decides it there: the
  user's policy evaluated three-valued for ``http.PUT`` on the type
  (``RootPolicy.evaluate``), with the move as the transition
  (`scrud_django.core.authz._checking_transition`; ``__OVERRIDE__`` where
  a superuser's write overrides the policy), reading the facts of the
  hypothetical move (``stored`` the content, ``proposed`` unknown) and an
  unknown body: a condition reading what the PUT would write is
  undetermined (`scrud_django.core.authz.answering_undetermined`). Where no
  policy applies, as ``authorize_without_policy`` and the request check
  decide.

A type with hooks (``checks`` or ``object_checks``) caps every answer at
depends, a superuser's included: its ``checks`` narrow the transition by
the body (``narrow``) and check the saved resource, neither of which is
known here. Its hooks may also refuse (no).

**Flows** (#70). The user's flows in each named context of the content
(``scrud_django.core.flows.requester_flows`` for ``http.PUT``, as the write
check finds a PUT's; a superuser of the asking request has none) add their
states after the type-bound ones and their moves after the type-bound
moves, each `Move` naming its flow by URN (`Move.policy`). Every move is
answered as the write check decides the PUT making it: in each context, the
grants are evaluated with the type-bound transition there and each flow's
transition there (``scrud_django.core.authz.checking_flows``). Under a
policy (a context's type-bound one or a flow) defining its states as the
one the move is under does, the transition is known; under one defining
them otherwise the body decides it: a flow's grants are then asked first
as allowing nothing (yes only if allowed so), then with each transition the
flow allows from the content's state (depends if any is allowed). The
flows are read only where the user's merged policy may name one
(``scrud_django.core.flows.may_name_flows``). A context where no
type-bound policy applies and the user has flows answers as
``authorize_without_policy`` decides there with those flows.
"""

import copy
import enum
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from django.db.models import QuerySet
from django.http import HttpRequest
from scoped_rbac import access
from scoped_rbac.policy import Decision, Permission

from scrud_django.core.authz import (
    _checking_transition,
    _checking_write,
    answering_undetermined,
    asking_workflow,
    checking_flows,
    condition_resource,
    content_of,
    decision_in_contexts,
    is_workflow_superuser,
)
from scrud_django.core.decisions import normalized_contexts_after
from scrud_django.core.facts import asking_move
from scrud_django.core.flows import Flow, may_name_flows, requester_flows
from scrud_django.core.requirements import is_hook, requirement_leaves
from scrud_django.core.resources import stored_write_decision
from scrud_django.core.types import requirement_for
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource, ResourceType
from scrud_django.registration import latest_revision_first, type_db
from scrud_django.workflow import (
    OVERRIDE,
    SAME_STATE,
    default_workflow_policy_for,
    workflow_policies_for,
)

__all__ = [
    "Answer",
    "Examined",
    "Move",
    "Moves",
    "actionable",
    "may_act",
    "may_act_on",
]


class Answer(enum.Enum):
    """What the PUT making a move would get, without its body."""

    YES = "yes"
    NO = "no"
    DEPENDS = "depends"


@dataclass(frozen=True)
class Move:
    """A move out of the content's state: the transition `name` of the
    policy, from `from_state` to `to_state`, and its `answer`. `policy` is
    the URN of the flow the move is under (#70: a domain-form
    ``WorkflowPolicy`` a grant of the user's names), ``None`` for a move
    under the type-bound policy or the settings default: two flows may each
    offer a move of one name, to states of their own."""

    name: str
    from_state: str
    to_state: str
    answer: Answer
    policy: str | None = None


@dataclass(frozen=True)
class Moves:
    """The moves a user may make on a resource's content.

    `states` are the states the content is in, in each of its contexts in
    turn (several where states overlap), then its states under the user's
    flows there (#70), each once; `exits` the moves from them to another
    state, in each policy's order (``allowed_transitions``), each once, the
    type-bound ones first, then each flow's (`Move.policy`); `in_place` the
    answer for an edit that stays in the state, ``None`` when a policy
    refuses it for every body and the user does not override it (a
    ``restrict_update`` state without an in-place transition, content in
    several states or in none). A type with no workflow policy where the
    content is, and no flow of the user's there, has no states, no exits
    and no in-place edit."""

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


class _AskingRequest(HttpRequest):
    """A request answering the scheme it was given (``http`` by default)
    rather than reading it from ``META``, holding what its questions look
    up once (`_resource_type`, `_workflow_policies`), as a live request
    holds its workflow policies (``scrud_django.core.facts``)."""

    def __init__(self, scheme: str = "http"):
        super().__init__()
        self._asking_scheme = scheme
        self.resource_types: dict[str, ResourceType] = {}
        self.workflow_policies: dict[tuple, list] = {}

    def _get_scheme(self):
        return self._asking_scheme


def _asking_request(user, *, grants_only: bool, like) -> HttpRequest:
    """A fresh PUT request carrying `user`, with no body or session, on
    which `may_act` asks (its policy is built and cached there, never on a
    live request). Its host and scheme are those Django resolved for `like`
    (a live request, read, never written to: ``get_host()`` and ``scheme``,
    the proxy settings, ``USE_X_FORWARDED_HOST`` and
    ``SECURE_PROXY_SSL_HEADER``, applied), so a ``USER_IRI`` hook building
    URLs names the user as there.

    With `grants_only`, a superuser is asked as a copy of them with
    ``is_superuser`` false: ``access.policy_for`` then builds their policy
    from their grants and the settings and staff defaults (scoped-rbac's
    builder, without its superuser bypass), and the workflow check does not
    take them for a superuser (`is_workflow_superuser`). The copy is never
    saved, and never leaves the asking request."""
    if like is None:
        request = _AskingRequest()
    else:
        request = _AskingRequest(like.scheme)
        request.META["HTTP_HOST"] = like.get_host()
    request.method = "PUT"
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
    item `pk` when it is stored, in `contexts`, each answered as the PUT
    making it would be.

    `contexts` defaults to the content's own ``rbac_context``
    (`rbac_contexts_of`), and must name the contexts the content is stored
    in: the object check reads those from the content itself
    (`stored_write_decision`), whatever `contexts` says, so contexts that
    differ ask the two checks about different resources.

    The contexts are those the workflow check asks of an update keeping
    them (``normalized_contexts_after``: none at all is context ``None``,
    under the settings default), each with its policy as the check looks
    it up (`workflow_policies_for`). `Moves.states` are the content's states
    in each, in context order; `Moves.exits` the moves out of them, one per
    ``(from, to, name)`` in the order first seen. Each move, and the
    in-place edit, is answered with the worst of: the PUT's object check on
    the content (a refusal there is no for every move, and the workflow is
    not asked); for a type with hooks, depends; and the answer in each
    context, as the workflow check decides there:

    - with a policy defining its states as the policy the move was found
      under does (the first context's, for the in-place edit; the same
      ``initial_states`` and ``states``, `_same_states`), the body is in
      the same states there: the transition between them, by the name this
      policy gives it, evaluated by the user's policy; no where the policy
      refuses the write itself (it has no transition between them, the
      content is in several states or in none, a ``restrict_update`` state
      edited in place without an in-place transition), except for a
      superuser of the asking request, who overrides it there: the
      transition ``__OVERRIDE__`` is evaluated;
    - with a policy defining its states otherwise, which transition the
      body makes there depends on the body: no if each the policy allows
      from the content's state (its moves out of it and its in-place edit)
      is refused, else depends, never yes; a superuser's write overrides
      any refusal there, so theirs is yes when those and ``__OVERRIDE__``
      are all allowed;
    - in context ``None``, as the write decides there (``access.may_act_on``
      with no contexts, which reads ``is_superuser`` alone, not
      ``is_active``): yes for a superuser of the asking request, else no;
    - without a policy, as ``authorize_without_policy`` and the request
      check decide: yes when the policy allows with no transition; no when
      it refuses the write's other checks (``scrud_workflow`` allowing), or
      refuses with no transition and allows them; else depends.

    `Moves.in_place` is ``None`` when a context's policy refuses the edit in
    place for every body and the user does not override it. A superuser's
    moves are all yes (but where the type's hooks refuse, or cap them)
    unless `grants_only`, which asks their grants alone
    (`_asking_request`).

    The questions are asked on a request of its own (`_asking_request`),
    which the type's hooks (``checks``, ``object_checks``) and the
    ``USER_IRI`` and ``REQUEST_FIELDS`` hooks receive: its method is PUT,
    its user `user` (with `grants_only`, a superuser's copy that is no
    superuser), its host and scheme `like`'s; it carries no session,
    headers, body, auth or ``resolver_match``. A hook reading those may fail
    there: a type's hook raising anything but a refusal propagates, as on
    the route; a ``REQUEST_FIELDS`` hook that fails makes the ``when`` it
    feeds undetermined, depends (`scrud_django.core.authz._when_result`),
    never a wrong no.

    `like`, a live request, lends the asking request the host and scheme
    Django resolved for it; it is needed when the ``USER_IRI`` hook builds
    URLs from the request (``build_absolute_uri``), and is never written
    to. ``LookupError`` when a policy applies and no `ResourceType` of
    `type_iri` is stored.

    The user's flows in each context (#70) are asked as the module
    describes: their moves follow the type-bound ones, each naming its flow
    (`Move.policy`), and every answer, the in-place edit's included (where
    no type-bound policy applies, as under the first flow), reads the
    grants naming a flow with the move's transition under that flow.

    Yes means allowed for every body whose content is in exactly the target
    state and keeps its contexts (a body that moves the content into other
    contexts is checked in the new ones, which are not asked here); a body
    matching several states is refused by the policy itself (ambiguous),
    whatever the grants."""
    asking = _asking_request(user, grants_only=grants_only, like=like)
    return _may_act_with(
        asking, type_iri=type_iri, content=content, contexts=contexts, pk=pk
    )


def _may_act_with(
    asking: HttpRequest,
    *,
    type_iri: str,
    content: Mapping,
    contexts: Sequence[str] | None,
    pk,
) -> Moves:
    """`may_act` asked on `asking` (`_asking_request`), which holds the
    user's policy once built, so many resources may share it."""
    contexts = list(
        dict.fromkeys(rbac_contexts_of(content) if contexts is None else contexts)
    )
    in_contexts = normalized_contexts_after(contexts, contexts)
    policies = _workflow_policies(asking, type_iri, in_contexts)
    flowing = _flows_of(asking, type_iri, in_contexts, content)
    if all(policy is None for _, policy in policies) and not flowing:
        return Moves((), (), None)

    ruled = [
        (
            context,
            policy,
            tuple(policy.matching_states(content, policy.state_expressions)),
        )
        for context, policy in policies
        if policy is not None
    ]
    unruled = [context for context, policy in policies if policy is None]
    states = tuple(
        dict.fromkeys(
            [
                *(s for _, _, in_states in ruled for s in in_states),
                *(
                    s
                    for in_context_flows in flowing.values()
                    for _, in_states in in_context_flows
                    for s in in_states
                ),
            ]
        )
    )
    # Each move, ``(from, to, name, flow URN or None)``, with the policy it
    # was first found under: the type-bound ones, then the flows'.
    moves = {}
    for _, policy, in_states in ruled:
        for state in in_states:
            for to, name in policy.allowed_transitions.get(state, {}).items():
                if to != state:
                    moves.setdefault((state, to, name, None), policy)
    for in_context_flows in flowing.values():
        for flow, in_states in in_context_flows:
            for state in in_states:
                for to, name in flow.policy.allowed_transitions.get(state, {}).items():
                    if to != state:
                        moves.setdefault((state, to, name, flow.urn), flow.policy)

    resource_type = _resource_type(asking, type_iri)
    superuser = is_workflow_superuser(asking)
    question = _Question(asking, type_iri, content, contexts, pk)

    with _checking_write(), question.asking_the_move():
        object_check = _answer(stored_write_decision(asking, resource_type, content))
    hooked = any(
        is_hook(leaf) for leaf in requirement_leaves(requirement_for(resource_type))
    )
    cap = Answer.DEPENDS if hooked else Answer.YES

    def in_context(context, possible: _Possible, flows) -> Answer:
        """The answer in `context` (with a policy) of a PUT whose
        transition there may be any of `possible`, and under each of the
        user's flows there as `flows` (`_Question.transition`)."""
        if context is None:
            return question.without_contexts()
        transitions = possible.transitions
        if possible.known and not transitions and not superuser:
            return Answer.NO
        if superuser and (not transitions or not possible.known):
            # Where the policy refuses the write, a superuser's overrides it.
            transitions = (*transitions, OVERRIDE)
        if possible.known:
            return question.transition(context, transitions[0], flows)
        if not superuser:
            # The body tells which transition it makes, if any: no only if
            # each is refused, never yes.
            for transition in transitions:
                if question.transition(context, transition, flows) is not Answer.NO:
                    return Answer.DEPENDS
            return Answer.NO
        answers = {question.transition(context, t, flows) for t in transitions}
        return answers.pop() if len(answers) == 1 else Answer.DEPENDS

    def answer(possible_under) -> Answer | None:
        """The answer of the PUT whose transition under a policy (the
        type-bound one of a context, or a flow) whose content is in
        `in_states` is ``possible_under(policy, in_states)`` (a
        `_Possible`), or ``None`` when a type-bound policy refuses it for
        every body and the user does not override it."""
        possibilities = [
            possible_under(policy, in_states) for _, policy, in_states in ruled
        ]
        if not superuser and any(not p.transitions for p in possibilities):
            return None
        if object_check is Answer.NO:
            return Answer.NO

        def flows_in(context):
            return tuple(
                (flow.pk, possible_under(flow.policy, in_states))
                for flow, in_states in flowing.get(context, ())
            )

        answers = [object_check, cap]
        for (context, _, _), possible in zip(ruled, possibilities, strict=True):
            answers.append(in_context(context, possible, flows_in(context)))
            if answers[-1] is Answer.NO:
                return Answer.NO
        for context in unruled:
            answers.append(question.without_policy(context, flows_in(context)))
            if answers[-1] is Answer.NO:
                return Answer.NO
        return _worst(*answers)

    def exit_answer(state, to, origin) -> Answer:
        def possible_under(policy, in_states) -> _Possible:
            if _same_states(policy, origin):
                return _Possible.of(_exit_transition(policy, in_states, state, to))
            return _Possible.any_of(policy, in_states)

        found = answer(possible_under)
        return Answer.NO if found is None else found

    exits = tuple(
        Move(name, state, to, exit_answer(state, to, origin), urn)
        for (state, to, name, urn), origin in moves.items()
    )
    if ruled:
        origin = ruled[0][1]
    else:
        origin = next(iter(flowing.values()))[0][0].policy

    def in_place_under(policy, in_states) -> _Possible:
        if _same_states(policy, origin):
            return _Possible.of(_in_place_transition(policy, in_states))
        return _Possible.any_of(policy, in_states)

    return Moves(states, exits, answer(in_place_under))


def may_act_on(user, resource: Resource, *, grants_only: bool = False, like=None):
    """`may_act` for the stored `resource`: its type, its content
    (`content_of`), in its own contexts, and its pk; `grants_only` and
    `like` as there."""
    return may_act(
        user,
        type_iri=resource.resource_type.type_uri,
        content=content_of(resource),
        pk=resource.pk,
        grants_only=grants_only,
        like=like,
    )


@dataclass
class Examined:
    """What `actionable` looked at, filled in as it is iterated: the rows
    `count` examined, and whether it stopped at its `limit` with a row left
    (`capped`)."""

    count: int = 0
    capped: bool = False


def _can_move(moves: Moves) -> bool:
    """Whether any exit is answered yes or depends."""
    return any(move.answer is not Answer.NO for move in moves.exits)


def actionable(
    user,
    resources: Iterable[Resource],
    *,
    grants_only: bool = False,
    limit: int | None = None,
    examined: Examined | None = None,
    like=None,
) -> Iterator[tuple[Resource, Moves]]:
    """The `resources` (a ``QuerySet`` is walked in its own order, in chunks
    of 500, with its types selected; any other iterable as given) with at
    least one exit answered yes or depends for `user`, each with its moves
    (`may_act_on`), on one asking request, so the policy is built once.

    `limit` caps the rows examined; `examined`, if given, is filled in as
    the rows are walked: its `count` the rows examined, its `capped` true
    only when a row beyond `limit` exists (it is looked for, not
    examined)."""
    if isinstance(resources, QuerySet):
        resources = resources.select_related("resource_type").iterator(
            chunk_size=_CHUNK
        )
    asking = _asking_request(user, grants_only=grants_only, like=like)
    if examined is None:
        examined = Examined()
    for resource in resources:
        if limit is not None and examined.count >= limit:
            examined.capped = True
            return
        examined.count += 1
        moves = _may_act_with(
            asking,
            type_iri=resource.resource_type.type_uri,
            content=content_of(resource),
            contexts=None,
            pk=resource.pk,
        )
        if _can_move(moves):
            yield resource, moves


_CHUNK = 500


@dataclass(frozen=True)
class _Possible:
    """The transitions a PUT may make in a context: `known` when it is the
    one of `transitions` (none: the policy refuses the write there), else
    any of them, as the body decides (none: the policy refuses every
    body)."""

    transitions: tuple[str, ...]
    known: bool

    @classmethod
    def of(cls, transition: str | None) -> "_Possible":
        return cls(() if transition is None else (transition,), True)

    @classmethod
    def any_of(cls, policy, states) -> "_Possible":
        """Any transition `policy` allows from content in `states`: its
        moves out of the state, and its in-place edit."""
        if len(states) != 1:
            return cls((), False)
        (state,) = states
        transitions = [
            name
            for to, name in policy.allowed_transitions.get(state, {}).items()
            if to != state
        ]
        in_place = _in_place_transition(policy, states)
        if in_place is not None:
            transitions.append(in_place)
        return cls(tuple(dict.fromkeys(transitions)), False)


def _same_states(policy, other) -> bool:
    """Whether `policy` defines its states as `other` does: the same
    ``initial_states`` and ``states``, each name with the same condition
    text, so that content, and any body, is in the same states under
    both."""
    return policy is other or all(
        _definitions(policy, key) == _definitions(other, key)
        for key in ("initial_states", "states")
    )


def _definitions(policy, key) -> dict:
    """The raw state definitions `key` of `policy`: names to condition
    text."""
    value = policy.policy.get(key)
    return dict(value) if isinstance(value, Mapping) else {}


def _exit_transition(policy, states, from_state, to_state) -> str | None:
    """The transition from `from_state` to `to_state` under `policy`, for
    content in `states`, by the name `policy` gives it: ``None`` when the
    content is not in `from_state` alone or the policy has no such
    transition (the policy refuses the write)."""
    if states != (from_state,):
        return None
    return policy.allowed_transitions.get(from_state, {}).get(to_state)


def _in_place_transition(policy, states) -> str | None:
    """The transition of an edit of content in `states` that stays in its
    state under `policy`, named as ``determine_transition`` names it, or
    ``None`` when the policy refuses it for every body (content in several
    states or none, a ``restrict_update`` state without an in-place
    transition)."""
    if len(states) != 1:
        return None
    (state,) = states
    if state in policy.restrict_update:
        return policy.in_place_transitions.get(state)
    return policy.allowed_transitions.get(state, {}).get(state, SAME_STATE)


class _Question:
    """The user's policy asked, on the asking request, about the PUT of
    `content` in each context, each answer evaluated once."""

    def __init__(self, asking, type_iri, content, contexts, pk):
        self.asking = asking
        self.type_iri = type_iri
        self.content = content
        self.contexts = contexts
        self.pk = pk
        self.permission = Permission("http.PUT", type_iri)
        self._answers = {}

    def asking_the_move(self):
        """The facts of the hypothetical move (`facts.asking_move`)."""
        return asking_move(
            self.asking,
            stored=self.content,
            type_iri=self.type_iri,
            pk=self.pk,
            stored_contexts=self.contexts,
        )

    def transition(self, context, name, flows=()) -> Answer:
        """The policy's answer in `context` for the transition `name`, with
        the user's flows there (#70) as `flows`: ``(policy pk,
        _Possible)`` each, the write's transition under that flow, as the
        write check sets them (``authz.checking_flows``). A flow whose
        transition is known is asked with it (``None``: none is valid under
        it, so its grants allow nothing). One whose transition the body
        decides is asked first as allowing nothing, which is yes only if
        every body is allowed whatever it makes there; then with each of
        its transitions in turn: depends if any is not refused."""
        known = {
            pk: possible.transitions[0]
            if possible.known and possible.transitions
            else None
            for pk, possible in flows
        }

        def checking():
            return _checking_transition(name)

        found = self._evaluated(context, name, checking, known)
        if found is Answer.YES:
            return found
        for pk, possible in flows:
            if possible.known:
                continue
            for transition in possible.transitions:
                alternative = self._evaluated(
                    context, name, checking, {**known, pk: transition}
                )
                if alternative is not Answer.NO:
                    return Answer.DEPENDS
        return found

    def without_policy(self, context, flows=()) -> Answer:
        """The answer in `context`, where no policy applies, as
        ``authorize_without_policy`` and the request check decide: `asked`
        with no transition (``None``; the user's flows there as `flows`,
        `transition`) and as the write's other checks ask
        (``scrud_workflow`` allowing)."""
        with_none = self.transition(context, None, flows)
        if with_none is Answer.YES:
            return Answer.YES
        others = self._evaluated(context, _WRITE_CHECKS, _checking_write)
        if others is Answer.NO:
            return Answer.NO
        if with_none is Answer.NO and others is Answer.YES:
            return Answer.NO
        return Answer.DEPENDS

    def without_contexts(self) -> Answer:
        """The answer in context ``None`` (content in no context), as the
        write decides it there (``workflow.allowed_on``: ``access.may_act_on``
        with no contexts, which reads ``is_superuser`` alone): yes for a
        superuser of the asking request, else no."""
        return _answer(decision_in_contexts(self.asking, self.permission, {}, []))

    def _evaluated(self, context, key, checking, flows=None) -> Answer:
        """The policy's answer in `context` under the mark `checking()`
        gives (the transition asked), with the flows' transitions `flows`
        (policy pk -> transition name or ``None``, ``authz.checking_flows``;
        none by default), evaluated once for each `key` and `flows`."""
        flows = {} if flows is None else flows
        cache_key = (context, key, tuple(sorted(flows.items())))
        found = self._answers.get(cache_key)
        if found is not None:
            return found
        with (
            checking(),
            checking_flows(flows),
            self.asking_the_move(),
            asking_workflow(self.asking, self.permission, context),
            answering_undetermined(),
        ):
            found = _answer(
                access.policy_for(self.asking).evaluate(
                    self.permission,
                    context,
                    condition_resource({}, context, every=True),
                )
            )
        self._answers[cache_key] = found
        return found


# The key of `_Question`'s answer as the write's other checks ask it.
_WRITE_CHECKS = object()


def _resource_type(asking: _AskingRequest, type_iri: str) -> ResourceType:
    """The latest revision of the stored type `type_iri`, read where types
    are written (`registration.type_db`), with no registration retried:
    asking writes nothing. Read once per asking request: as it first found
    it, however many resources it asks about. ``LookupError`` when none is
    stored."""
    row = asking.resource_types.get(type_iri)
    if row is None:
        row = latest_revision_first(
            ResourceType.objects.using(type_db()).filter(type_uri=type_iri)
        ).first()
        if row is None:
            raise LookupError(f"No resource type {type_iri!r} is stored.")
        asking.resource_types[type_iri] = row
    return row


def _flows_of(
    asking: HttpRequest, type_iri: str, contexts: tuple, content: Mapping
) -> dict[str, tuple[tuple[Flow, tuple[str, ...]], ...]]:
    """The user's flows (#70, `requester_flows` for ``http.PUT``, as the
    write check finds a PUT's) in each named one of `contexts` that has
    any, in context order, each with the states `content` is in under it:
    ``{context: ((Flow, states), ...)}``. None for a superuser of the
    asking request, whom every flow leaves out; where the user's policy
    names no flow on the type there (`may_name_flows`), none, without
    reading their grants again."""
    named = [c for c in contexts if isinstance(c, str)]
    action = access.action_iri_for(asking.method)
    if not named or not may_name_flows(asking, type_iri, named, action=action):
        return {}
    found = requester_flows(asking, type_iri, named, action=action)
    states = {}
    flowing = {}
    for context in named:
        in_context_flows = []
        for grant_set in found.get(context, ()):
            flow = grant_set.flow
            if flow.pk not in states:
                policy = flow.policy
                states[flow.pk] = tuple(
                    policy.matching_states(content, policy.state_expressions)
                )
            in_context_flows.append((flow, states[flow.pk]))
        if in_context_flows:
            flowing[context] = tuple(in_context_flows)
    return flowing


def _workflow_policies(asking: _AskingRequest, type_iri: str, contexts: tuple) -> list:
    """``(context, policy)`` for each of `contexts` (as the workflow check
    looks them up: the settings default alone for context ``None``, else
    `workflow_policies_for`), looked up once per asking request for each
    ``(type_iri, contexts)``: as it first found them, however many
    resources it asks about."""
    key = (type_iri, contexts)
    policies = asking.workflow_policies.get(key)
    if policies is None:
        if contexts == (None,):
            policies = [(None, default_workflow_policy_for(type_iri))]
        else:
            policies = list(workflow_policies_for(type_iri, contexts))
        asking.workflow_policies[key] = policies
    return policies
