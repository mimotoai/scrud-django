"""The operation's facts, which every grant condition reads (#60, spec
``2026-12-06-requester-grant-conditions-design``, Part 2 §1), through
scoped-rbac's ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook: `request_fields`.
Every install has it: scrud makes it scoped-rbac's default when the app is
ready (`scrud_django.apps.install_request_fields_default`), so a project
that leaves the setting out gets it, and a configured hook that is neither
it nor one declaring ``extends = True`` (trusted to call it) is the
configuration Error ``scrud_django.E020``. A ``scrud_workflow`` ``when``
reads `request_fields`' facts over the configured hook's fields
(``core.authz._when_allows``), whatever the configuration.

========================  ==================================================
``requester``             scoped-rbac's: ``{"iri": ...}``, or ``null``.
``action``                The permission's action IRI (``http.PUT``, ...).
``stored``                The content before the operation, as it is in the
                          context evaluated; ``null`` for a create, a move
                          into the context, or a list's request check;
                          `UNKNOWN` in an item's request check before the
                          lookup (`before_the_lookup`). A stored row of an
                          app's own model reads as its workflow's state
                          (``state_of``) where a workflow governs it, else
                          as a plain condition reads it (`_content`), never
                          ``null``.
``proposed``              What the operation writes, as it is in the context
                          evaluated; ``null`` for a read, a list, a delete;
                          `UNKNOWN` while asking a move (`asking_move`).
``prior_states``          The states of the context's workflow policy
                          ``stored`` is in; ``[]`` with no ``stored`` or no
                          policy; `UNKNOWN` where ``stored`` is. In the
                          ``when`` of a ``scrud_workflow`` grant naming a
                          flow (#70), that flow's states.
``transition``            The transition the workflow check is authorizing
                          (`scrud_django.core.authz.current_transition`);
                          in such a ``when``, the flow's.
========================  ==================================================

The facts describe the operation, not the check. A write (a POST or PUT)
records them on its request before its first check (`record_write`): its
body, then the stored content once the row is looked up, with the types and
the item it writes. A front end clears them when the request's write ends,
however it ends (`write_scope`), after its error answer is built.

A check of ``http.GET`` or ``http.HEAD`` is of a stored resource by
nature: whatever the request's method and marks, it reads the resource as a
read does (``stored`` it, ``proposed`` null). Only a check scrud marks as
reading content that is not stored (`reading_unstored`: a draft of the
studio's live preview, from its body) reads null facts.

Any other check's facts are decided by the innermost mark on its request's
record (bound to the request and its copies, never to the process, so that
another request's write is never masked):

- `the_writes_checks`, the write's own checks (every check run under
  ``core.workflow.authorizing_write``: the request, object and post-save
  checks, DRF's ``write_checks``, ninja's ``covering``; the workflow check;
  the reasons of a refusal): the record, when the check asks the write's
  action, on one of its types, of its item (`WriteFacts.covers`). Every
  check of the write reads the same facts, so ``stored.owner ==
  requester.iri`` on ``http.PUT`` lets an owner hand the resource over.
- `reading_stored`, a check of a stored resource (whether it is readable,
  with the request's action, as DRF's object checks ask it; the controls a
  page offers; a push's check of its source branch): that
  resource as a read reads it, ``stored`` it and ``proposed`` null; a
  POST's as a create of it, ``stored`` null and ``proposed`` it.
- `writing_stored`, the object check of a write of a stored resource (a
  PUT or PATCH of DRF's ``GenericViewMixin``, an app's own model): a check
  of the write's action on its type and item reads that resource as
  ``stored`` and the body as sent as ``proposed``; any other check of a
  write action null facts.
- `checking_operation`, a check of an operation scrud makes on the
  request's behalf (a push's write of each item): a check of that
  operation's action on its type reads its facts; any other, null facts.
- `asking_move`, a check of whether a PUT of a stored resource would be
  allowed, with no body (what a user may do to it now, #61): a check of
  ``http.PUT`` on its type and item reads ``stored`` it and ``proposed``
  `UNKNOWN`; any other, null facts.

Each mark that gives a write's facts (these three, `after_the_lookup` and
the write's record) gives them only to the checks of its own action, type
and item (`WriteFacts.covers`): a check an app makes of another type during
the write (a permission class's) reads null facts, as outside any block.

An item route's request check that defers what it cannot decide
(`before_the_lookup`: inside ``core.requirements.checking_item_request``,
and DRF's ``ItemRequestDefers``) runs before the item is looked up: it
reads ``stored`` and ``prior_states`` as `UNKNOWN`, a value CEL cannot read,
so a condition reading either is undetermined there (an evaluation error)
and deferred to the object, workflow and post-save checks, which know them.
A condition that does not read them decides as anywhere else (``x ||
stored.y`` with a true ``x`` allows; ``false && stored.y`` denies). Its
other facts are as the marks below give them.

An app's own model's item routes (``ModelWorkflow.covered``) run on
scoped-rbac's blocks, whose request check never defers: they ask it before
the lookup first (``core.requirements.decided_before_the_lookup``), and
what it cannot decide is asked again, with the blocks' own request and
object checks, on the row the route names (`after_the_lookup`: ``stored``
the row, ``proposed`` a PUT's body). ``ModelWorkflow.write`` and
``.delete`` leave it to their object check on the row as locked.

Any other check of ``http.POST``, ``http.PUT`` or ``http.PATCH`` (or of
another action), during a request that may carry a body (a POST, PUT or
PATCH), reads ``stored`` and ``proposed`` null, failing closed: its
resource may be the body (an app's hook, ``check_publisher``, a check of
the write whose record does not cover it). During a body-less request (a
GET, HEAD, DELETE, OPTIONS), whose resources come from the store, it reads
the resource as a read does.

The hook's fields win over the resource's and the body's, so a body cannot
set a fact (scoped-rbac's `RequestFieldsResource`).

Cost: ``prior_states`` matches ``stored`` against a workflow policy's
state expressions, for each check that reads facts (each row of a
conditional list). It is computed whenever the text of the requester's
policy (every grant of every role they hold, read once per request,
`_reads_prior_states`) mentions ``prior_states`` anywhere, not only for the
conditions that read it: a requester holding one grant that reads it pays
for it in every check of the request. Each ``(type, context)``'s workflow
policy is looked up once per request (`_workflow_policy`).
"""

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace

