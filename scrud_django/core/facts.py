"""The operation's facts, which every grant condition reads (#60, spec
``2026-12-06-requester-grant-conditions-design``, Part 2 §1), through
scoped-rbac's ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook: `request_fields`.

========================  ==================================================
``requester``             scoped-rbac's: ``{"iri": ...}``, or ``null``.
``action``                The permission's action IRI (``http.PUT``, ...).
``stored``                The content before the operation, as it is in the
                          context evaluated; ``null`` for a create, a move
                          into the context, a list's request check, or a
                          check made before the resource is looked up.
``proposed``              What the operation writes, as it is in the context
                          evaluated; ``null`` for a read, a list, a delete.
``prior_states``          The states of the context's workflow policy
                          ``stored`` is in; ``[]`` with no ``stored`` or no
                          policy.
``transition``            The transition the workflow check is authorizing
                          (`scrud_django.core.authz.current_transition`).
========================  ==================================================

The facts describe the operation, not the check. A write (a POST or PUT)
records them on its request before its first check (`record_write`): its
body, then the stored content once the row is looked up. Every check of
that write, the post-save check included, reads the same facts, so
``stored.owner == requester.iri`` on ``http.PUT`` lets an owner hand the
resource over. A front end clears them when the request's write ends,
however it ends (`write_scope`), after its error answer is built. A read or
a delete records nothing: ``stored`` is the resource being checked.

The hook's fields win over the resource's and the body's, so a body cannot
set a fact (scoped-rbac's `RequestFieldsResource`).
"""

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from scoped_rbac import access
from scoped_rbac.rbac_contexts import SOME_CONTEXT

from scrud_django.core.authz import current_transition, in_context, with_context
from scrud_django.core.decisions import snapshot_content
from scrud_django.mixins.resource_mixin import rbac_contexts_of

#: The names of the facts. They are reserved: a fact wins over a content
#: field of the same name.
RESERVED_NAMES: frozenset[str] = frozenset(
    {"requester", "action", "stored", "proposed", "prior_states", "transition"}
)

#: The actions whose resource may be a request body (a request check reads
#: the body): a write's.
_BODY_ACTIONS = frozenset({"http.POST", "http.PUT", "http.PATCH"})

# The attribute of the underlying request (`_underlying`) holding its
# `_Record`, which the request's shallow copies (``as_get``, an OPTIONS's
# per-method copies, `ModelWorkflow.write`'s) share once it exists.
_RECORD_ATTR = "_scrud_write_facts"

# The attribute of the underlying request caching whether the policy that
# request's checks use mentions ``prior_states``: ``(policy, bool)``.
_PRIOR_STATES_ATTR = "_scrud_reads_prior_states"


@dataclass(frozen=True)
class WriteFacts:
    """What a write (a POST or PUT) records for its checks: `stored`, the
    content before the write (``None`` for a create, or before the lookup),
    and `proposed`, the body it writes, each a snapshot
    (`scrud_django.core.decisions.snapshot_content`) that later changes do
    not reach. `action` is the write's action IRI (``http.POST``,
    ``http.PUT``): only the checks of that action read the record.
    `stored_contexts` are the contexts the stored resource is in, when
    `stored` does not tell them (an own model's, from its ``contexts_for``);
    ``None``: its ``rbac_context`` (`rbac_contexts_of`)."""

    stored: Mapping | None = None
    proposed: Mapping | None = None
    action: str | None = None
    stored_contexts: tuple[str, ...] | None = None

    def stored_in(self) -> list[str]:
        """The contexts `stored` is in."""
        if self.stored_contexts is not None:
            return list(self.stored_contexts)
        return rbac_contexts_of(self.stored)


class _Record:
    """The mutable holder of a request's `WriteFacts`, shared by the
    request's shallow copies, and how many `write_scope` blocks hold it."""

    __slots__ = ("facts", "depth")

    def __init__(self):
        self.facts: WriteFacts | None = None
        self.depth = 0


def _underlying(request):
    """The ``HttpRequest`` `request` wraps (a DRF ``Request``'s), or
    `request` itself (ledger ruling R2)."""
    return getattr(request, "_request", request)


def _record_of(request, *, create: bool) -> _Record | None:
    holder = _underlying(request)
    record = getattr(holder, _RECORD_ATTR, None)
    if record is None and create:
        record = _Record()
        setattr(holder, _RECORD_ATTR, record)
    return record


def record_write(
    request,
    *,
    proposed: Mapping | None = None,
    stored: Mapping | None = None,
    stored_contexts: Sequence[str] | None = None,
) -> None:
    """Record on `request` the facts of its write (its method's action):
    `proposed`, the body it writes, and `stored`, the content before it (in
    `stored_contexts`, when its ``rbac_context`` does not tell them). It
    can be called again: each call updates the fields it is given (not
    ``None``; `stored_contexts` goes with `stored`), and keeps the others,
    unless the record was of another action, which it replaces."""
    record = _record_of(request, create=True)
    action = access.action_iri_for(request.method)
    current = record.facts
    if current is None or current.action != action:
        current = WriteFacts(action=action)
    if stored is not None:
        current = WriteFacts(
            stored=snapshot_content(stored),
            proposed=current.proposed,
            action=action,
            stored_contexts=(
                None if stored_contexts is None else tuple(stored_contexts)
            ),
        )
    if proposed is not None:
        current = WriteFacts(
            stored=current.stored,
            proposed=snapshot_content(proposed),
            action=action,
            stored_contexts=current.stored_contexts,
        )
    record.facts = current


