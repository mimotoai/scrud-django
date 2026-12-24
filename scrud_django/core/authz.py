"""The authorization helpers every scrud front end shares: the workflow
transition being authorized, the content and contexts a check reads, and the
``scrud_workflow`` operator. Nothing here imports DRF.

Every check reads plain data, as scoped-rbac's own checks do: a request
check the parsed body itself, an object check of a resource its content
(`content_of`, the stored ``dict`` itself), and the workflow check the body
as sent. A check (a permission class, an operator, a ``contexts_from``) must
only read what it is given: changing it changes what is stored, and is a bug
in that check, not something scrud-django guards.

A grant's CEL condition evaluated in one context reads the object as it is
in that context (`condition_resource`).
"""

import logging
import threading
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from scoped_rbac import access, policy
from scoped_rbac.policy import Permission

from scrud_django.core.decisions import WorkflowDecision
from scrud_django.exceptions import WorkflowAmbiguousStateError
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.workflow import INITIALIZE
from scrud_django.workflow import logger as workflow_logger

if TYPE_CHECKING:
    from scrud_django.core.flows import Flow
    from scrud_django.workflow import TransitionRequirement

# The logger keeps its historical name: operators' log filters match it.
logger = logging.getLogger("scrud_django.permissions")

# What `_transition` holds outside the workflow check and the checks of a
# write it covers: ``scrud_workflow`` refuses there (fail closed).
_OUTSIDE = object()

# What it holds during the other checks of a POST or PUT that the workflow
# check covers (`_checking_write`): its request check, a PUT's object check,
# and its post-save check once the workflow check has authorized it.
_WRITE = object()

# The transition the workflow check is authorizing, while it asks the policy
# and the view's permission classes about it (`_checking_transition`); else
# `_OUTSIDE` or `_WRITE`.
_transition = ContextVar("scrud_django_transition", default=_OUTSIDE)


# The transition of the write under each of the writer's flows (#70) in the
# context the workflow check is asking about: policy pk -> transition name,
# ``None`` where the write is no valid transition under it
# (`checking_flows`). ``None`` anywhere else: a ``scrud_workflow`` grant
# naming a ``policy`` allows nothing there.
_flow_transitions = ContextVar("scrud_django_flow_transitions", default=None)

# What the write check finds of the writer's flows in the context it asks
# about (`FlowFindings`), while it asks (`finding_flows`): a
# ``scrud_workflow`` grant naming a ``policy`` evaluates its flow's
# transition requirements over its content and records what refused it,
# and records the flows under which the write is no valid transition
# though the grant lets the writer act from the prior state
# (`_find_invalid`), the prior's state under each flow cached there.
# ``None`` anywhere else, and inside any `checking_flows` block that sets no
# findings of its own (may-act's): no requirement is evaluated there.
_flow_findings = ContextVar("scrud_django_flow_findings", default=None)

# The flow a ``scrud_workflow`` grant naming a ``policy`` is asking its
# ``when`` under, ``(Flow, transition name)``, while the operator evaluates
# that ``when`` (`asked_flow`): the facts ``prior_states`` and
# ``transition`` read it first. ``None`` anywhere else.
_asked_flow = ContextVar("scrud_django_asked_flow", default=None)

# The question the workflow check is asking, ``(request, permission,
# context)``, while it asks the policy, and the view's permissions, whether a
# transition is allowed in a context (`asking_workflow`): what a
# ``scrud_workflow`` condition's ``when`` reads the operation's facts for.
# ``None`` anywhere else.
_workflow_question = ContextVar("scrud_django_workflow_question", default=None)


# True while scrud asks whether a move would be allowed rather than
# authorizing a write (`answering_undetermined`): a ``scrud_workflow``
# condition's ``when`` that cannot be evaluated is undetermined there, not a
# refusal.
_answering_undetermined = ContextVar(
    "scrud_django_answering_undetermined", default=False
)


# True while the workflow check asks the view's permissions about a context:
# a condition there reads the body with that context as its rbac_context
# whatever contexts the body names (`with_context`), the contexts an update
# moves the resource out of included (`condition_resource`).
_every_context = ContextVar("scrud_django_every_context", default=False)


def request_actor(request):
    """The user a write is made for: the request's (``access.request_user``)
    when it is authenticated, else ``None``."""
    user = access.request_user(request)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user


@contextmanager
def _reading_every_context():
    token = _every_context.set(True)
    try:
        yield
    finally:
        _every_context.reset(token)


# The malformed ``authorized_transitions`` and ``when`` values already logged
# (their ``repr``, a ``when``'s prefixed ``when=``), most recent last, at most
# `_MALFORMED_REPORTED_MAX` of them: each is logged once per process, not on
# every evaluation (a list evaluates a condition once per row).
_MALFORMED_REPORTED: OrderedDict[str, None] = OrderedDict()
_MALFORMED_REPORTED_MAX = 256
_MALFORMED_REPORTED_LOCK = threading.Lock()

