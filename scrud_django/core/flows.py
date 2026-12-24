"""Flows (#70): a domain-form ``WorkflowPolicy`` with an adopted revision,
and how a role grant's ``policy`` reference finds one.

A reference is a workflow URN (``Resource.urn``, exact) or a relative URI
of a ``WorkflowPolicy`` detail route of any scrud API, ninja or DRF,
unversioned or of any version (the path is resolved with Django's URL
resolver, so the mount and version do not matter, and only the route's key
is used). Anything else resolves to nothing.

**The requester's flows** (`requester_flows`) are read from the grants
themselves, never from scoped-rbac's merged policy (``access.policy_for``):
merging drops the conditions beside an allow-all node, so a requester
holding a plain grant beside a ``scrud_workflow`` grant would have no flow
left to find, and evaluation stops at the first grant that allows. The
grants are the ones scoped-rbac builds a requester's policy from
(``access._build_policy_for``), each walked on its own: the settings
defaults (the unauthenticated one for an anonymous requester; else the
authenticated one, and the staff one for staff) and the checked policy
(``scoped_rbac.definitions.checked_policy``) of each of the requester's
role assignments. A role whose definition fails the check grants nothing,
so it names no flow; a superuser (`authz.is_workflow_superuser`) is
outside every flow."""

import enum
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.db import router
from django.db.models import Q
from django.urls import Resolver404, resolve
from scoped_rbac import access
from scoped_rbac.conf import (
    policy_for_authenticated,
    policy_for_staff,
    policy_for_unauthenticated,
)
from scoped_rbac.definitions import checked_policy
from scoped_rbac.models import Role, RoleAssignment
from scoped_rbac.policy import ANY, Operator, as_node

# The module, not its names: the operator in `authz` (#70, Task 5) reads
# flows from here, so the two import each other.
from scrud_django.core import authz
from scrud_django.core.policy_revisions import _is_key, adopted_revision
from scrud_django.core.urns import is_workflow_urn
from scrud_django.models import Resource
from scrud_django.workflow import (
    STORED_POLICY_CACHE,
    WORKFLOW_POLICY_TYPE_URI,
    WorkflowPolicy,
    domain_entries,
    is_domain_form,
)

#: The name of a ``WorkflowPolicy`` detail route (``<slug>-detail``), whose
#: ``slug`` kwarg is the policy's key, in every scrud API and version.
DETAIL_ROUTE = "workflow-policies-detail"
#: A domain entry ending in one of these is a type family's prefix.
PREFIX_ENDINGS = ("/", "#")


@dataclass(frozen=True)
class Flow:
    """The stored domain policy `pk` (named `urn`, never empty: a policy
    without one is no flow, `flow_of`) in effect: its adopted `revision`
    (number), compiled as `policy`."""

    pk: int
    urn: str
    policy: WorkflowPolicy
    revision: int

    def __post_init__(self):
        if not isinstance(self.urn, str) or not self.urn:
            raise ValueError(f"A Flow is named by a URN: got {self.urn!r}.")


def resolve_reference(reference: object, using: str) -> Resource | None:
    """The stored ``WorkflowPolicy`` (read on database `using`) a grant's
    `reference` names, or ``None``: a workflow URN by ``Resource.urn``, a
    string starting ``/`` by the key of the ``WorkflowPolicy`` detail route
    its path resolves to; any other value, a route of another kind, and a
    key no policy has, resolve to nothing."""
    if not isinstance(reference, str):
        return None
    policies = Resource.objects.using(using).filter(
        resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI
    )
    if is_workflow_urn(reference):
        return policies.filter(urn=reference).first()
    if not reference.startswith("/") or reference.startswith("//"):
        return None
    try:
        match = resolve(urlsplit(reference).path)
    except (Resolver404, ValueError):
        return None
    key = match.kwargs.get("slug")
    if match.url_name != DETAIL_ROUTE or not _is_key(key):
        return None
    return policies.filter(pk=int(key)).first()