from scoped_rbac import access
from scoped_rbac.rbac_contexts import SOME_CONTEXT

from scrud_django.core import refusals
from scrud_django.core.authz import (
    asked_flow,
    current_transition,
    in_context,
    with_context,
)
from scrud_django.core.decisions import snapshot_content
from scrud_django.mixins.resource_mixin import rbac_contexts_of

#: The names of the facts. They are reserved: a fact wins over a content
#: field of the same name.
RESERVED_NAMES: frozenset[str] = frozenset(
    {"requester", "action", "stored", "proposed", "prior_states", "transition"}
)

# The attribute of the underlying request (`_underlying`) holding its
# `_Record`, which the request's shallow copies (``as_get``, an OPTIONS's
# per-method copies, `ModelWorkflow.write`'s) share once it exists.
_RECORD_ATTR = "_scrud_write_facts"

# The attribute of the underlying request caching whether the policy that
# request's checks use mentions ``prior_states``: ``(policy, bool)``.
_PRIOR_STATES_ATTR = "_scrud_reads_prior_states"

# The attribute of the underlying request caching the workflow policy of
# each ``(type IRI, context)`` its ``prior_states`` read: a ``dict``.
_WORKFLOW_POLICIES_ATTR = "_scrud_workflow_policies"

# The marks of `the_writes_checks` and `reading_stored` on a request's
# record (`_Record.marks`); `checking_operation`'s and `asking_move`'s marks
# are their `WriteFacts`.
_THE_WRITES = "the write's checks"
_STORED = "a stored resource"
_UNSTORED = "content that is not stored"
_BEFORE_LOOKUP = "an item's request check, before the lookup"


class _Unknown:
    """The type of `UNKNOWN`."""

    __slots__ = ()

    def __repr__(self):
        return "UNKNOWN"

    def __reduce__(self):
        return "UNKNOWN"