# The attribute of a request that records which write the workflow check
# authorized: ``(type IRI, stored pk)`` (`_mark_workflow_authorized`).
_WORKFLOW_AUTHORIZED = "_scrud_workflow_authorized"
# The attribute of a request that holds the `WorkflowDecision` of the write
# its mark authorized (`_mark_workflow_authorized`, `_workflow_decision`).
_WORKFLOW_DECISION = "_scrud_workflow_decision"


@contextmanager
def asking_workflow(request, permission, context):
    """While the block runs, the workflow check asks whether `request` may
    make the transition it authorizes (`current_transition`), with
    `permission`, in `context` (``None``: the resource is in no context):
    the question a ``scrud_workflow`` condition's ``when`` reads the
    ``REQUEST_FIELDS`` hook's fields for (`_when_allows`). Reset
    when the block ends, however it ends; a block inside another asks its
    own question, and the outer one is in force again once it ends."""
    token = _workflow_question.set((request, permission, context))
    try:
        yield
    finally:
        _workflow_question.reset(token)


@contextmanager
def answering_undetermined():
    """While the block runs, the ``scrud_workflow`` operator
    (`authorized_transitions`) answers ``None``, which scoped-rbac reads as
    undetermined, where its ``when``'s evaluation errors (it reads a fact
    not known, such as ``proposed`` while asking a move,
    ``core.facts.asking_move``, or a field missing) or the
    ``REQUEST_FIELDS`` hook fails (`_when_result`), instead of ``False``.
    Its other answers are unchanged. For asking what a user may do, never
    for authorizing a write. Reset when the block ends, however it ends."""
    token = _answering_undetermined.set(True)
    try:
        yield
    finally:
        _answering_undetermined.reset(token)


def current_transition():
    """The name of the workflow transition the workflow check
    (`scrud_django.core.workflow.workflow_check`) is authorizing
    (``"__INITIALIZE__"`` for a creation, ``"__SAME_STATE__"`` for an update
    that stays in its state, ``"__OVERRIDE__"`` for a superuser's write the
    policy would refuse, else the policy's name for it), while
    it asks the request's policy and the view's ``IsAuthorized`` permissions
    (``has_context_permission``) about it; ``None`` anywhere else: outside
    the workflow check (the request, object and post-save checks), and in its
    check of a context where no workflow policy applies, where there is no
    transition.

    A permission class that refuses a transition reads it here, e.g.
    ``if current_transition() == "cancel": return False``. In the workflow
    check its ``obj`` is the request body as sent (a ``dict``)."""
    transition = _transition.get()
    return None if transition is _OUTSIDE or transition is _WRITE else transition


def is_workflow_superuser(request) -> bool:
    """Whether `request`'s user (``access.request_user``) is a superuser to
    the workflow check: active and ``is_superuser``. Such a user's write
    overrides the policy of a context that would refuse it
    (``__OVERRIDE__``). scoped-rbac decides superusers without
    ``is_active``."""
    user = access.request_user(request)
    return bool(
        user is not None
        and getattr(user, "is_active", False)
        and getattr(user, "is_superuser", False)
    )


@contextmanager
def _transition_state(state):
    """`_transition` is `state` while the block runs, and is reset when the
    block ends, however it ends."""
    token = _transition.set(state)
    try:
        yield
    finally:
        _transition.reset(token)


def _checking_transition(transition):
    """While the block runs, the workflow check is authorizing `transition`
    (``None``: a context where no workflow policy applies): what
    `current_transition` and the ``scrud_workflow`` operator read. Reset
    when the block ends, however it ends."""
    return _transition_state(transition)


@contextmanager
def checking_flows(transitions: Mapping[int, str | None]):
    """While the block runs, the workflow check asks about a context where
    the writer's flows (#70, ``core.flows.requester_flows``) are
    `transitions`: each flow's policy pk -> the write's transition under its
    adopted revision (``None``: no valid transition there). A
    ``scrud_workflow`` grant naming a ``policy`` reads its flow's
    transition here (`authorized_transitions`); a flow missing from it
    allows nothing. No findings are in force in the block (`finding_flows`
    sets them inside it): asking what a user may do (``core.moves``), even
    from within a write's check, evaluates no transition requirement. Reset
    when the block ends, however it ends."""
    token = _flow_transitions.set(transitions)
    findings_token = _flow_findings.set(None)
    try:
        yield
    finally:
        _flow_findings.reset(findings_token)
        _flow_transitions.reset(token)