def flow_of(policy: Resource) -> Flow | None:
    """The `Flow` of the stored `policy`: ``None`` unless it is in the
    domain form with an adopted revision and a URN (a type-bound policy,
    one with nothing adopted, or one stored past the API without a URN, by
    which decisions, moves and action triggers name a flow, is no flow:
    fail closed)."""
    if not is_domain_form(policy.content):
        return None
    urn = policy.urn or policy.content.get("urn")
    if not isinstance(urn, str) or not urn:
        return None
    revision = adopted_revision(
        policy.pk, policy.content, router.db_for_write(Resource)
    )
    if revision is None:
        return None
    return Flow(
        pk=policy.pk,
        urn=urn,
        policy=STORED_POLICY_CACHE.get(policy, revision),
        revision=revision.content["revision"],
    )


def covers(policy_content: Mapping, type_iri: str) -> bool:
    """Whether the domain of the policy content `policy_content` has the
    type `type_iri`: an entry equal to it, or a family prefix (an entry
    ending in ``/`` or ``#``) it starts with. Without a domain, no."""
    for entry in domain_entries(policy_content):
        if entry == type_iri:
            return True
        if entry.endswith(PREFIX_ENDINGS) and type_iri.startswith(entry):
            return True
    return False


#: The operator whose grants may name a flow (``policy``).
WORKFLOW_OPERATOR = "scrud_workflow"

# The attribute of the underlying request (``facts._underlying``) holding
# its `_Gathered`, which the request's shallow copies share once it exists.
_GATHERED_ATTR = "_scrud_requester_flows"


@dataclass(frozen=True)
class FlowGrantSet:
    """A flow the requester's ``scrud_workflow`` grants name in a context:
    `flow`, and the `references` (the grants' ``policy`` strings) that
    resolved to it, one flow however many references name it."""

    flow: Flow
    references: frozenset[str]


class AllContexts(enum.Enum):
    """`contexts_using`'s answer when a policy is used in every context."""

    ALL_CONTEXTS = "*"


#: Every context: a settings default, or a role assigned in ``"*"``, names
#: the policy (`contexts_using`).
ALL_CONTEXTS = AllContexts.ALL_CONTEXTS


@dataclass(frozen=True)
class _Resolved:
    """What a reference resolves to: its `flow` (``None`` when it is none)
    and the policy's `content` (``{}`` when there is no policy)."""

    flow: Flow | None
    content: Mapping


_NOTHING = _Resolved(None, {})


class _Gathered:
    """One request's grants (for `user`), its resolved references and its
    answers of `requester_flows`."""

    def __init__(self, user):
        self.user = user
        self._grants = None
        self._by_reference: dict[str, _Resolved] = {}
        self._by_pk: dict[int, _Resolved] = {}
        self.flows: dict[tuple, dict[str, tuple[FlowGrantSet, ...]]] = {}

    def grants(self) -> tuple[tuple, tuple]:
        """The settings defaults (nodes) and the role assignments
        (``(rbac_context, node)``) of `user`, read once."""
        if self._grants is None:
            self._grants = (_defaults_for(self.user), _assignments_of(self.user))
        return self._grants

    def resolve(self, reference: str) -> _Resolved:
        """What `reference` resolves to, once per request; one `Flow` per
        policy, whatever names it."""
        resolved = self._by_reference.get(reference)
        if resolved is not None:
            return resolved
        policy = resolve_reference(reference, router.db_for_write(Resource))
        if policy is None:
            resolved = _NOTHING
        else:
            resolved = self._by_pk.get(policy.pk)
            if resolved is None:
                content = policy.content if isinstance(policy.content, Mapping) else {}
                resolved = _Resolved(flow_of(policy), content)
                self._by_pk[policy.pk] = resolved
        self._by_reference[reference] = resolved
        return resolved


def _gathered(request) -> _Gathered:
    """`request`'s `_Gathered`, kept on the underlying request for its user
    (a request whose user changed reads again, as ``access.policy_for``)."""
    # Imported here: `facts` imports `authz`, which reads flows from here.
    from scrud_django.core.facts import _underlying

    user = access.request_user(request)
    holder = _underlying(request)
    gathered = getattr(holder, _GATHERED_ATTR, None)
    if gathered is None or gathered.user is not user:
        gathered = _Gathered(user)
        try:
            setattr(holder, _GATHERED_ATTR, gathered)
        except AttributeError:
            pass
    return gathered