#: What ``stored`` and ``prior_states`` are in an item's request check made
#: before the lookup (`before_the_lookup`): not a CEL value, so a condition
#: reading either is an evaluation error there (undetermined), while one
#: that does not read them is evaluated as usual. A field the hook leaves
#: out would not do: the resource's own field of that name (a body's) would
#: show through.
UNKNOWN = _Unknown()

#: The actions whose checks are of stored resources (`_stored_and_proposed`).
_READ_ACTIONS = frozenset({"http.GET", "http.HEAD"})


@dataclass(frozen=True)
class WriteFacts:
    """What a write (a POST or PUT) records for its checks: `stored`, the
    content before the write (``None`` for a create, or before the lookup),
    and `proposed`, the body it writes, each a snapshot
    (`scrud_django.core.decisions.snapshot_content`) that later changes do
    not reach; `proposed` is `UNKNOWN` while asking a move with no body
    (`asking_move`). `action` is the write's action IRI (``http.POST``,
    ``http.PUT``): only the checks of that action read the record.
    `stored_contexts` are the contexts the stored resource is in, when
    `stored` does not tell them (an own model's, from its ``contexts_for``);
    ``None``: its ``rbac_context`` (`rbac_contexts_of`). `type_iris` are the
    types the write's checks name (its type's IRI, and the view's when it
    names another); empty: not told, any type. `pk` is the item an item
    write writes, ``None`` for a create or before the lookup."""

    stored: Mapping | None = None
    proposed: Mapping | None = None
    action: str | None = None
    stored_contexts: tuple[str, ...] | None = None
    type_iris: frozenset[str] = frozenset()
    pk: object = None

    def stored_in(self) -> list[str]:
        """The contexts `stored` is in."""
        if self.stored_contexts is not None:
            return list(self.stored_contexts)
        return rbac_contexts_of(self.stored)

    def covers(self, permission, resource) -> bool:
        """Whether a check of `permission` on `resource` is one of this
        write's: the write's action, on one of its types, and, for an item
        write, on its item. `resource` tells its item when it is, or wraps
        (an operator's ``instance``), a model instance: one of another pk is
        another item. A resource that tells none (a resource's content) is
        taken as the write's: asked only of the checks the write's own
        checks make (`the_writes_checks`)."""
        if permission.action != self.action:
            return False
        if self.type_iris and permission.resource_type not in self.type_iris:
            return False
        if self.pk is None:
            return True
        pk = _pk_of(resource)
        return pk is None or pk == self.pk


def _pk_of(resource):
    """The pk of the model instance `resource` is or wraps, else ``None``."""
    instance = getattr(resource, "instance", resource)
    if getattr(instance, "_meta", None) is None:
        return None
    return getattr(instance, "pk", None)


class _Record:
    """The mutable holder of a request's `WriteFacts`, shared by the
    request's shallow copies; how many `write_scope` blocks hold it; and
    the marks of the blocks its checks run in, innermost last."""

    __slots__ = ("facts", "depth", "marks")

    def __init__(self):
        self.facts: WriteFacts | None = None
        self.depth = 0
        self.marks: list = []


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
    type_iris: Iterable[str | None] = (),
    pk=None,
) -> None:
    """Record on `request` the facts of its write (its method's action):
    `proposed`, the body it writes, and `stored`, the content before it (in
    `stored_contexts`, when its ``rbac_context`` does not tell them), of
    the item `pk`; `type_iris`, the types its checks name (a value that is
    not a ``str`` is skipped). It can be called again: each call updates
    the fields it is given (not ``None``; `stored_contexts` goes with
    `stored`), adds `type_iris` to the types, and keeps the others, unless
    the record was of another action, which it replaces."""
    record = _record_of(request, create=True)
    action = access.action_iri_for(request.method)
    current = record.facts
    if current is None or current.action != action:
        current = WriteFacts(action=action)
    types = frozenset(t for t in type_iris if type(t) is str)
    if types:
        current = replace(current, type_iris=current.type_iris | types)
    if pk is not None:
        current = replace(current, pk=pk)
    if stored is not None:
        current = replace(
            current,
            stored=snapshot_content(stored),
            stored_contexts=(
                None if stored_contexts is None else tuple(stored_contexts)
            ),
        )
    if proposed is not None:
        current = replace(current, proposed=snapshot_content(proposed))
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
def _marked(request, mark) -> Iterator[None]:
    """`mark` is the innermost mark of `request`'s record (and its copies')
    while the block runs; removed when it ends, however it ends. A refusal
    leaving the block has its reasons read first (`refusals.resolve`): its
    conditions evaluated again with the facts the check that refused read,
    which no longer hold once the mark is removed."""
    marks = _record_of(request, create=True).marks
    marks.append(mark)
    try:
        yield
    except Exception as exc:
        refusals.resolve(exc, request)
        raise
    finally:
        marks.pop()


