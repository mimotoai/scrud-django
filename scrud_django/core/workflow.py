"""The workflow check of a write, without DRF: every scrud front end asks it
(``scrud_django.drf.validators.WorkflowValidator`` on DRF), and so may an app's
own models, with a type IRI and plain JSON mappings.

A write is checked under the workflow policy of every context concerned
(`scrud_django.workflow.workflow_policies_for`: the context's stored policy,
else the settings default): those the stored content is in and those the
proposed content names, so that moving a resource out of a context is
checked under that context's policy too. In each of them that has a policy,
a create must be a valid initial state and an update a valid transition, and
the user must be authorized for the transition (`current_transition`, which
the ``scrud_workflow`` operator reads) in that context. A context an update
moves the resource into (one the proposed content names and the stored
content is not in) is checked as a create there: the content must be a valid
initial state and the user authorized for ``__INITIALIZE__`` by the
request's method (``http.PUT``, not ``http.POST``). All of them must pass. A
resource in no context is checked under the settings default, and only a
superuser may make its transition, as scoped-rbac's object checks allow. In
a context where no policy applies that the write keeps or moves the resource
into, a grant conditioned on ``scrud_workflow`` allows nothing
(`NoWorkflowPolicyDenied`); one it leaves is not asked (#4), unless the
writer's flows apply there (#70): then it is asked as one kept, the
flows' transitions being the leaving ones. Operators and
the `narrow` checks read the body as sent, a ``dict``; a CEL condition reads
it with the context checked as its ``rbac_context`` (`condition_resource`).

A superuser (`is_workflow_superuser`: active and ``is_superuser``) overrides
the policy of a context that would refuse the write itself (content in no
state or in several, no transition between its states, a ``restrict_update``
state edited in place, a create or move in in no initial state): the
transition there is ``__OVERRIDE__`` (`override_transition`), and the
decision keeps the error it overrode (`ContextDecision.overridden`). It is
authorized as any other transition: the type's own checks (`narrow`) are
asked about ``__OVERRIDE__``. Where the policy allows the write, a
superuser's is its own transition, not an override.

An error under a stored policy the requester may not read, or about a stored
resource they may not read, names neither the policy nor its states
(`HiddenWorkflowTransitionError`).

**Flows** (#70). A ``scrud_workflow`` grant naming a ``policy`` draws its
transitions from that flow (`scrud_django.core.flows`): in each named
context the check computes the write's transition under each of the
writer's flows there (`requester_flows`; a superuser has none), ``None``
where it is invalid under one (which refuses nothing by itself), and asks
every grant with them in force (`authz.checking_flows`). A context's
type-bound policy still refuses an invalid write as above; where none
applies, a grant naming a flow under which the write's transition is one it
grants allows it. The decision records, in each context, the writer's flows
under which the write is a valid transition (`ContextDecision.flows`),
whichever grant allowed it; a context without a type-bound policy has a
decision only when it has such flows (`ContextDecision.flows_only`). A
refusal's reasons name the flows tried, each only for a requester who may
read its policy and adopted revision (`flows_tried_reasons`).

**Transition requirements** (#73). Where no type-bound policy applies, a
flow grant that authorizes the write's transition allows it only when the
content to be stored meets that transition's requirements under the flow
(`authz.finding_flows`, which records the flows whose requirements refused
it). When nothing allows the write and such a flow was found, the refusal
is a 400 `WorkflowRequirementUnmetError` (`requirement_unmet_error`) naming
each such flow's unmet requirements, not the 403 of a writer no grant
authorizes; an entry names the flow only for a writer who may read it and,
for an update, the stored resource (`flow_unmet_entry`); its messages
always. Else, when the write is no valid transition under a flow whose
grant lets the writer act from the prior state (it lists a transition from
that state, or ``__INITIALIZE__`` entering, whose ``when`` holds:
`authz._find_invalid`), the refusal is a 400 `WorkflowTransitionError`
naming those flows, not the 403. Neither 400 is given when a narrow check
refuses the write (`_findings_are_why`): the refusal is then as before.

Where a type-bound policy applies, its own transition's requirements bind
every writer but a superuser, whichever grant authorized the transition: an
authorized write whose content fails them is the 400 naming the policy's
(`policy_unmet_entry`). Its flows' grants ask theirs as above; refused while
such a flow was found, the 400 names the flows' unmet requirements, then
the policy's own (`authorize`). A write that is no valid transition under
the type-bound policy is refused by it as before, ahead of all of this.
"""

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.core.exceptions import ImproperlyConfigured
from scoped_rbac import access
from scoped_rbac.policy import Permission

from scrud_django.core.authz import (
    FlowFindings,
    _checking_transition,
    _checking_write,
    _consume_workflow_mark,
    _mark_workflow_authorized,
    _not_checking_write,
    _not_finding_flows,
    _reading_every_context,
    _workflow_authorized,
    asking_workflow,
    checking_flows,
    condition_resource,
    content_of,
    finding_flows,
    is_workflow_superuser,
    may_read_in_context,
    request_actor,
)
from scrud_django.core.decisions import (
    NULL_CONTENT,
    WORKFLOW_ERRORS,
    ContextDecision,
    FlowTransition,
    NullContent,
    WorkflowDecision,
    context_transition,
    is_entering,
    normalized_contexts_after,
    override_transition,
    snapshot_prior,
    states_entered_by,
)
from scrud_django.core.facts import the_writes_checks
from scrud_django.core.flows import Flow, may_name_flows, requester_flows
from scrud_django.core.policy_revisions import (
    check_last_revision,
    check_type_and_context_kept,
    validate_domain_policy,
    validate_revisioned_policy,
)
from scrud_django.core.urns import check_policy_urn, is_workflow_urn
from scrud_django.core.versions import audit_label
from scrud_django.exceptions import (
    HiddenWorkflowTransitionError,
    ResourceUrnTakenError,
    StoredPolicyReference,
    UnmetRequirements,
    WorkflowAmbiguousStateError,
    WorkflowPolicyInvalidError,
    WorkflowRequirementUnmetError,
    WorkflowTransitionError,
)
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource
from scrud_django.registration import write_db
from scrud_django.workflow import (
    LEGACY_STATE_FIELDS,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_URI,
    TransitionRequirement,
    WorkflowPolicy,
    default_workflow_policy_for,
    is_domain_form,
    is_revisioned,
    stored_policies_in,
    workflow_policies_for,
)