@dataclass
class FlowFindings:
    """What the write check finds of the writer's flows in one context
    (#73), while it asks the grants there (`finding_flows`):

    - `permission` and `context`: the write's question (`allowed`'s
      ``Permission``, its action and type IRI, and the context asked), the
      one question whose grants record findings: one asked inside it (a
      narrow check or a hook asking ``allowed`` of another type, or of
      another context) records nothing;
    - `content`: the content to be stored, which a flow's transition
      requirements read;
    - `entering`: whether the write enters the context (it has no prior
      state there);
    - `prior`: the stored content (``None``: a create), classified under a
      flow lazily (`prior_state`), only when a grant naming a flow under
      which the write is no valid transition is asked (`_find_invalid`): a
      write valid under every flow asked pays nothing for it;
    - `stored_pk`: the stored resource's pk (``None``: a create, or an
      update that does not say), which a log of its content names;
    - `priors`: flow pk -> the stored content's state under the flow, as
      `prior_state` classified it, each flow once (``None``: entering, or
      the content is in no state or several);
    - `errors`: flow pk -> the workflow error that made the write no valid
      transition under the flow (``core.workflow._FlowsIn.errors``), which
      the refusal may name;
    - `unmet`: flow pk -> ``(Flow, transition name, unmet requirements)``
      for each flow whose grant authorized the write's transition but whose
      requirements `content` does not meet, one entry per flow however
      many grants name it or evaluations ask it;
    - `invalid`: flow pk -> ``Flow`` for each flow under which the write is
      no valid transition though a grant lets the writer act from the prior
      state (`_flow_allows`), one entry per flow likewise."""

    permission: Permission
    context: str | None
    content: Mapping
    entering: bool = False
    prior: Mapping | None = None
    stored_pk: int | None = None
    priors: dict[int, str | None] = field(default_factory=dict)
    errors: Mapping[int, Exception] = field(default_factory=dict)
    unmet: dict[int, tuple["Flow", str, tuple["TransitionRequirement", ...]]] = field(
        default_factory=dict
    )
    invalid: dict[int, "Flow"] = field(default_factory=dict)

    def prior_state(self, flow: "Flow") -> str | None:
        """The state `prior` is in under `flow` (``WorkflowPolicy.state``),
        classified the first time it is asked and kept in `priors`:
        ``None`` when the write is `entering`, there is no `prior`, or it is
        in no state of the flow or in several. Content in several
        (``WorkflowAmbiguousStateError``) has no state to act from, so no
        grant lets the writer act there (fail closed); that is logged at
        WARNING on the ``scrud_django.workflow`` logger, naming the flow,
        its revision, the stored resource (`stored_pk`) and the states."""
        if flow.pk not in self.priors:
            state = None
            if not self.entering and self.prior is not None:
                try:
                    state = flow.policy.state(self.prior)
                except WorkflowAmbiguousStateError as error:
                    workflow_logger.warning(
                        "The stored resource %s is in several states of the "
                        "workflow %s (revision %s): %s; no transition leads "
                        "from it, and a write under the flow is refused.",
                        self.stored_pk,
                        flow.urn,
                        flow.revision,
                        ", ".join(repr(name) for name in error.matching_states),
                    )
                    state = None
            self.priors[flow.pk] = state
        return self.priors[flow.pk]


@contextmanager
def finding_flows(findings: FlowFindings):
    """While the block runs, a ``scrud_workflow`` grant naming a ``policy``
    whose flow authorizes the write's transition also asks that
    transition's requirements of ``findings.content``, and records in
    `findings` the flows whose requirements refused it (`_flow_allows`);
    one naming a flow under which the write is no valid transition records
    the flow when it lets the writer act from the prior state
    (`_find_invalid`), the prior's state under the flow cached in
    ``findings.priors``. Only the write check sets it, inside its
    `checking_flows` block (which clears it): asking what a user may do
    never evaluates requirements. Reset when the block ends, however it
    ends."""
    token = _flow_findings.set(findings)
    try:
        yield
    finally:
        _flow_findings.reset(token)


@contextmanager
def _not_finding_flows():
    """While the block runs, no findings are in force (`finding_flows`):
    a ``scrud_workflow`` grant naming a ``policy`` asks no transition
    requirement and records nothing, the writer's flows (`checking_flows`)
    unchanged. The write check asks its narrow checks alone so
    (``core.workflow._narrow_allows``): the grants one asks again are not
    refused by the very findings whose report it decides. Reset when the
    block ends, however it ends."""
    token = _flow_findings.set(None)
    try:
        yield
    finally:
        _flow_findings.reset(token)


@contextmanager
def _asking_flow(flow, transition: str):
    token = _asked_flow.set((flow, transition))
    try:
        yield
    finally:
        _asked_flow.reset(token)


def asked_flow():
    """``(Flow, transition name)`` while a ``scrud_workflow`` grant naming a
    ``policy`` evaluates its ``when`` under that flow, else ``None``: the
    facts ``prior_states`` and ``transition`` there are that flow's
    (`scrud_django.core.facts.request_fields`), not the type-bound
    policy's."""
    return _asked_flow.get()