def the_writes_checks(request):
    """The block in which the checks of `request`'s write run: a check of
    the write's action on its types and item (`WriteFacts.covers`) reads its
    record. ``core.workflow.authorizing_write`` opens it."""
    return _marked(request, _THE_WRITES)


def reading_stored(request):
    """The block in which `request`'s checks are of stored resources (or of
    what the request would be allowed on them): each reads the resource it
    checks as a read does (a POST's as a create of it), not the write's
    record."""
    return _marked(request, _STORED)


class _StoredWrite:
    """The mark of `writing_stored`: the write's facts (its action, type and
    item, and `proposed`, what it writes), which tell the checks that are
    its own (`WriteFacts.covers`)."""

    __slots__ = ("facts",)

    def __init__(self, facts: WriteFacts):
        self.facts = facts


def writing_stored(request, *, proposed: Mapping | None, type_iri: str, pk=None):
    """The block in which `request`'s write of a stored resource it checks
    (a PUT's or PATCH's object check of an app's own model on DRF,
    ``GenericViewMixin``) runs. A check of the write's own (its action, on
    `type_iri`, of the item `pk` or of a resource that tells no item:
    `WriteFacts.covers`) reads the resource it checks as ``stored`` (as
    `reading_stored`) and `proposed`, the body as sent, as ``proposed``,
    each as it is in the context evaluated. Any other check of a write
    action (another type's, an app's own permission class's) reads null
    facts, as outside any block; a ``http.GET`` or ``http.HEAD`` check
    reads its resource as ``stored``, as everywhere."""
    return _marked(
        request,
        _StoredWrite(
            WriteFacts(
                proposed=None if proposed is None else snapshot_content(proposed),
                action=access.action_iri_for(request.method),
                type_iris=frozenset({type_iri}),
                pk=pk,
            )
        ),
    )


def reading_unstored(request):
    """The block in which `request`'s checks are of content that is not
    stored (a draft from its body): each reads ``stored`` and ``proposed``
    null, whatever it asks (a GET's included) and whatever mark a block
    inside it sets, failing closed: the content must not become
    ``stored``."""
    return _marked(request, _UNSTORED)


def checking_operation(
    request,
    *,
    stored: Mapping | None,
    proposed: Mapping | None,
    action: str,
    type_iri: str,
    stored_contexts: Sequence[str] | None = None,
):
    """The block in which `request`'s checks are of an operation scrud makes
    on its behalf (a push's write of an item): a check of the operation's
    `action` on `type_iri` reads `stored`, the content before it (``None``
    for a create; in `stored_contexts`, when its ``rbac_context`` does not
    tell them), and `proposed`, what it writes (``None`` for a delete), as
    a write's checks read its record. Any other check reads null facts
    (a ``http.GET`` or ``http.HEAD`` check, its resource as ``stored``)."""
    facts = WriteFacts(
        stored=None if stored is None else snapshot_content(stored),
        proposed=None if proposed is None else snapshot_content(proposed),
        action=action,
        stored_contexts=None if stored_contexts is None else tuple(stored_contexts),
        type_iris=frozenset({type_iri}),
    )
    return _marked(request, facts)