class WorkflowRequestRequired(ImproperlyConfigured):
    """`workflow_check` was asked without a request where a workflow policy
    applies: there is no user to authorize the transition for."""

    def __init__(self, message=None):
        super().__init__(
            message
            or "The workflow check needs the request to authorize workflow transitions."
        )


class NoWorkflowPolicyDenied(access.AccessDenied):
    """A write refused in a context where no workflow policy applies: a grant
    conditioned on ``scrud_workflow`` is the only reason it would be allowed
    there (`authorize_without_policy`). Its message and code are
    ``access.AccessDenied``'s."""


@contextmanager
def authorizing_write(
    request,
    *,
    covered: bool,
    authorized: bool = False,
    type_iri: str | None = None,
    stored_pk: int | None = None,
):
    """The block in which a check of `request` runs: for a write the
    workflow check covers (`covered`), with the ``scrud_workflow`` operator
    allowing (the workflow check decides the transition); with `authorized`
    (the post-save check), only once the workflow check has authorized the
    write of the resource `stored_pk` (``None`` for a create) of the type
    `type_iri` (`_workflow_authorized`: never without a `type_iri`).
    Anywhere else ``scrud_workflow`` refuses.

    Its checks are the write's own (`scrud_django.core.facts.
    the_writes_checks`): one of the write's action, type and item reads the
    facts its request recorded."""
    if covered and (
        not authorized
        or _workflow_authorized(request, type_iri=type_iri, stored_pk=stored_pk)
    ):
        operator = _checking_write()
    else:
        operator = _not_checking_write()
    with operator, the_writes_checks(request):
        yield


def check_policy_is_unique(content, pk=None):
    """Refuse (`WorkflowPolicyInvalidError`, 400) the ``WorkflowPolicy``
    `content` (of the resource `pk`, ``None`` for a create) when another
    stored policy for its type applies in one of its contexts. Run by
    `validate_policy_write`, and again after the save under
    `lock_workflow_policy_type`
    (`scrud_django.core.writes.serialized_policy_save`), so that
    of two concurrent writes the second is refused."""
    if is_domain_form(content):
        # Any number of domain policies share a type and context (#70).
        return
    resource_type = content.get("resource_type")
    contexts = rbac_contexts_of(content)
    stored = stored_policies_in(resource_type, contexts)
    for rbac_context in contexts:
        others = [policy for policy in stored[rbac_context] if policy.pk != pk]
        if others:
            raise WorkflowPolicyInvalidError(
                f"A WorkflowPolicy for {resource_type!r} already exists in "
                f"context {rbac_context!r}; update or delete it instead."
            )


def check_urn_free(body: Mapping, stored_pk: int | None) -> None:
    """Refuse (`ResourceUrnTakenError`, 409) a ``WorkflowPolicy`` write
    `body` whose ``urn`` a resource other than `stored_pk` has."""
    urn = body.get("urn")
    if is_workflow_urn(urn) and (
        Resource.objects.using(write_db())
        .filter(urn=urn)
        .exclude(pk=stored_pk)
        .exists()
    ):
        raise ResourceUrnTakenError(f"The URN {urn!r} is taken.")


def validate_policy_write(
    body: Mapping, stored_pk: int | None, stored: Mapping | None
) -> None:
    """Refuse (`WorkflowPolicyInvalidError`, 400, with the reason as its
    ``detail``) a ``WorkflowPolicy`` write `body` (replacing the stored
    policy `stored_pk` whose content is `stored`, both ``None`` for a
    create; `stored` is required, so that no caller leaves it out of a PUT
    and gets a create's checks, and a stored policy whose content is not an
    object is read as one with no field) whose ``rbac_context`` is present
    but not a string (a policy is in exactly one context), whose ``urn`` is
    malformed or, on a replacement, changes the policy's (one that omits
    it keeps the stored one; `scrud_django.core.urns.check_policy_urn`), that sets the
    server's ``last_revision``
    (`scrud_django.core.policy_revisions.check_last_revision`), that
    changes the ``resource_type`` or ``rbac_context`` of a policy that is
    revisioned or has revisions
    (`scrud_django.core.policy_revisions.check_type_and_context_kept`), or
    that would be a second stored policy for its type in its context
    (`check_policy_is_unique`); and, by its form (#62,
    ``scrud_django.workflow.is_revisioned``):

    - in the legacy form, one with ``adopted`` (both forms at once), one
      without all of ``initial_states``, ``states`` and ``transitions``,
      one replacing a revisioned policy (there is no way back), or one
      failing `WorkflowPolicy`'s checks;
    - in the revisioned form, one failing
      `scrud_django.core.policy_revisions.validate_revisioned_policy` (its
      revisions read on `write_db`).

    It never changes `body`. A ``urn`` another resource has is refused
    too (`ResourceUrnTakenError`, 409; the save refuses it again, for a
    race)."""
    if "rbac_context" in body and not isinstance(body["rbac_context"], str):
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy's rbac_context must be a string (one context), "
            f"not {body['rbac_context']!r}."
        )
    if stored_pk is None:
        stored = None
    elif not isinstance(stored, Mapping):
        # Stored past the API as no object (null included): it has none of
        # the fields, the legacy form (`is_revisioned`).
        stored = {}
    check_policy_urn(body, stored if stored_pk is not None else None)
    check_urn_free(body, stored_pk)
    check_last_revision(body, stored)
    check_type_and_context_kept(body, stored_pk, stored, write_db())
    if is_domain_form(body):
        validate_domain_policy(body, stored_pk, stored, write_db())
    elif is_revisioned(body):
        validate_revisioned_policy(body, stored_pk, stored, write_db())
    else:
        _validate_legacy_policy(body, stored)
    check_policy_is_unique(body, stored_pk)