def _checking_write():
    """While the block runs, the checks of a POST or PUT that the workflow
    check covers are asked (its request check, a PUT's object check, its
    post-save check): ``scrud_workflow`` allows there, as the workflow check
    authorizes the transition itself. Reset when the block ends."""
    return _transition_state(_WRITE)


def _not_checking_write():
    """While the block runs, no write's check is asked (e.g. whether a
    refused resource is readable): ``scrud_workflow`` refuses. Reset when the
    block ends."""
    return _transition_state(_OUTSIDE)


def _mark_workflow_authorized(
    request,
    *,
    type_iri: str,
    stored_pk: int | None,
    decision: WorkflowDecision | None = None,
):
    """Record that the workflow check authorized `request`'s write, in every
    context concerned, of the resource `stored_pk` (``None`` for a create)
    named by the type `type_iri` (the type its post-save check names):
    ``(type_iri, stored_pk)``, replacing any earlier mark
    (`_workflow_authorized`), with the check's `decision`, which rides with
    it (`_workflow_decision`; its ``type_iri`` is the checked type, which
    may differ from `type_iri`). A save consumes both
    (`_consume_workflow_mark`)."""
    setattr(request, _WORKFLOW_AUTHORIZED, (type_iri, stored_pk))
    setattr(request, _WORKFLOW_DECISION, decision)


def _workflow_decision(request) -> WorkflowDecision | None:
    """The `WorkflowDecision` the mark on `request` carries
    (`_mark_workflow_authorized`), only while the mark is set: ``None``
    without a mark, or once a save consumed it."""
    if type(getattr(request, _WORKFLOW_AUTHORIZED, None)) is not tuple:
        return None
    decision = getattr(request, _WORKFLOW_DECISION, None)
    return decision if isinstance(decision, WorkflowDecision) else None


def _workflow_authorized(
    request, *, type_iri: str | None, stored_pk: int | None
) -> bool:
    """Whether the workflow check authorized `request`'s write of the
    resource `stored_pk` (``None`` for a create) of the type `type_iri`:
    the mark `_mark_workflow_authorized` left is that exact tuple. A
    `type_iri` that is not a ``str`` is never authorized."""
    if type(type_iri) is not str:
        return False
    mark = getattr(request, _WORKFLOW_AUTHORIZED, None)
    return type(mark) is tuple and mark == (type_iri, stored_pk)


def _consume_workflow_mark(request) -> None:
    """Remove `request`'s workflow mark (`_mark_workflow_authorized`) and
    the decision it carries, so that one validation authorizes at most one
    save. They are removed from the request a front end wraps too (DRF's
    ``Request`` reads an attribute it lacks from it), so that no mark is
    left to read through the wrapper."""
    for holder in (request, getattr(request, "_request", None)):
        if holder is None:
            continue
        attributes = getattr(holder, "__dict__", {})
        for name in (_WORKFLOW_AUTHORIZED, _WORKFLOW_DECISION):
            if name in attributes:
                delattr(holder, name)


def content_of(resource):
    """What an object check of `resource` (a ``Resource``) is given: its
    content, the stored ``dict`` itself (not a copy: a check must only read
    it), a ``dict`` copy of a mapping of another type, and ``{}`` for content
    that is not a JSON object (it has no fields)."""
    content = getattr(resource, "content", None)
    if type(content) is dict:
        return content
    if isinstance(content, Mapping):
        return dict(content)
    return {}


def resource_contexts(obj):
    """The contexts of `obj` as the scrud views' object checks read them: for
    a resource's content (a mapping, what those checks give) the resource's
    own contexts (`rbac_contexts_of`, as ``Resource.rbac_contexts``), for
    anything else scoped-rbac's ``access.object_contexts``. A
    ``contexts_for`` of your own on a scrud view calls it where it would call
    ``super().contexts_for(obj)``, which reads attributes a ``dict`` does not
    have: ``return resource_contexts(obj) + ["extra"]``."""
    if isinstance(obj, Mapping):
        return rbac_contexts_of(obj)
    return access.object_contexts(obj)


def with_context(obj, context):
    """`obj` (a resource's content, or a body: a mapping) as it is in
    `context`, whatever contexts it names: a ``dict`` copy with `context` as
    its ``rbac_context``, read as scoped-rbac names a context
    (``access.context_name``: a ``str`` subclass as its characters). `obj`
    itself when its ``rbac_context`` already is that ``str``, when `context`
    names no context (it is not a ``str``), and for any other object."""
    if not isinstance(obj, Mapping):
        return obj
    name = access.context_name(context)
    if type(name) is not str:
        return obj
    stored = obj.get("rbac_context")
    if type(stored) is str and stored == name:
        return obj
    return {**obj, "rbac_context": name}