def _defaults_for(user) -> tuple:
    """The settings defaults scoped-rbac grants `user`
    (``access._build_policy_for``): the unauthenticated one to an anonymous
    user (or none), else the authenticated one, and the staff one to
    staff."""
    if user is None or user.is_anonymous:
        defaults = [policy_for_unauthenticated()]
    else:
        defaults = [policy_for_authenticated()]
        if user.is_staff:
            defaults.append(policy_for_staff())
    return tuple(as_node(default) for default in defaults)


def _assignments_of(user) -> tuple:
    """``(rbac_context, node)`` for each of `user`'s role assignments whose
    role's definition passes scoped-rbac's check (``checked_policy``; one
    that fails grants nothing), in scoped-rbac's order (role, then
    assignment)."""
    if user is None or user.is_anonymous:
        return ()
    assignments = (
        RoleAssignment.objects.filter(user=user)
        .order_by("role_id", "pk")
        .select_related("role")
    )
    nodes: dict = {}
    found = []
    for assignment in assignments:
        role = assignment.role
        if role.pk not in nodes:
            nodes[role.pk] = checked_policy(role.definition)
        if nodes[role.pk] is not None:
            found.append((assignment.rbac_context, nodes[role.pk]))
    return tuple(found)


def _keys_for(key) -> tuple:
    """The child keys scoped-rbac's evaluation follows for `key`: its own,
    then ``"*"`` (``PolicyNode._children_for``)."""
    return (key,) if key == ANY else (key, ANY)


def _conditions_for(node, keys: tuple) -> Iterator:
    """The conditions evaluating `node` for `keys` reaches, in the order
    scoped-rbac evaluates them (``PolicyNode._evaluate``: the children for
    the next key, its own then ``"*"``'s, then the node's conditions). An
    allow-all node has none."""
    node = as_node(node)
    if node.allow_all:
        return
    if keys:
        for key in _keys_for(keys[0]):
            child = node.children.get(key)
            if child is not None:
                yield from _conditions_for(child, keys[1:])
    yield from node.conditions


def _policy_of(condition) -> object:
    """The ``policy`` of a ``scrud_workflow`` condition, else ``None``."""
    if isinstance(condition, Operator) and condition.operator_name == WORKFLOW_OPERATOR:
        return condition.configuration.get("policy")
    return None


def _names_a_policy(condition) -> bool:
    """Whether `condition` is a ``scrud_workflow`` one with a ``policy`` key,
    whatever its value: the operator reads the key's presence
    (``authz``), so ``"policy": null`` names a policy, which is none."""
    return (
        isinstance(condition, Operator)
        and condition.operator_name == WORKFLOW_OPERATOR
        and "policy" in condition.configuration
    )


def grant_references(node) -> Iterator[tuple[str | None, str | None, object]]:
    """``(action key, type key, policy)`` for each ``scrud_workflow``
    condition of the role policy `node` that names a ``policy`` (has the
    key, ``null`` included: such a grant allows nothing), where an
    evaluation reaches it: on the node (both keys ``None``), on an action
    (type key ``None``) or on an action's type. Nodes deeper than a type are
    never evaluated."""
    node = as_node(node)
    places = [(None, None, node)]
    for action, action_node in node.children.items():
        places.append((action, None, action_node))
        places.extend(
            (action, type_key, type_node)
            for type_key, type_node in action_node.children.items()
        )
    for action, type_key, place in places:
        for condition in place.conditions:
            if _names_a_policy(condition):
                yield action, type_key, condition.configuration["policy"]


def _every_reference(node) -> Iterator[object]:
    """The ``policy`` of every ``scrud_workflow`` condition of `node`, at
    any depth."""
    stack = [as_node(node)]
    while stack:
        current = stack.pop()
        for condition in current.conditions:
            reference = _policy_of(condition)
            if reference is not None:
                yield reference
        stack.extend(current.children.values())