def _validate_legacy_policy(body: Mapping, stored: Mapping | None) -> None:
    """Refuse (`WorkflowPolicyInvalidError`) the ``WorkflowPolicy`` write
    `body` in the legacy form (replacing the stored content `stored`,
    ``None`` for a create) with ``adopted``, without one of
    `LEGACY_STATE_FIELDS`, replacing a revisioned policy, or failing
    `WorkflowPolicy`'s checks."""
    if "adopted" in body:
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy has its own initial_states, states and "
            "transitions (the legacy form) or adopts one of its revisions "
            "(adopted), not both."
        )
    missing = [field for field in LEGACY_STATE_FIELDS if field not in body]
    if missing:
        raise WorkflowPolicyInvalidError(
            "A WorkflowPolicy with state fields of its own (the legacy form) "
            "needs all of initial_states, states and transitions; missing: "
            f"{', '.join(missing)}."
        )
    if stored is not None and is_revisioned(stored):
        raise WorkflowPolicyInvalidError(
            "A revisioned WorkflowPolicy cannot be put back into the legacy "
            "form; draft a revision and adopt it."
        )
    try:
        WorkflowPolicy(body)
    except ImproperlyConfigured as e:
        raise WorkflowPolicyInvalidError(str(e)) from e


# An alias of `NULL_CONTENT`, its earlier name (re-exported by
# ``scrud_django.validators``).
NULL_STORED_CONTENT = NULL_CONTENT


def _contexts(value, name):
    """`value` (a `Create`'s or `Update`'s `name`) as a tuple of contexts,
    or ``None``; a ``str`` is one context, not a sequence of them."""
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise TypeError(f"{name} must be a sequence of contexts, not {value!r}.")
    return tuple(value)


def _content(value, name):
    """Refuse (``TypeError``) a `value` (a write's `name`) that is not a
    ``Mapping``: a body, or stored content, that is a JSON object."""
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a Mapping, not {type(value).__name__}.")


@dataclass(frozen=True)
class Create:
    """A create of `proposed` (the body as sent), the input `workflow_check`
    checks as a valid initial state in each context concerned.

    - `contexts_after` are the contexts the write names; by default
      ``rbac_contexts_of(proposed)``.

    Raises ``TypeError`` for a `proposed` that is not a ``Mapping``."""

    proposed: Mapping
    contexts_after: Sequence[str] | None = None

    def __post_init__(self):
        _content(self.proposed, "proposed")
        object.__setattr__(
            self, "contexts_after", _contexts(self.contexts_after, "contexts_after")
        )


@dataclass(frozen=True)
class Update:
    """An update of the stored resource `stored_pk` from `prior` (its
    stored content: a ``Mapping``, or `NULL_CONTENT`, `prior_from`) to
    `proposed` (the body as sent), the input `workflow_check` checks as a
    transition in each context concerned.

    - `readable` says whether the requester may read the stored resource:
      an error about an update of one they may not read is hidden
      (`errors_hidden_unless_readable`). Required: a caller asks it.
    - `stored_pk` is the resource the workflow mark names
      (`_mark_workflow_authorized`); ``None``, an update that does not say
      which resource it writes, is not marked, and the post-save check of
      no save matches it.
    - `contexts_before` and `contexts_after` are the contexts the resource
      is in and those the write names; by default ``rbac_contexts_of`` of
      `prior` and of `proposed`.

    Raises ``TypeError`` for a `prior` or `proposed` of another type or a
    `readable` that is not callable."""

    prior: Mapping | NullContent
    proposed: Mapping
    readable: Callable[[], bool]
    stored_pk: int | None
    contexts_before: Sequence[str] | None = None
    contexts_after: Sequence[str] | None = None

    def __post_init__(self):
        if not isinstance(self.prior, NullContent):
            _content(self.prior, "prior (or NULL_CONTENT)")
        _content(self.proposed, "proposed")
        if not callable(self.readable):
            raise TypeError(
                "An Update's readable must be callable (whether the requester "
                f"may read the stored resource), not {self.readable!r}."
            )
        for name in ("contexts_before", "contexts_after"):
            object.__setattr__(self, name, _contexts(getattr(self, name), name))


def prior_from(value: object) -> Mapping | NullContent:
    """`value` (stored content) as an `Update`'s ``prior``: `NULL_CONTENT`
    for ``None`` (JSON null), a ``Mapping`` itself. Anything else raises
    ``TypeError``. For an app's own models; a ``Resource``'s is
    `prior_of`."""
    if value is None:
        return NULL_CONTENT
    if isinstance(value, Mapping):
        return value
    raise TypeError(
        f"Stored content must be a Mapping or None, not {type(value).__name__}."
    )


def prior_of(instance: Resource) -> Mapping | NullContent:
    """The stored content of the ``Resource`` `instance` as an `Update`'s
    ``prior`` (`prior_from`). Content that is not an object, which only a
    resource stored before 0.12.0 can have, is `NULL_CONTENT`, which the
    check reads as it always read such content: in the default context and
    in no state."""
    content = instance.content
    return content if isinstance(content, Mapping) else NULL_CONTENT


def plain_body(data):
    """`data` (a parsed body) as the workflow check gives it to operators and
    `narrow` checks: itself when it is a ``dict``, a ``dict`` copy of a
    mapping of another type, ``{}`` for a body that is not a JSON object."""
    if type(data) is dict:
        return data
    if isinstance(data, Mapping):
        return dict(data)
    return {}