def in_context(obj, context):
    """The fields a CEL condition evaluated in `context` reads for `obj`: for
    a resource's content (a mapping) stored in `context` (one of its
    `rbac_contexts_of`), `with_context`, so that a condition on
    ``rbac_context`` (``rbac_context != "x"``) reads the context it is
    evaluated in, not a list of contexts, nor a value that is not a string
    and stores the resource in the default context ``""``. `obj` itself for
    any other object or context (one a ``contexts_for`` of your own names
    that is not one of the resource's)."""
    if not isinstance(obj, Mapping):
        return obj
    name = access.context_name(context)
    if type(name) is not str or name not in rbac_contexts_of(obj):
        return obj
    return with_context(obj, name)


def condition_resource(obj, context, *, every=False):
    """What a grant's condition evaluated in `context` gets for `obj`: a
    ``scoped_rbac.policy.RequestResource`` whose fields, what a CEL
    condition reads, are `obj` as it is in `context` (`in_context`, or
    `with_context` with `every`), and whose instance, what an operator
    function gets, is `obj` itself, as stored or sent. `obj` itself where
    the two are the same. A ``has_context_permission`` of your own that
    asks ``super()`` can give it this to read each context so:
    ``super().has_context_permission(request, view,
    condition_resource(obj, context), context)``."""
    fields = with_context(obj, context) if every else in_context(obj, context)
    return obj if fields is obj else policy.RequestResource(obj, fields)


def decision_in_context(
    request, permission, obj, context, *, every=False
) -> policy.Decision:
    """The decision of ``access.may_act_in`` (`permission` in `context`,
    read as ``access.context_name`` reads it) with its conditions reading
    `obj` as it is there (`condition_resource`, with `every`): what one
    context of `decision_in_contexts` decides, and what a grants leaf's
    object check asks of each context
    (``core.requirements.GrantsLeaf.has_context_permission``), so that the
    route and the asking path share it."""
    return access.policy_for(request).evaluate(
        permission,
        access.context_name(context),
        access.cel_resource(request, condition_resource(obj, context, every=every)),
    )


def decision_in_contexts(request, permission, obj, contexts) -> policy.Decision:
    """The decision of ``access.may_act_on`` (`permission` in any of
    `contexts`, the reserved ones left out: ``access.usable_contexts``),
    with each context's conditions reading `obj` as it is there
    (`decision_in_context`): ``ALLOWED`` if some context allows, else
    ``UNDETERMINED`` if some context is undetermined (a condition that could
    not be decided), else ``DENIED``. The contexts are asked in order until
    one allows, as ``may_act_on`` asks them. An object with no usable
    context is a superuser's only (``ALLOWED`` for one, else ``DENIED``),
    as there."""
    usable = access.usable_contexts(contexts)
    if not usable:
        user = access.request_user(request)
        if user is not None and user.is_superuser:
            return policy.Decision.ALLOWED
        return policy.Decision.DENIED
    undetermined = False
    for context in usable:
        decision = decision_in_context(request, permission, obj, context)
        if decision is policy.Decision.ALLOWED:
            return decision
        undetermined = undetermined or decision is policy.Decision.UNDETERMINED
    return policy.Decision.UNDETERMINED if undetermined else policy.Decision.DENIED


def may_act_in_context(request, permission, obj, contexts):
    """``access.may_act_on`` (`permission` allowed in any of `contexts`),
    with each context's conditions reading `obj` as it is there
    (`condition_resource`): whether `decision_in_contexts` allows. An
    object with no usable context is a superuser's only, as there."""
    return (
        decision_in_contexts(request, permission, obj, contexts)
        is policy.Decision.ALLOWED
    )


def refusal_reasons_in_context(request, permission, obj, contexts, *, every=False):
    """The reasons of `permission` refused on `obj` in `contexts`
    (``access.refusal_reasons``), each context's conditions reading `obj`
    as it is there (`condition_resource`, with `every`), as
    `may_act_in_context` read them: in order, each message once."""
    reasons = {}  # Insertion-ordered: each message once, where first seen.
    for context in access.usable_contexts(contexts):
        resource = condition_resource(obj, context, every=every)
        found = access.refusal_reasons(request, permission, [context], resource)
        reasons.update(dict.fromkeys(found))
    return tuple(reasons)


def may_read_in_context(request, resource_type, obj, contexts):
    """`may_act_in_context` for ``http.GET`` on `resource_type`
    (``access.may_read``). A condition reads `obj` as stored, as every GET
    check does (`scrud_django.core.facts`)."""
    return may_act_in_context(
        request, Permission("http.GET", resource_type), obj, contexts
    )