def requester_flows(
    request, type_iri: str, contexts: Sequence[str], *, action: str
) -> dict[str, tuple[FlowGrantSet, ...]]:
    """The requester's flows on `type_iri` in each of `contexts`, for the
    action IRI `action` (``access.action_iri_for(method)``, e.g.
    ``"http.PUT"``): the domain policies with an adopted revision whose
    domain covers the type, named by a ``scrud_workflow`` grant's
    ``policy`` on the action (or ``"*"``) and the type (or ``"*"``), or on
    the action alone, in that context (or ``"*"``), in the order scoped-rbac
    evaluates the grants (settings defaults, then role assignments), each
    flow once. A superuser has none (every context's is ``()``).

    Read from the unmerged grants (see the module's docstring) and kept on
    the request per ``(type_iri, contexts, action)``: the answer is shared,
    not to be changed."""
    contexts = tuple(contexts)
    if authz.is_workflow_superuser(request):
        return {context: () for context in contexts}
    gathered = _gathered(request)
    key = (type_iri, contexts, action)
    found = gathered.flows.get(key)
    if found is None:
        found = {
            context: _flows_in(gathered, type_iri, context, action)
            for context in contexts
        }
        gathered.flows[key] = found
    return found


def may_name_flows(
    request, type_iri: str, contexts: Sequence[str], *, action: str
) -> bool:
    """Whether the requester's grants may name a flow on `type_iri` in any
    of `contexts` for the action IRI `action`: false only when
    `requester_flows` finds none there, told from the requester's merged
    policy (``access.policy_for``, built once per request, so no grant is
    read again). Merging keeps every condition where no allow-all node
    stands (scoped-rbac's ``PolicyNode.sum_with``), so where none stands on
    the way an evaluation of the action on the type in a context takes, the
    grants name a flow there only if a ``scrud_workflow`` condition on the
    way names a ``policy``; an allow-all node on the way may have dropped
    one, so it may (as a superuser's policy, allowing all, does; they have
    no flow, `requester_flows`)."""
    root = access.policy_for(request).policy
    return any(
        _may_name_on_the_way(root, (context, action, type_iri)) for context in contexts
    )


def _may_name_on_the_way(node, keys: tuple) -> bool:
    """Whether the merged `node` may name a flow on the way evaluating it for
    `keys` takes (`_conditions_for`'s): an allow-all node there, or a
    condition there naming a ``policy`` (a string, as `_flows_in` reads
    one)."""
    node = as_node(node)
    if node.allow_all:
        return True
    if any(isinstance(_policy_of(c), str) for c in node.conditions):
        return True
    if keys:
        for key in _keys_for(keys[0]):
            child = node.children.get(key)
            if child is not None and _may_name_on_the_way(child, keys[1:]):
                return True
    return False


def _flows_in(
    gathered: _Gathered, type_iri: str, context: str, action: str
) -> tuple[FlowGrantSet, ...]:
    defaults, assignments = gathered.grants()
    conditions = [
        condition
        for default in defaults
        for condition in _conditions_for(default, (context, action, type_iri))
    ]
    for key in _keys_for(context):
        for rbac_context, node in assignments:
            if rbac_context == key:
                conditions.extend(_conditions_for(node, (action, type_iri)))
    named: dict[int, tuple[Flow, set[str]]] = {}
    for condition in conditions:
        reference = _policy_of(condition)
        if not isinstance(reference, str):
            continue
        resolved = gathered.resolve(reference)
        if resolved.flow is None or not covers(resolved.content, type_iri):
            continue
        named.setdefault(resolved.flow.pk, (resolved.flow, set()))[1].add(reference)
    return tuple(
        FlowGrantSet(flow=flow, references=frozenset(references))
        for flow, references in named.values()
    )


def flow_for_reference(request, reference: object) -> Flow | None:
    """The `Flow` the grant reference `reference` names (`resolve_reference`,
    `flow_of`), resolved once per request (the cache `requester_flows`
    reads), whatever the type: ``None`` when it names none."""
    if not isinstance(reference, str):
        return None
    return _gathered(request).resolve(reference).flow


def _naming(policy: Resource):
    """A test of whether a grant's reference names the stored `policy`."""
    using = policy._state.db or router.db_for_write(Resource)
    answers: dict[str, bool] = {}

    def names(reference: object) -> bool:
        if not isinstance(reference, str):
            return False
        if reference not in answers:
            found = resolve_reference(reference, using)
            answers[reference] = found is not None and found.pk == policy.pk
        return answers[reference]

    return names