def asking_move(
    request,
    *,
    stored: Mapping,
    type_iri: str,
    pk=None,
    stored_contexts: Sequence[str] | None = None,
):
    """The block in which `request`'s checks ask whether a PUT of the stored
    resource (`stored`, of `type_iri`, the item `pk`; in `stored_contexts`,
    when its ``rbac_context`` does not tell them) would be allowed, with no
    body: what a user may do to it now (#61). A check of ``http.PUT`` on
    `type_iri` of that item (`WriteFacts.covers`) reads `stored` as
    ``stored``, as it is in the context evaluated, and ``proposed`` as
    `UNKNOWN`, so a condition reading what the PUT would write is an
    evaluation error (undetermined). Any other check of a write action reads
    null facts; a ``http.GET`` or ``http.HEAD`` check its resource as
    ``stored``.

    `request` is ``scrud_django.core.moves``' asking request, never a live
    one: method PUT, the user asked about (with ``grants_only``, a
    superuser's copy that is no superuser), host and scheme those of the
    live request it was given ``like``; no session, headers, body, auth or
    ``resolver_match``. The type's hooks and the ``USER_IRI`` and
    ``REQUEST_FIELDS`` hooks receive it; a ``REQUEST_FIELDS`` hook failing
    on it makes a ``when`` undetermined while asking
    (`scrud_django.core.authz._when_result`)."""
    facts = WriteFacts(
        stored=snapshot_content(stored),
        proposed=UNKNOWN,
        action="http.PUT",
        stored_contexts=None if stored_contexts is None else tuple(stored_contexts),
        type_iris=frozenset({type_iri}),
        pk=pk,
    )
    return _marked(request, facts)


def before_the_lookup(request):
    """The block in which an item route's request check of `request` runs
    before the item is looked up, deferring what it cannot decide
    (``core.requirements.GrantsLeaf.has_permission`` inside
    ``checking_item_request``, DRF's ``ItemRequestDefers``): ``stored`` and
    ``prior_states`` are `UNKNOWN` there, unless a block inside it marks
    its checks otherwise."""
    return _marked(request, _BEFORE_LOOKUP)


class _Item:
    """The mark of `after_the_lookup`: the facts of the item looked up, and
    the fields a plain condition reads of it (``None``: not looked up)."""

    __slots__ = ("facts", "fields")

    def __init__(self, facts: WriteFacts, fields: Mapping | None):
        self.facts = facts
        self.fields = fields


def after_the_lookup(
    request,
    *,
    stored: Mapping | None,
    fields: Mapping | None = None,
    stored_contexts: Sequence[str] | None = None,
    proposed: Mapping | None = None,
    pk=None,
    type_iri: str,
):
    """The block in which an item route's checks of `request` run once its
    item is known, for a route whose request check is scoped-rbac's, which
    never defers (an app's own model's, ``ModelWorkflow.covered``): its
    request check, asked first before the lookup (`before_the_lookup`), is
    asked again here with the route's object check. `stored` is the item's
    content (in `stored_contexts`, when its ``rbac_context`` does not tell
    them), `fields` what a plain condition reads of it (its ``to_cel()``,
    ``{}`` for a row that gives none), `pk` its key, `type_iri` its type;
    `proposed` what the request writes (a PUT's body), ``None`` for a GET,
    HEAD or DELETE. `stored` and `fields` ``None``: the request check
    decided before the lookup, and the route looks the item up itself.

    A check of the request's action on `type_iri`, of the item or of no item
    (a request check: no resource, or the body), reads ``stored`` the item
    (a check of a row of the item reads that row as it is given,
    `_content`) and ``proposed`` `proposed`, whatever its action (a GET's
    request check included). A request check also reads the item's
    `fields` over its own resource's (a body's): what it could not decide
    before the lookup is decided on the item, as scrud's item routes decide
    it in the object check (``core.requirements.checking_item_request``).
    Any other check reads its facts as without the block."""
    facts = WriteFacts(
        stored=None if stored is None else snapshot_content(stored),
        proposed=None if proposed is None else snapshot_content(proposed),
        action=access.action_iri_for(request.method),
        stored_contexts=None if stored_contexts is None else tuple(stored_contexts),
        type_iris=frozenset({type_iri}),
        pk=pk,
    )
    return _marked(
        request,
        _Item(facts, None if fields is None else snapshot_content(fields)),
    )


def _item_facts(facts: WriteFacts, permission, context, resource, named: bool):
    """``(stored, proposed)`` of a check `after_the_lookup`'s `facts`
    cover: of a row of the item (`resource`), the row as it is given."""
    if _pk_of(resource) is not None:
        facts = replace(facts, stored=_content(resource, permission))
    return _facts_in(facts, context, named)