def authorized_transitions(resource, configuration):
    """The ``scrud_workflow`` operator: a grant conditioned on it grants
    workflow transitions, and nothing else (it fails closed).

    - In the workflow check it allows the transition it authorizes
      (`current_transition`) when that is in the configuration's
      ``authorized_transitions``, and denies every other one, including where
      no workflow policy applies (there is no transition), so a grant
      conditioned on it allows no write there.
    - It allows in the other checks of a write the workflow check covers
      (``authorizing_write``'s ``covered``; on DRF,
      ``ResourceViewMixin.checks_workflow``: a scrud resource viewset's
      ``create`` or ``update`` action): its request check, a PUT's object
      check, and the post-save check of a write the workflow check
      authorized. The transition is only known to the workflow check
      (`scrud_django.core.workflow.workflow_check`), which authorizes it in
      every context of the write; otherwise the workflow validation would
      run twice.
    - Anywhere else it denies: a GET or HEAD (detail or list), a DELETE, a
      write the workflow check does not cover (e.g. a POST ``@action`` of a
      scrud viewset, or a view of your own), and whether a refused resource
      is readable (403 or 404). A role that
      should read needs its own ``http.GET`` grant.

    With ``when``, a CEL expression, a listed transition is allowed only
    when ``when`` is ``true`` (`_when_allows`). It reads the body's
    top-level fields, as they are in the context checked, and the
    configured ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook's fields over them,
    as a CEL condition does (an application's hook extending scrud's, its
    own fields too), and the operation's facts over those, always scrud's
    (`scrud_django.core.facts.request_fields`: ``requester``, ``action``,
    ``stored``, ``proposed``, ``prior_states``, ``transition``), and is
    compiled in scoped-rbac's configured
    environment, so it calls the CEL functions registered there
    (`scrud_django.core.cel_functions`). It is evaluated only in the
    workflow check, where every fact is known (`asking_workflow`; without
    that question in force it does not allow); in the other checks of a
    write the workflow check covers the operator allows as it does without
    one, as the workflow check follows and decides. An evaluation error, or
    a result that is not a ``bool``, does not allow. A superuser's write is
    not asked (scoped-rbac allows it outright). While asking what a user
    may do (`answering_undetermined`), an evaluation error of ``when`` (it
    reads a fact not known), or a ``REQUEST_FIELDS`` hook that fails
    (`_when_result`), answers ``None``, undetermined, instead; every other
    answer is as without it.

    With ``policy`` (#70), a workflow URN or a relative URI of a
    ``WorkflowPolicy`` (a flow: a domain-form policy with an adopted
    revision, ``core.flows``), the grant draws its transitions from that
    flow instead of the context's type-bound policy: in the workflow check
    it allows when the write's transition under the flow
    (`checking_flows`, which the check sets per context from the writer's
    flows there) is listed, ``"*"`` listing every one, and its ``when``
    holds with ``prior_states`` and ``transition`` read under that flow
    (`asked_flow`). A reference naming no flow, a flow that is not one of
    the writer's in that context (not adopted, its domain not covering the
    type), and a write that is no valid transition under it allow nothing.
    In the write check a transition it authorizes must also meet the flow's
    requirements for it (#73) over the content to be stored, or it allows
    nothing (`_flow_allows`); asking what a user may do evaluates none.
    Without ``policy``, ``"*"`` is a transition's name, as before. In the
    other checks of a covered write it allows as without ``policy``.

    ``authorized_transitions`` must be a list of strings, and ``when``, when
    present, a string that compiles; anything else (a string or a mapping
    for the transitions, a list with a non-string in it, a ``when`` of
    another type or with a syntax error) is an invalid condition, which
    denies everywhere, the covered checks included, and is logged (at
    ERROR, once per value per process: `_report_malformed`). `resource`
    (the body, or the stored content) is read only by ``when``.

    To use this `scoped_rbac.policy.Operator`, define an operator condition that
    specifies the `authorized_transitions` property. Here's an example: ```json {
    "condition": {"operator": "scrud_workflow", "authorized_transitions": ["start"]} }
    ```

    The name for the initial transition is `__INITIALIZE__`, and for an update
    that stays in the same state `__SAME_STATE__`. `__OVERRIDE__` reaches
    only superusers (`is_workflow_superuser`), whose write the policy would
    refuse: naming it in a grant gives anyone else nothing.
    """
    transitions = configuration.get("authorized_transitions")
    if not (
        isinstance(transitions, list) and all(isinstance(t, str) for t in transitions)
    ):
        _report_malformed(transitions)
        return False
    when = None
    if "when" in configuration:
        when = _compiled_when(configuration["when"])
        if when is None:
            return False
    transition = _transition.get()
    if transition is _WRITE:
        return True
    if transition is _OUTSIDE:
        return False
    if "policy" in configuration:
        return _flow_allows(configuration["policy"], transitions, when, resource)
    if transition is None:
        return False
    if transition not in transitions:
        return False
    return _when_decides(when, resource)


def _when_decides(when, resource) -> bool | None:
    """The answer of a listed transition's ``when`` (``None``: there is
    none, which allows)."""
    if when is None:
        return True
    if _answering_undetermined.get():
        return _when_result(when, resource)
    return _when_allows(when, resource)