def _names_policy(node, names) -> bool:
    return any(names(reference) for reference in _every_reference(node))


def roles_naming(policy: Resource) -> list[Role]:
    """The stored roles (by pk) a ``scrud_workflow`` grant of which names
    the stored `policy` (by URN or relative URI), anywhere in its
    definition. A role whose definition fails scoped-rbac's check grants
    nothing, so it names nothing. The database narrows the roles by text
    (the operator's name, and the URN or ``/<pk>``, which every relative
    URI naming the policy holds); the definitions decide."""
    names = _naming(policy)
    mentions = Q(definition__icontains=f"/{policy.pk}")
    if policy.urn:
        mentions |= Q(definition__icontains=policy.urn)
    candidates = (
        Role.objects.filter(definition__icontains=WORKFLOW_OPERATOR)
        .filter(mentions)
        .order_by("pk")
    )
    found = []
    for role in candidates:
        node = checked_policy(role.definition)
        if node is not None and _names_policy(node, names):
            found.append(role)
    return found


def contexts_using(policy: Resource) -> frozenset[str] | AllContexts:
    """The contexts the stored `policy` is a flow in: `ALL_CONTEXTS` when a
    settings default (unauthenticated, authenticated or staff) names it, or
    a role naming it is assigned in ``"*"``; else the contexts the roles
    naming it (`roles_naming`) are assigned in."""
    names = _naming(policy)
    defaults = (
        policy_for_unauthenticated(),
        policy_for_authenticated(),
        policy_for_staff(),
    )
    if any(_names_policy(default, names) for default in defaults):
        return ALL_CONTEXTS
    roles = roles_naming(policy)
    if not roles:
        return frozenset()
    contexts = frozenset(
        RoleAssignment.objects.filter(role__in=roles).values_list(
            "rbac_context", flat=True
        )
    )
    return ALL_CONTEXTS if ANY in contexts else contexts


def flow_used_in(type_iri: str, context: str, using: str) -> bool:
    """Whether a flow covering `type_iri` (a domain-form policy stored on
    database `using` with an adopted revision, whose domain covers the type)
    is used in `context` (`contexts_using`: a role naming it is assigned
    there or in ``"*"``, or a settings default names it). Whether a
    requester's grants there name it on the type is theirs to say
    (`requester_flows`)."""
    policies = (
        Resource.objects.using(using)
        .filter(resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI)
        .filter(content__has_key="domain")
        .order_by("pk")
    )
    for policy in policies:
        content = policy.content
        if not is_domain_form(content) or content.get("adopted") is None:
            continue
        if not covers(content, type_iri):
            continue
        used = contexts_using(policy)
        if used is ALL_CONTEXTS or context in used:
            return True
    return False


def reference_problem(
    reference: object, type_key: str | None, using: str
) -> str | None:
    """Why a grant's `reference` on the type key `type_key` (``None`` or
    ``"*"``: any type) allows nothing, read on database `using`, as text
    ("which ..."), or ``None``: it is not a workflow URN nor a relative URI,
    names no ``WorkflowPolicy``, names one not in the domain form, or one
    whose domain does not cover the type. A policy with nothing adopted is
    not reported (adopting one puts it in effect)."""
    if not isinstance(reference, str) or not (
        is_workflow_urn(reference)
        or (reference.startswith("/") and not reference.startswith("//"))
    ):
        return "is not a workflow URN nor a relative URI of a WorkflowPolicy"
    policy = resolve_reference(reference, using)
    if policy is None:
        return "names no WorkflowPolicy"
    content = policy.content if isinstance(policy.content, Mapping) else {}
    if not is_domain_form(content):
        return (
            f"names WorkflowPolicy {policy.pk}, which is not in the domain form "
            "(it is bound to one type)"
        )
    if type_key not in (None, ANY) and not covers(content, type_key):
        return (
            f"names WorkflowPolicy {policy.pk}, whose domain does not cover "
            f"{type_key!r}"
        )
    return None