def _item_fields(request, permission, context, resource) -> Mapping:
    """The item's fields a request check reads inside `after_the_lookup`
    (as they are in `context`), over its resource's; ``{}`` for any other
    check."""
    record = _record_of(request, create=False)
    mark = record.marks[-1] if record is not None and record.marks else None
    if not isinstance(mark, _Item) or mark.fields is None:
        return {}
    if _pk_of(resource) is not None or not mark.facts.covers(permission, resource):
        return {}
    if _is_context_name(context):
        return in_context(mark.fields, context)
    return mark.fields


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


def _content(resource, permission):
    """What a condition of `permission` reads of `resource` as ``stored``
    content: for a row of a model governed under `permission`'s type
    (``core.transitions.governed_state``: an app's own model with a
    ``ModelWorkflow``), the workflow's state of it, what a checked write of
    it records; else its ``to_cel()``, the mapping itself, ``{}`` for any
    other model instance (a stored row, whose fields a plain condition
    reads as none), or ``None`` (no resource: a request check's)."""
    instance = getattr(resource, "instance", resource)
    if getattr(instance, "_meta", None) is not None:
        # Imported here: core.transitions imports scrud_django.workflow,
        # which imports the models.
        from scrud_django.core.transitions import governed_state

        state = governed_state(instance, permission.resource_type)
        if state is not None:
            return state
    if hasattr(resource, "to_cel"):
        return resource.to_cel()
    if isinstance(resource, Mapping):
        return resource
    if getattr(resource, "_meta", None) is not None:
        return {}
    return None


def _may_carry_a_body(request) -> bool:
    """Whether `request` may have a body a request check reads: a POST, PUT
    or PATCH, not scrudful's body-less copy of an OPTIONS."""
    return request.method in ("POST", "PUT", "PATCH") and not access.checks_allow(
        request
    )


def _facts_in(facts: WriteFacts, context, named: bool):
    """``(stored, proposed)`` of `facts` as a condition evaluated in
    `context` reads them: each as it is there; ``stored`` null when the
    stored resource is not in it (a move into it). As they are when no
    context is named (ledger ruling R1)."""
    stored, proposed = facts.stored, facts.proposed
    if not named:
        return stored, proposed
    if stored is not None:
        stored = with_context(stored, context) if context in facts.stored_in() else None
    if proposed is not None:
        proposed = with_context(proposed, context)
    return stored, proposed


def _as_read(permission, resource, context, named: bool):
    """``(stored, proposed)`` of a check of the stored `resource`: it, as it
    is in `context`, and null; a POST's as a create of it."""
    content = _content(resource, permission)
    if permission.action == "http.POST":
        return None, (with_context(content, context) if named else content)
    return (in_context(content, context) if named else content), None