def workflow_check(
    request,
    *,
    type_iri: str,
    write: Create | Update,
    narrow: Sequence[Callable] = (),
    post_save_type_iri: str | None = None,
) -> WorkflowDecision:
    """Check `request`'s `write` (a `Create`, or an `Update` of its stored
    content) of the type `type_iri`, as the module describes, and return
    what it decided: the `WorkflowDecision` (``checked=True``) of the write
    of the stored resource (an `Update`'s ``stored_pk``; ``None`` for a
    `Create`) by the request's user (``None`` when there is none or it is
    not authenticated), with the transition it authorized in each context
    with a policy (``None`` as the context: the resource is in none), each
    computed as `scrud_django.core.decisions.context_transition` computes
    it, or, for a superuser where that raises a workflow error,
    ``__OVERRIDE__`` (`scrud_django.core.decisions.override_transition`)
    with the error as the context's ``overridden``. Without a request where
    no policy applies, a decision with no contexts.

    `narrow` checks, ``(request, body, context) -> bool``, may refuse a
    transition the request's policy allows, never allow one it refuses:
    each is asked, while the transition is being authorized, with the body
    as sent (`plain_body`) and the context.

    It first removes any mark an earlier check left on the request
    (`_consume_workflow_mark`): this check replaces it, and one that fails
    leaves none. When every context passes, it marks the request authorized
    (`_mark_workflow_authorized`) for this one write: of the stored
    resource (an `Update`'s ``stored_pk``; ``None`` for a `Create`), named
    by the type `post_save_type_iri` (the type the write's post-save check
    names; by default `type_iri`), carrying the decision it returns, which
    the save then sends (`scrud_django.core.decisions.applying`). An
    `Update` without a ``stored_pk`` is not marked: the post-save check of
    no save matches it. The save that uses the mark consumes it
    (`scrud_django.core.writes.save_checked`).

    Raises ``TypeError`` for a `write` that is neither (a delete runs no
    workflow check: follow-up ``delete-no-workflow-check``),
    `WorkflowTransitionError` (or a subclass) for a transition that is
    invalid or not authorized, `WorkflowRequirementUnmetError` (400) for
    an authorized one whose requirements the content does not meet (#73),
    `NoWorkflowPolicyDenied` in a context without a policy, and
    `WorkflowRequestRequired` without a request where a policy applies."""
    _consume_workflow_mark(request)
    if isinstance(write, Create):
        prior = None
        readable = None
        stored_pk = None
        contexts_before: Sequence[str] = ()
    elif isinstance(write, Update):
        prior = write.prior
        readable = write.readable
        stored_pk = write.stored_pk
        stored_before = write.contexts_before
        contexts_before = (
            rbac_contexts_of(prior) if stored_before is None else stored_before
        )
    else:
        raise TypeError(
            "workflow_check checks a Create or an Update, not "
            f"{type(write).__name__}; a delete runs no workflow check "
            "(follow-up delete-no-workflow-check)."
        )
    proposed = write.proposed
    contexts_after = write.contexts_after
    if contexts_after is None:
        contexts_after = rbac_contexts_of(proposed)
    # A write in no context at all is checked under the settings default
    # (`normalized_contexts_after`), in context None.
    contexts_after = normalized_contexts_after(contexts_before, contexts_after)
    contexts = list(dict.fromkeys(list(contexts_before) + list(contexts_after)))
    if contexts != [None]:
        policies = list(workflow_policies_for(type_iri, contexts))
    else:
        policies = [(None, default_workflow_policy_for(type_iri))]
    # The request is needed only where a policy applies; without one (a
    # serializer used outside a request) there is no user whose grants a
    # context without a policy could condition.
    if request is None:
        if any(p is not None for _, p in policies):
            raise WorkflowRequestRequired()
        return _decision(type_iri, write, stored_pk, None, prior, contexts_after, ())
    transitions = []
    superuser = is_workflow_superuser(request)
    flows_by_context = _flows_by_context(
        request,
        type_iri,
        contexts,
        prior=prior,
        proposed=proposed,
        contexts_before=contexts_before,
        contexts_after=contexts_after,
    )

    def flows_in(context) -> _FlowsIn:
        return flows_by_context.get(context, _NO_FLOWS)

    for c, policy in policies:
        if policy is None:
            continue
        # A context the resource enters (not one it is stored in, or any
        # of a create's) has no prior state there: the write creates it
        # there. One it leaves (stored in, not named) is an ordinary
        # transition there from the stored content, flagged leaving (#36).
        entering = is_entering(c, prior=prior, contexts_before=contexts_before)
        leaving = c in contexts_before and c not in contexts_after
        with errors_hidden_unless_readable(policy, request, prior, readable):
            transition_data, overridden = _transition_or_override(
                policy,
                prior,
                proposed,
                entering=entering,
                leaving=leaving,
                superuser=superuser,
            )
        transitions.append(
            (
                policy,
                ContextDecision(
                    context=c,
                    policy=policy.reference,
                    transition=transition_data,
                    error=None,
                    entering=entering,
                    leaving=leaving,
                    overridden=overridden,
                    flows=flows_in(c).valid(),
                ),
            )
        )
    # The type-bound policy's transition requirements bind every writer but
    # a superuser, and its flows' grants ask theirs (#73), recording the
    # flows that refused it.
    for policy, entry in transitions:
        c = entry.context
        findings = FlowFindings(
            permission=Permission(access.action_iri_for(request.method), type_iri),
            context=c,
            content=proposed,
            entering=flows_in(c).entering,
            prior=prior,
            stored_pk=stored_pk,
            errors=flows_in(c).errors,
        )
        with (
            errors_hidden_unless_readable(policy, request, prior, readable),
            checking_flows(flows_in(c).names()),
            finding_flows(findings),
        ):
            authorize(
                request,
                type_iri,
                policy,
                entry.transition,
                c,
                proposed,
                narrow,
                tried=flows_in(c).pairs,
                findings=findings,
                superuser=superuser,
                prior=prior,
                readable=readable,
            )
    # Without a policy only the contexts the write keeps or puts the resource
    # in are asked: leaving one asks nothing there (#4), as a writer with no
    # grant there may leave it, so a grant conditioned on scrud_workflow
    # there must not refuse the move. Unless the writer's flows apply there
    # (#70): leaving is then a transition under them (`_flows_by_context`),
    # asked as any other, so a plain grant there allows it, and a flow
    # grant only if it lists the leaving transition.
    # The flows' grants there also ask their transitions' requirements of
    # the content to be stored (#73), recording the flows that refused it.
    for c, policy in policies:
        if policy is None and (c in contexts_after or flows_in(c).pairs):
            findings = FlowFindings(
                permission=Permission(access.action_iri_for(request.method), type_iri),
                context=c,
                content=proposed,
                entering=flows_in(c).entering,
                prior=prior,
                stored_pk=stored_pk,
                errors=flows_in(c).errors,
            )
            with checking_flows(flows_in(c).names()), finding_flows(findings):
                authorize_without_policy(
                    request,
                    type_iri,
                    c,
                    proposed,
                    narrow,
                    tried=flows_in(c).pairs,
                    findings=findings,
                    prior=prior,
                    readable=readable,
                )
    # A context no type-bound policy applies in records the writer's flows
    # there, when the write is a valid transition under one of them.
    flows_only = [
        ContextDecision(
            context=c,
            policy=None,
            transition=None,
            error=None,
            entering=flows_in(c).entering,
            leaving=c in contexts_before and c not in contexts_after,
            flows=flows_in(c).valid(),
        )
        for c, policy in policies
        if policy is None and flows_in(c).valid()
    ]
    decision = _decision(
        type_iri,
        write,
        stored_pk,
        request_actor(request),
        prior,
        contexts_after,
        [entry for _, entry in transitions] + flows_only,
    )
    # The post-save check lets a grant conditioned on scrud_workflow allow
    # only the one write authorized here: of this resource, of this type.
    # The decision rides with the mark to the save that writes it.
    if prior is None or stored_pk is not None:
        _mark_workflow_authorized(
            request,
            type_iri=type_iri if post_save_type_iri is None else post_save_type_iri,
            stored_pk=stored_pk,
            decision=decision,
        )
    return decision