def recorded_write(request) -> WriteFacts | None:
    """The facts `record_write` recorded on `request` (or the request it
    wraps, or one it is a copy of), ``None`` when none are."""
    record = _record_of(request, create=False)
    return None if record is None else record.facts


def clear_write(request) -> None:
    """Forget the facts recorded on `request` (`recorded_write` is then
    ``None``), for its copies too."""
    record = _record_of(request, create=False)
    if record is not None:
        record.facts = None


@contextmanager
def write_scope(request) -> Iterator[None]:
    """The block in which `request`'s write is handled: the facts it
    records are cleared (`clear_write`) when the outermost such block on the
    request ends, however it ends. A front end wraps a request's whole
    handling in it, its error answer included (which may evaluate the
    conditions again, for their reasons); the core's write functions wrap
    themselves too, for a caller with no front end. Copies of `request`
    made inside the block share its record."""
    record = _record_of(request, create=True)
    record.depth += 1
    try:
        yield
    finally:
        record.depth -= 1
        if record.depth <= 0:
            record.depth = 0
            record.facts = None


def _is_context_name(context) -> bool:
    """Whether `context` names one context (ledger ruling R1): a ``str``
    other than ``SOME_CONTEXT``; not a placeholder for a value that is not
    one."""
    return type(context) is str and context != SOME_CONTEXT


def _content(resource):
    """What a condition reads of `resource`: its ``to_cel()``, the mapping
    itself, or ``None``."""
    if hasattr(resource, "to_cel"):
        return resource.to_cel()
    if isinstance(resource, Mapping):
        return resource
    return None


def _may_carry_a_body(request) -> bool:
    """Whether `request` may have a body a request check reads: a POST, PUT
    or PATCH, not scrudful's body-less copy of an OPTIONS."""
    return request.method in ("POST", "PUT", "PATCH") and not access.checks_allow(
        request
    )


def _stored_and_proposed(request, permission, context, resource):
    """``(stored, proposed)`` as a condition of `permission` in `context`
    reads them (see the module): from the record of the write of
    `permission`'s action, else from `resource`."""
    named = _is_context_name(context)
    facts = recorded_write(request)
    if facts is not None and facts.action == permission.action:
        stored, proposed = facts.stored, facts.proposed
        if not named:
            return stored, proposed
        if stored is not None:
            # A move into the context has nothing stored there.
            if context in facts.stored_in():
                stored = with_context(stored, context)
            else:
                stored = None
        if proposed is not None:
            proposed = with_context(proposed, context)
        return stored, proposed
    content = _content(resource)
    if permission.action == "http.POST":
        # A create: what is checked is what it writes.
        return None, (with_context(content, context) if named else content)
    if permission.action in _BODY_ACTIONS and _may_carry_a_body(request):
        # An unrecorded write (a route scrud does not serve, scoped-rbac's
        # own): its resource may be the body, which must not become
        # `stored`. Neither is known.
        return None, None
    return (in_context(content, context) if named else content), None


def _reads_prior_states(request) -> bool:
    """Whether the policy `request`'s checks use mentions ``prior_states``,
    read once per request (and policy)."""
    current = access.policy_for(request)
    holder = _underlying(request)
    cached = getattr(holder, _PRIOR_STATES_ATTR, None)
    if cached is not None and cached[0] is current:
        return cached[1]
    reads = "prior_states" in json.dumps(current.to_json())
    try:
        setattr(holder, _PRIOR_STATES_ATTR, (current, reads))
    except AttributeError:
        pass
    return reads


def _prior_states(request, permission, context, stored) -> list[str]:
    """The states of the workflow policy of `permission`'s type in
    `context` that `stored` is in; ``[]`` with no `stored`, no policy, no
    context named (ledger ruling R1), or a policy text of the requester's
    that never mentions ``prior_states``."""
    if stored is None or not _is_context_name(context):
        return []
    if not _reads_prior_states(request):
        return []
    # Imported here: scrud_django.workflow imports the models.
    from scrud_django.workflow import workflow_policy_for

    workflow_policy = workflow_policy_for(permission.resource_type, context)
    if workflow_policy is None:
        return []
    return workflow_policy.matching_states(stored, workflow_policy.state_expressions)


def request_fields(request, *, permission, context, resource) -> dict:
    """scrud's ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook: scoped-rbac's
    ``default_request_fields`` (``requester``) and the operation's facts
    (see the module). An application's hook that extends it calls it and
    sets ``extends = True`` on itself, which the check
    ``scrud_django.W014`` looks for."""
    fields = dict(
        access.default_request_fields(
            request, permission=permission, context=context, resource=resource
        )
    )
    stored, proposed = _stored_and_proposed(request, permission, context, resource)
    fields["action"] = permission.action
    fields["stored"] = stored
    fields["proposed"] = proposed
    fields["prior_states"] = _prior_states(request, permission, context, stored)
    fields["transition"] = current_transition()
    return fields


request_fields.extends = True