def _flow_allows(reference, transitions, when, resource) -> bool | None:
    """The ``scrud_workflow`` operator's answer, in the workflow check, for
    a grant naming the flow `reference` (#70): its transition under the
    flow, as the check computed it (`checking_flows`), must be one of
    `transitions` (``"*"``: any), and `when` must hold with the facts under
    that flow (`asked_flow`). A reference that names no flow
    (``core.flows.flow_for_reference``), a flow that is not one of the
    writer's there (its domain does not cover the type, or no grant there
    names it) and a write that is no valid transition under it allow
    nothing.

    With findings in force (`finding_flows`, the write check's alone), a
    transition so authorized must also meet its requirements (#73,
    ``WorkflowPolicy.unmet_requirements``) over ``findings.content``: when
    one is unmet the grant allows nothing, and the flow is recorded in
    ``findings.unmet`` (replacing an earlier record of it, so that a flow
    named by several grants, or asked again, has one entry). A reserved
    transition (``__SAME_STATE__``, ``__INITIALIZE__``) has none. Where the
    write is no valid transition under one of the writer's flows, the grant
    allows nothing, and the flow is recorded in ``findings.invalid`` when
    the grant lets the writer act from the prior state (`_find_invalid`).
    Findings are recorded only while the write's own question is asked
    (``findings.permission`` in ``findings.context``): a question asked
    inside it, of another type or context (a narrow check's, a hook's),
    is answered as without findings."""
    # Imported here: core.flows imports this module.
    from scrud_django.core.flows import flow_for_reference

    flows = _flow_transitions.get()
    question = _workflow_question.get()
    if flows is None or question is None:
        return False
    flow = flow_for_reference(question[0], reference)
    if flow is None:
        return False
    findings = _flow_findings.get()
    if findings is not None and (findings.permission, findings.context) != (
        question[1],
        question[2],
    ):
        # A question asked inside the write's (of another type, or
        # context): its grants record nothing for the write.
        findings = None
    name = flows.get(flow.pk)
    if name is None:
        if findings is not None and flow.pk in flows:
            _find_invalid(flow, transitions, when, resource, findings)
        return False
    if "*" not in transitions and name not in transitions:
        return False
    with _asking_flow(flow, name):
        decided = _when_decides(when, resource)
    if decided is not True or findings is None:
        return decided
    unmet = flow.policy.unmet_requirements(name, findings.content)
    if unmet:
        findings.unmet[flow.pk] = (flow, name, unmet)
        return False
    return True


def _find_invalid(flow, transitions, when, resource, findings: FlowFindings) -> None:
    """Record `flow` in ``findings.invalid`` when the grant (its
    `transitions` and `when`) lets the writer act from the prior state
    under it, the write being no valid transition there (#73): its
    candidates are ``__INITIALIZE__`` for a write entering the context,
    else the flow's transitions from the stored content's state there
    (``WorkflowPolicy.transitions_from``; none when it is in no state, or
    several); ``"*"`` lists them all, else those the grant lists; and
    `when` holds for one of them, asked with the facts under the flow and
    that candidate as ``transition`` (`_asking_flow`), each in turn until
    one does. An evaluation error is not holding: the next candidate is
    asked."""
    if findings.entering:
        candidates = (INITIALIZE,)
    else:
        prior = findings.prior_state(flow)
        candidates = () if prior is None else flow.policy.transitions_from(prior)
    if "*" not in transitions:
        candidates = tuple(c for c in candidates if c in transitions)
    for candidate in candidates:
        with _asking_flow(flow, candidate):
            if _when_decides(when, resource) is True:
                findings.invalid[flow.pk] = flow
                return


# The compiled ``when`` expressions, by text: ``text -> (environment,
# compiled, or None for one that does not compile)``, most recently used
# last, at most `_WHEN_CACHE_MAX` of them. An entry compiled in another
# environment than scoped-rbac's current one (its settings changed) is
# compiled again.
_WHEN_CACHE: OrderedDict[str, tuple] = OrderedDict()
_WHEN_CACHE_MAX = 256
_WHEN_CACHE_LOCK = threading.Lock()


def _compiled_when(when):
    """`when` (a ``scrud_workflow`` condition's) compiled in scoped-rbac's
    configured environment (``scoped_rbac.conf.cel_environment``), cached by
    text; ``None``, reported (`_report_malformed`), for a `when` that is not
    a string or does not compile."""
    from scoped_rbac.cel import InvalidExpression, compile_expression
    from scoped_rbac.conf import cel_environment

    if type(when) is not str:
        _report_malformed(when, field="when")
        return None
    environment = cel_environment()
    with _WHEN_CACHE_LOCK:
        cached = _WHEN_CACHE.get(when)
        if cached is not None and cached[0] is environment:
            _WHEN_CACHE.move_to_end(when)
            compiled = cached[1]
        else:
            cached = None
    if cached is None:
        try:
            compiled = compile_expression(when, environment)
        except InvalidExpression:
            compiled = None
        with _WHEN_CACHE_LOCK:
            _WHEN_CACHE[when] = (environment, compiled)
            _WHEN_CACHE.move_to_end(when)
            while len(_WHEN_CACHE) > _WHEN_CACHE_MAX:
                _WHEN_CACHE.popitem(last=False)
    if compiled is None:
        _report_malformed(when, field="when")
    return compiled