@dataclass(frozen=True)
class _FlowsIn:
    """The writer's flows (#70) in one context of a write: each
    ``(Flow, TransitionData or None)``, the write's transition under it
    (``None``: no valid transition there), and whether the write is
    `entering` the context; `errors`, flow pk -> the workflow error that
    made the write no valid transition under the flow, which the refusal
    may name (`flows_tried_reasons`). The stored content's state under each
    flow, from which a writer may act though the write is no valid
    transition (#73), is classified lazily
    (`authz.FlowFindings.prior_state`), only when a grant naming a flow
    under which the write is no valid transition is asked
    (`authz._find_invalid`): a write valid under every flow asked pays
    nothing for it."""

    pairs: tuple = ()
    entering: bool = False
    errors: Mapping[int, Exception] = field(default_factory=dict)

    def names(self) -> dict[int, str | None]:
        """Policy pk -> the transition's name (`authz.checking_flows`)."""
        return {
            flow.pk: None if data is None else data.transition
            for flow, data in self.pairs
        }

    def valid(self) -> tuple[FlowTransition, ...]:
        """The `FlowTransition` of each flow the write is a valid transition
        under, ordered by URN."""
        found = [
            FlowTransition(
                urn=flow.urn,
                revision=flow.revision,
                transition=data,
                entered=states_entered_by(data, self.entering),
            )
            for flow, data in self.pairs
            if data is not None
        ]
        return tuple(sorted(found, key=lambda flow: flow.urn))


_NO_FLOWS = _FlowsIn()


def _flows_by_context(
    request, type_iri, contexts, *, prior, proposed, contexts_before, contexts_after
) -> dict[str | None, _FlowsIn]:
    """The writer's flows (`requester_flows`, for the request's action) in
    each named context of a write, with the write's transition under each
    (`context_transition`; ``None`` for a workflow error, which `_FlowsIn`
    keeps in its ``errors``), entering and
    leaving the context as the type-bound transition there does. A
    superuser has none; nor has a writer whose policy names no flow on the
    type there (`may_name_flows`, told from the merged policy the write's
    other checks build), whose grants are then not read again."""
    named = [c for c in contexts if isinstance(c, str)]
    action = access.action_iri_for(request.method)
    if not named or not may_name_flows(request, type_iri, named, action=action):
        return {}
    found = requester_flows(request, type_iri, named, action=action)
    by_context = {}
    for c in named:
        entering = is_entering(c, prior=prior, contexts_before=contexts_before)
        leaving = c in contexts_before and c not in contexts_after
        pairs = []
        errors = {}
        for grant_set in found.get(c, ()):
            flow = grant_set.flow
            try:
                data = context_transition(
                    flow.policy,
                    prior,
                    proposed,
                    entering=entering,
                    leaving=leaving,
                )
            except WORKFLOW_ERRORS as error:
                # No valid transition under it: refuses nothing by itself;
                # kept for the refusal to name (`flows_tried_reasons`).
                data = None
                errors[flow.pk] = error
            pairs.append((flow, data))
        by_context[c] = _FlowsIn(tuple(pairs), entering, errors)
    return by_context


def _transition_or_override(policy, prior, proposed, *, entering, leaving, superuser):
    """``(TransitionData, overridden error or None)`` of the write in one
    context: `context_transition`'s, or, when that raises a workflow error
    and the user is a `superuser`, `override_transition`'s with that error.
    Anyone else's error is raised."""
    try:
        data = context_transition(
            policy, prior, proposed, entering=entering, leaving=leaving
        )
    except WORKFLOW_ERRORS as error:
        if not superuser:
            raise
        data = override_transition(
            policy, prior, proposed, entering=entering, leaving=leaving
        )
        return data, error
    return data, None


def _decision(type_iri, write, stored_pk, actor, prior, contexts_after, contexts):
    """`workflow_check`'s `WorkflowDecision` of `write`."""
    return WorkflowDecision(
        type_iri=type_iri,
        stored_pk=stored_pk,
        actor=actor,
        checked=True,
        prior=snapshot_prior(prior),
        proposed=write.proposed,
        contexts_after=contexts_after,
        contexts=contexts,
        api_label=audit_label(),
    )