def _stored_and_proposed(request, permission, context, resource):
    """``(stored, proposed)`` as a condition of `permission` in `context`
    reads them, by the innermost mark on `request`'s record (see the
    module)."""
    named = _is_context_name(context)
    record = _record_of(request, create=False)
    # `before_the_lookup` changes only `stored` (`request_fields`): the
    # other marks decide as without it.
    marks = (
        [m for m in record.marks if m is not _BEFORE_LOOKUP]
        if record is not None
        else []
    )
    if _UNSTORED in marks:
        return None, None
    mark = marks[-1] if marks else None
    if isinstance(mark, _Item):
        if mark.facts.covers(permission, resource):
            # The item looked up, whatever the action (a GET's request
            # check, which has no resource, included).
            return _item_facts(mark.facts, permission, context, resource, named)
        mark = marks[-2] if len(marks) > 1 else None
    if permission.action in _READ_ACTIONS:
        # Of a stored resource, whatever the request writes.
        return _as_read(permission, resource, context, named)
    if isinstance(mark, WriteFacts):
        if not mark.covers(permission, resource):
            # Not the operation's: its facts are not this check's.
            return None, None
        return _facts_in(mark, context, named)
    if mark is _STORED:
        return _as_read(permission, resource, context, named)
    if isinstance(mark, _StoredWrite):
        if not mark.facts.covers(permission, resource):
            # Another type's, item's or action's check: not the write's.
            return None, None
        content = _content(resource, permission)
        proposed = mark.facts.proposed
        if named:
            content = in_context(content, context)
            if proposed is not None:
                proposed = with_context(proposed, context)
        return content, proposed
    if mark is _THE_WRITES:
        facts = record.facts
        if facts is not None and facts.covers(permission, resource):
            return _facts_in(facts, context, named)
    if _may_carry_a_body(request):
        # Its resource may be the body, which must not become `stored`:
        # neither is known.
        return None, None
    return _as_read(permission, resource, context, named)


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
    that never mentions ``prior_states``. Within the ``when`` of a
    ``scrud_workflow`` grant naming a flow (`authz.asked_flow`, #70), the
    states of that flow's adopted revision instead."""
    if stored is None or not _is_context_name(context):
        return []
    flow = asked_flow()
    if flow is not None:
        # A scrud_workflow grant naming a flow asks under that flow (#70).
        policy = flow[0].policy
        return policy.matching_states(stored, policy.state_expressions)
    if not _reads_prior_states(request):
        return []
    workflow_policy = _workflow_policy(request, permission.resource_type, context)
    if workflow_policy is None:
        return []
    return workflow_policy.matching_states(stored, workflow_policy.state_expressions)


def _workflow_policy(request, type_iri, context):
    """The workflow policy of `type_iri` in `context`
    (`scrud_django.workflow.workflow_policy_for`), looked up once per
    request: as the request first found it, however many rows it checks."""
    holder = _underlying(request)
    policies = getattr(holder, _WORKFLOW_POLICIES_ATTR, None)
    if policies is None:
        policies = {}
        try:
            setattr(holder, _WORKFLOW_POLICIES_ATTR, policies)
        except AttributeError:
            pass
    key = (type_iri, context)
    if key not in policies:
        # Imported here: scrud_django.workflow imports the models.
        from scrud_django.workflow import workflow_policy_for

        policies[key] = workflow_policy_for(type_iri, context)
    return policies[key]


def request_fields(request, *, permission, context, resource) -> dict:
    """scrud's ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook: scoped-rbac's
    ``default_request_fields`` (``requester``) and the operation's facts
    (see the module). An application's hook that extends it calls it and
    sets ``extends = True`` on itself, which the check
    ``scrud_django.E020`` looks for. A ``scrud_workflow`` condition's
    ``when`` reads its fields over the configured hook's (an extending
    hook's own fields show through; its value of a fact does not).

    An extending hook keeps the facts it is given as they are: ``stored``
    and ``prior_states`` may be `UNKNOWN` (an item's request check before
    the lookup, `before_the_lookup`), a value CEL cannot read, which keeps
    a condition reading them undetermined there. A hook must not replace
    it with a value of its own (``None``, ``[]``) or read it as content:
    test ``fields["stored"] is UNKNOWN`` before computing from it."""
    fields = dict(
        access.default_request_fields(
            request, permission=permission, context=context, resource=resource
        )
    )
    stored, proposed = _stored_and_proposed(request, permission, context, resource)
    fields["action"] = permission.action
    fields["proposed"] = proposed
    # Content that is not stored (`reading_unstored`) reads null facts
    # whatever mark a block inside it sets: it wins over `before_the_lookup`.
    if _innermost_mark(request) is _BEFORE_LOOKUP and not _reads_unstored(request):
        fields["stored"] = UNKNOWN
        fields["prior_states"] = UNKNOWN
    else:
        fields["stored"] = stored
        fields["prior_states"] = _prior_states(request, permission, context, stored)
    flow = asked_flow()
    fields["transition"] = current_transition() if flow is None else flow[1]
    item = _item_fields(request, permission, context, resource)
    if item:
        # The item's own fields, under the facts (which win).
        fields = {**item, **fields}
    return fields


def _reads_unstored(request) -> bool:
    """Whether a `reading_unstored` block is open on `request`'s record."""
    record = _record_of(request, create=False)
    return record is not None and _UNSTORED in record.marks


def _innermost_mark(request):
    """The innermost mark on `request`'s record, ``None`` without one."""
    record = _record_of(request, create=False)
    if record is None or not record.marks:
        return None
    return record.marks[-1]


request_fields.extends = True