def _when_allows(when, resource) -> bool:
    """Whether the compiled ``when`` is ``true`` for the question the
    workflow check is asking (`_when_result` is ``True``): ``False`` for
    every other result, an evaluation error included."""
    return _when_result(when, resource) is True


def _when_result(when, resource) -> bool | None:
    """The compiled ``when``'s result for the question the workflow check is
    asking (`asking_workflow`), reading what a CEL condition reads there
    (spec §2): the body's top-level fields as they are in the context
    checked (`condition_resource`), with the configured
    ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook's fields over them (an
    application's own fields, when its hook extends scrud's), computed as
    scoped-rbac computes a condition's (``access.RequestFieldsResource``),
    and scrud's facts (`scrud_django.core.facts.request_fields`) over those:
    the facts ``when`` reads are always scrud's, whatever the configuration.

    ``True`` or ``False``, a ``bool`` result; ``None`` for an evaluation
    error (a fact not known, `scrud_django.core.facts.UNKNOWN`, or a field
    missing), which only `answering_undetermined` reads as undetermined.
    When the configured hook fails (it cannot be resolved, raises, or
    answers something other than a mapping: logged at ERROR, and the fields
    are undetermined), ``None`` under `answering_undetermined` (the asking
    request carries no session, headers, auth or ``resolver_match``, so a
    hook reading them may fail where the live write would succeed: depends,
    never a wrong no), else ``False``. ``False`` without that question in
    force, when computing the fields raises, and for a result that is not a
    ``bool``.
    """
    # scoped-rbac's `cel.evaluate` answers ``None`` both for an evaluation
    # error and for a result that is not a bool: the result's type tells them
    # apart.
    from cel_expr_python import cel
    from scoped_rbac.conf import request_fields_hook

    # Imported here: they import this module.
    from scrud_django.core import facts
    from scrud_django.core.workflow import plain_body

    question = _workflow_question.get()
    if question is None:
        return False
    request, permission, context = question
    # A failing hook: undetermined while asking what a user may do, else a
    # refusal.
    hook_failed = None if _answering_undetermined.get() else False
    try:
        request_fields_hook()
    except Exception:
        logger.exception(
            'The SCOPED_RBAC["REQUEST_FIELDS"] hook cannot be resolved; a '
            "scrud_workflow condition's when is undetermined: the condition "
            "denies (while asking what a user may do: depends)."
        )
        return hook_failed
    try:
        body = condition_resource(plain_body(resource), context, every=True)
        fields = access.RequestFieldsResource(request, permission, context, body).fields
        if fields is None:
            # The hook raised or answered a non-mapping (logged by
            # scoped-rbac).
            return hook_failed
        fields = {
            **fields,
            **facts.request_fields(
                request, permission=permission, context=context, resource=body
            ),
        }
        result = when.eval(data=fields)
    except Exception:
        logger.debug(
            "A scrud_workflow condition's when could not be evaluated: the "
            "condition denies.",
            exc_info=True,
        )
        return False
    if result.type() == cel.Type.BOOL:
        return result.value() is True
    if result.type() == cel.Type.ERROR:
        logger.debug(
            "A scrud_workflow condition's when could not be evaluated: %s",
            result.value(),
        )
        return None
    return False


def _report_malformed(value, field="authorized_transitions"):
    """Log (at ERROR) that a ``scrud_workflow`` condition's `field`
    (``authorized_transitions``, a list of names; or ``when``, a CEL
    expression) is the malformed `value`, once per value per process: the
    most recent `_MALFORMED_REPORTED_MAX` values logged are remembered (a
    value forgotten since is logged again)."""
    key = repr(value) if field == "authorized_transitions" else f"{field}={value!r}"
    with _MALFORMED_REPORTED_LOCK:
        if key in _MALFORMED_REPORTED:
            _MALFORMED_REPORTED.move_to_end(key)
            return
        _MALFORMED_REPORTED[key] = True
        while len(_MALFORMED_REPORTED) > _MALFORMED_REPORTED_MAX:
            _MALFORMED_REPORTED.popitem(last=False)
    if field == "authorized_transitions":
        logger.error(
            "A scrud_workflow condition's authorized_transitions must be a list "
            "of transition names (strings), not %s: the condition denies (logged "
            "once per value).",
            repr(value),
        )
    else:
        logger.error(
            "A scrud_workflow condition's when must be a CEL expression (a "
            "string) that compiles, not %s: the condition denies (logged once "
            "per value).",
            repr(value),
        )