@contextmanager
def errors_hidden_unless_readable(workflow_policy, request, prior=None, readable=None):
    """A workflow error becomes a `HiddenWorkflowTransitionError`, which
    names neither the policy nor any state (the same status, ``type`` and
    ``title``), when the requester may not read what it would reveal:

    - a stored policy they may not read (``http.GET`` on ``WorkflowPolicy``
      in none of its contexts): the resource may be in a context of someone
      else's;
    - for a revisioned policy, the revision it adopts, whose states the
      error names, when they may not read it (``http.GET`` on
      ``WorkflowPolicyRevision`` in none of its contexts): neither type's
      grants show the other's content;
    - for an update (a `prior`), the stored resource, when `readable` says
      they may not read it: the error's prior state, its message and which
      error it is all tell the stored state, which a grant to write (one
      conditioned on ``scrud_workflow``, say) does not let them read.

    Other errors (under readable policies and settings defaults, for a
    create, or for a reader of the resource) are unchanged
    (`_may_read_policy`)."""
    try:
        yield
    except WorkflowTransitionError as e:
        if not _may_read_policy(request, workflow_policy, prior, readable):
            raise HiddenWorkflowTransitionError() from e
        raise


def _may_read_policy(request, workflow_policy, prior=None, readable=None) -> bool:
    """Whether an error under `workflow_policy` may name it to `request`'s
    user (#62's hidden-errors rule, `errors_hidden_unless_readable`): they
    may read (``http.GET`` in one of its contexts) its stored policy, if it
    has one, and the revision it adopts, if any, and, for an update (a
    `prior`), the stored resource (`readable`, when given). A settings
    default has no stored policy to hide."""
    for type_uri, stored in (
        (WORKFLOW_POLICY_TYPE_URI, workflow_policy.resource),
        (
            WORKFLOW_POLICY_REVISION_TYPE_URI,
            getattr(workflow_policy, "revision", None),
        ),
    ):
        if stored is not None and not may_read_in_context(
            request, type_uri, content_of(stored), stored.rbac_contexts
        ):
            return False
    return not (prior is not None and readable is not None and not readable())


def _may_read_flow(request, flow: Flow, prior=None, readable=None) -> bool:
    """Whether a refusal may name `flow` to `request`'s user: its stored
    policy and adopted revision both exist and they may read them, and, for
    an update (a `prior`), the stored resource (`readable`, when given), as
    `_may_read_policy` decides."""
    policy = flow.policy
    if policy.resource is None or getattr(policy, "revision", None) is None:
        return False
    return _may_read_policy(request, policy, prior, readable)


def flow_unmet_entry(
    request,
    flow: Flow,
    transition: str,
    unmet: Sequence[TransitionRequirement],
    *,
    prior,
    readable,
) -> UnmetRequirements:
    """The entry of a `WorkflowRequirementUnmetError` for `flow`, whose
    `transition`'s requirements `unmet` the write's content does not meet:
    naming the flow (its URN and adopted revision) and the transition only
    when `request`'s user may read it (`_may_read_flow`, with the update's
    `prior` and `readable`); the requirements' messages always. A hidden
    entry holds none of them."""
    requirements = tuple(requirement.data() for requirement in unmet)
    if not _may_read_flow(request, flow, prior, readable):
        return UnmetRequirements(None, None, None, requirements, visible=False)
    return UnmetRequirements(
        policy=flow.urn,
        revision=flow.revision,
        transition=transition,
        requirements=requirements,
        visible=True,
    )


def policy_unmet_entry(
    request,
    workflow_policy: WorkflowPolicy,
    transition: str,
    unmet: Sequence[TransitionRequirement],
    *,
    prior,
    readable,
) -> UnmetRequirements:
    """The entry of a `WorkflowRequirementUnmetError` for the type-bound
    `workflow_policy`, whose `transition`'s requirements `unmet` the write's
    content does not meet: naming the policy by its stored content's
    ``urn`` (``None``: a settings default, or a policy without one), its
    adopted revision's number (``None``: none, a legacy policy or a
    settings default) and the transition only when `request`'s user may
    read them (`_may_read_policy`, with the update's `prior` and
    `readable`); the requirements' messages always. A hidden entry holds
    none of them."""
    requirements = tuple(requirement.data() for requirement in unmet)
    if not _may_read_policy(request, workflow_policy, prior, readable):
        return UnmetRequirements(None, None, None, requirements, visible=False)
    stored = workflow_policy.resource
    urn = None if stored is None else content_of(stored).get("urn")
    reference = workflow_policy.reference
    # A settings default (`DefaultPolicyReference`) has no revision.
    revision = (
        reference.revision_number
        if isinstance(reference, StoredPolicyReference)
        else None
    )
    return UnmetRequirements(
        policy=urn if isinstance(urn, str) and urn else None,
        revision=revision,
        transition=transition,
        requirements=requirements,
        visible=True,
    )


def requirement_unmet_error(
    entries: Sequence[UnmetRequirements],
) -> WorkflowRequirementUnmetError:
    """The 400 refusing a write whose content does not meet the
    requirements of `entries` (a flow's, `flow_unmet_entry`; a type-bound
    policy's, `policy_unmet_entry`), in the order given: the caller orders
    them (the flows by URN, then the type-bound policy's)."""
    return WorkflowRequirementUnmetError(tuple(entries))


def flows_tried_reasons(request, tried, errors=None) -> tuple[str, ...]:
    """The refusal's reasons naming the flows tried (#70): for each
    ``(Flow, TransitionData or None)`` of `tried`, its URN, adopted revision
    and the transition the write is under it, only when the requester may
    read (``http.GET``) both the stored policy and that revision in one of
    their contexts, as #62's hidden-errors rule
    (`errors_hidden_unless_readable`); a flow they may not read is left
    out. With `errors` (flow pk -> the workflow error that made the write
    no valid transition under it, `_FlowsIn.errors`), a flow under which
    the content is in several states says so, naming them: the content
    cannot be classified until the flow's conditions exclude each other."""
    reasons = []
    for flow, data in tried:
        if not _may_read_flow(request, flow):
            continue
        seen = (
            "no valid transition"
            if data is None
            else f"the transition {data.transition!r}"
        )
        error = None if errors is None or data is not None else errors.get(flow.pk)
        if isinstance(error, WorkflowAmbiguousStateError):
            names = ", ".join(repr(state) for state in error.matching_states)
            whose = "the stored content" if error.stored else "the content"
            seen += (
                f": {whose} meets the conditions of more than one of its "
                f"states ({names})"
            )
        reasons.append(
            f"The workflow {flow.urn} (revision {flow.revision}) saw {seen}."
        )
    return tuple(reasons)


def authorize(
    request,
    type_iri,
    workflow_policy,
    transition_data,
    rbac_context,
    data,
    narrow=(),
    *,
    tried=(),
    findings: FlowFindings | None = None,
    superuser=False,
    prior=None,
    readable=None,
):
    """Raise unless the user may make `transition_data`'s transition in
    `rbac_context` (``None``: the resource is in no context), under the
    type-bound `workflow_policy` or, through a grant naming one, under one
    of the writer's flows (`authz.checking_flows` in force). The refusal's
    reasons name the flows `tried` (`flows_tried_reasons`).

    Unless the user is a `superuser`, the transition must also meet
    `workflow_policy`'s requirements over the content to be stored, `data`
    (#73, ``WorkflowPolicy.unmet_requirements``): allowed with some unmet,
    it is a `WorkflowRequirementUnmetError` (400) of one entry
    (`policy_unmet_entry`, with the update's `prior` and `readable`).
    Refused while `findings` (`authz.finding_flows` in force) holds flows
    that authorized their transition but whose requirements are unmet, it
    is that 400 too, one entry per such flow, by URN (`flow_unmet_entry`),
    then the type-bound policy's when its own are unmet; not when a
    `narrow` check refuses the write, whether the grants allowed it (a
    narrow check refused, so the findings are not why) or not (a writer a
    narrow check refuses is not authorized, and learns nothing of the
    requirements; the narrow checks are asked alone for the transition,
    `_findings_are_why`): the refusal is then as before.
    ``findings.invalid`` is not read: where a type-bound policy applies, a
    writer it does not authorize already gets its 400, whose reasons name
    the flows tried, and a write invalid under the type-bound policy itself
    was refused before any writer is authorized."""
    transition = transition_data.transition

    def own_unmet():
        if superuser:
            return ()
        return workflow_policy.unmet_requirements(transition, data)

    def own_entries(unmet):
        if not unmet:
            return []
        return [
            policy_unmet_entry(
                request,
                workflow_policy,
                transition,
                unmet,
                prior=prior,
                readable=readable,
            )
        ]

    if allowed(request, type_iri, rbac_context, transition, data, narrow):
        unmet = own_unmet()
        if unmet:
            raise requirement_unmet_error(own_entries(unmet))
        return
    if (
        findings is not None
        and findings.unmet
        and _findings_are_why(request, type_iri, rbac_context, transition, data, narrow)
    ):
        raise requirement_unmet_error(
            [
                flow_unmet_entry(
                    request, flow, name, unmet, prior=prior, readable=readable
                )
                for flow, name, unmet in sorted(
                    findings.unmet.values(), key=lambda found: found[0].urn
                )
            ]
            + own_entries(own_unmet())
        )
    raise WorkflowTransitionError(
        workflow_policy.reference,
        transition_data.prior_state,
        transition_data.proposed_state,
        message="The user isn't authorized to perform this state transition on this resource.",
        reasons=refusal_reasons(request, type_iri, rbac_context, transition, data)
        + flows_tried_reasons(request, tried),
    )


def authorize_without_policy(
    request,
    type_iri,
    rbac_context,
    data,
    narrow=(),
    *,
    tried=(),
    findings: FlowFindings | None = None,
    prior=None,
    readable=None,
):
    """Where no workflow policy applies there is no transition: a grant
    conditioned on ``scrud_workflow`` allows nothing there (it is asked
    with no transition, ``None``), unless it names one of the writer's
    flows (#70, `authz.checking_flows` in force), under which the write's
    transition is one it grants and, with `findings` in force
    (`authz.finding_flows`), whose requirements the content meets (#73);
    and the write is refused (`NoWorkflowPolicyDenied`, 403) when such a
    grant is the reason it would otherwise be allowed, its reasons naming
    the flows `tried` (`flows_tried_reasons`). Where the user holds no grant
    at all, or an unconditional or CEL one, the object and post-save checks
    decide.

    Refused while `findings` holds flows that authorized the transition but
    whose requirements are unmet, it is a `WorkflowRequirementUnmetError`
    (400) instead, one entry per such flow, by URN (`flow_unmet_entry`,
    with the update's `prior` and `readable`). Else, refused while
    `findings` holds flows under which the write is no valid transition
    though a grant lets the writer act from the prior state
    (``findings.invalid``), it is a `WorkflowTransitionError` (400) whose
    reasons name those flows, by URN (`flows_tried_reasons`, naming the
    states of content in several), or, for an update whose stored resource
    the writer may not read (`readable`), a
    `HiddenWorkflowTransitionError`. Neither is given when a `narrow` check
    refuses the write (`_findings_are_why`): the refusal is then as before.
    The narrow checks are asked alone, for the transition when
    requirements are unmet (ruling R11), and as the write's request check
    asks them when the write is only no valid transition (no
    transition-level grant could allow it there)."""
    if allowed(request, type_iri, rbac_context, None, data, narrow):
        return
    if (
        findings is not None
        and (findings.unmet or findings.invalid)
        and _findings_are_why(
            request,
            type_iri,
            rbac_context,
            None,
            data,
            narrow,
            transition_check=bool(findings.unmet),
        )
    ):
        if findings.unmet:
            raise requirement_unmet_error(
                [
                    flow_unmet_entry(
                        request,
                        flow,
                        transition,
                        unmet,
                        prior=prior,
                        readable=readable,
                    )
                    for flow, transition, unmet in sorted(
                        findings.unmet.values(), key=lambda found: found[0].urn
                    )
                ]
            )
        if prior is not None and readable is not None and not readable():
            raise HiddenWorkflowTransitionError()
        raise WorkflowTransitionError(
            None,
            None,
            None,
            message=(
                "The write is no valid transition under the workflow flows "
                "that let the user act here."
            ),
            reasons=flows_tried_reasons(
                request,
                [
                    (flow, None)
                    for flow in sorted(
                        findings.invalid.values(), key=lambda flow: flow.urn
                    )
                ],
                findings.errors,
            ),
        )
    if not allowed(
        request,
        type_iri,
        rbac_context,
        data=data,
        narrow=narrow,
        transition_check=False,
    ):
        return
    raise NoWorkflowPolicyDenied(
        reasons=refusal_reasons(request, type_iri, rbac_context, None, data)
        + flows_tried_reasons(request, tried)
    )


def _findings_are_why(
    request, type_iri, rbac_context, transition, data, narrow, *, transition_check=True
) -> bool:
    """Whether the flows' findings (#73: unmet requirements, no valid
    transition) are why `allowed` refused the write for `transition`, so
    that its 400 may tell them: with no `narrow` check, always (the grants
    refused); else only when the grants alone refused and every narrow
    check allows (`_narrow_allows`, with `transition_check`). When the
    grants allowed, a narrow check refused, so the findings are not why
    (ruling R5); a writer a narrow check refuses is not authorized, and
    authorization comes first, so they learn nothing of a flow's
    requirements or states. Otherwise the refusal is as it was before."""
    if not narrow:
        return True
    if allowed(request, type_iri, rbac_context, transition, data):
        return False
    return _narrow_allows(
        request,
        type_iri,
        rbac_context,
        transition,
        data,
        narrow,
        transition_check=transition_check,
    )


def _narrow_allows(
    request, type_iri, rbac_context, transition, data, narrow, *, transition_check=True
) -> bool:
    """Whether each `narrow` check ``(request, body, context) -> bool``
    allows the request's action on `type_iri` in `rbac_context`, asked
    alone (the policy unasked) as `allowed` asks it (`allowed_on`): for
    `transition` (`_checking_transition`; without `transition_check`, as
    the write's request and post-save checks ask, `_checking_write`), the
    write's facts (`the_writes_checks`), the question (`asking_workflow`),
    every context read (`_reading_every_context`), the body as sent, a
    ``dict`` (`plain_body`); and with no findings in force
    (`authz._not_finding_flows`): a narrow check asking the grants again
    (DRF's ``IsAuthorized``) gets the flows' answer without their
    requirements, not a refusal by the findings being decided on."""
    permission = Permission(access.action_iri_for(request.method), type_iri)
    body = plain_body(data)
    checking = (
        _checking_transition(transition) if transition_check else _checking_write()
    )
    with (
        checking,
        the_writes_checks(request),
        asking_workflow(request, permission, rbac_context),
        _reading_every_context(),
        _not_finding_flows(),
    ):
        return all(check(request, body, rbac_context) for check in narrow)


def allowed(
    request,
    type_iri,
    rbac_context,
    transition=None,
    data=None,
    narrow=(),
    transition_check=True,
):
    """Whether the request's action on `type_iri` is allowed in
    `rbac_context` (``None``: no context, superusers only, as scoped-rbac's
    object checks) for `transition`: the ``scrud_workflow`` operator, and
    each `narrow` check, reads it as `current_transition` (set only while
    this check asks), and every operator reads the body `data` as sent, a
    ``dict`` (`plain_body`); a CEL condition reads it with `rbac_context` as
    its ``rbac_context`` (`condition_resource`), as scoped-rbac's request
    check reads each value of a list. A ``scrud_workflow`` condition's
    ``when`` reads the operation's facts for this question
    (`asking_workflow`, which `allowed_on` sets). Without
    `transition_check`, on the body alone, as the write's request and
    post-save checks ask it (``scrud_workflow`` allows there, ``when``
    unasked)."""
    permission = Permission(access.action_iri_for(request.method), type_iri)
    body = plain_body(data)
    if not transition_check:
        with _checking_write(), the_writes_checks(request):
            return allowed_on(request, permission, rbac_context, body, narrow)
    with _checking_transition(transition), the_writes_checks(request):
        return allowed_on(request, permission, rbac_context, body, narrow)


def refusal_reasons(
    request, type_iri, rbac_context, transition=None, data=None
) -> tuple[str, ...]:
    """Why `allowed` refused the request's action on `type_iri` in
    `rbac_context` for `transition`: the messages of the requester's
    conditions there that did not allow it (``access.refusal_reasons``),
    each evaluated as `allowed` evaluated it (the transition asked, the
    write's facts, the question in force for a ``when``, `asking_workflow`;
    the body as it is in that context), in order and each once. Computed
    at once, on the refusal's path only (ledger ruling R3): a deferred
    computation would no longer see the transition or the question. None
    without a context (a superuser's alone, whom no condition refuses), and
    none when the policy allowed it (a narrow check of `allowed_on`
    refused: no condition of the requester's did, and one that did not
    allow in another grant is unrelated)."""
    if rbac_context is None:
        return ()
    permission = Permission(access.action_iri_for(request.method), type_iri)
    resource = condition_resource(plain_body(data), rbac_context, every=True)
    with (
        _checking_transition(transition),
        the_writes_checks(request),
        asking_workflow(request, permission, rbac_context),
    ):
        if access.policy_for(request).should_allow(
            permission, rbac_context, resource=resource
        ):
            return ()
        return access.refusal_reasons(request, permission, [rbac_context], resource)


def allowed_on(request, permission, rbac_context, body, narrow=()):
    """`allowed`'s decision for `body` in `rbac_context`: the policy's,
    narrowed by each `narrow` check ``(request, body, context) -> bool``.
    Both are asked with the question in force (`asking_workflow`): `request`,
    `permission` and `rbac_context`, which a ``scrud_workflow`` condition's
    ``when`` reads the operation's facts for."""
    with asking_workflow(request, permission, rbac_context):
        if rbac_context is None:
            return access.may_act_on(request, permission, body, [])
        # A CEL condition reads the body as it is in `rbac_context`, with
        # that context as its rbac_context (condition_resource with
        # every=True), whether the write keeps the resource there, moves it
        # in, or moves it out; an operator gets the body as sent.
        if not access.policy_for(request).should_allow(
            permission,
            rbac_context,
            resource=condition_resource(body, rbac_context, every=True),
        ):
            return False
        # The narrow checks may refuse what the policy allows, never allow
        # what it refuses: here `body` is the request body, which the writer
        # chose. Grants they ask read it as the policy did just above.
        with _reading_every_context():
            return all(check(request, body, rbac_context) for check in narrow)
