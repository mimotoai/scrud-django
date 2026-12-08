"""The DRF side of the scrud views' permission checks. What they are given,
and the ``scrud_workflow`` operator, are in `scrud_django.core.authz` (no DRF)
and re-exported here.

Every check reads plain data, as scoped-rbac's own checks do: a request
check the parsed body itself (``request.data``), an object check of a
resource its content (`content_of`, the stored ``dict`` itself), and the
workflow check the body as sent. A check (a permission class, an operator, a
``contexts_from``) must only read what it is given: changing it changes what
is stored, and is a bug in that check, not something scrud-django guards.

A grant's CEL condition evaluated in one context reads the object as it is
in that context (`condition_resource`): a resource stored in several
contexts, or in the default one because its ``rbac_context`` is not a
string, is read with that context as its ``rbac_context``. Operator
functions and permission classes of your own still get the object as
stored (or the body as sent).
"""

from contextlib import contextmanager

from rest_framework.permissions import AND, NOT, OR
from scoped_rbac import access
from scoped_rbac.permissions import (
    IsAuthorized,
    custom_contexts_for,
    drf_error,
    view_permission,
)
from scoped_rbac.rbac_contexts import SOME_CONTEXT

from scrud_django.core.authz import (  # noqa: F401
    _MALFORMED_REPORTED,
    _MALFORMED_REPORTED_LOCK,
    _MALFORMED_REPORTED_MAX,
    _OUTSIDE,
    _WORKFLOW_AUTHORIZED,
    _WRITE,
    _checking_transition,
    _checking_write,
    _every_context,
    _mark_workflow_authorized,
    _not_checking_write,
    _reading_every_context,
    _report_malformed,
    _transition,
    _transition_state,
    _workflow_authorized,
    authorized_transitions,
    condition_resource,
    content_of,
    current_transition,
    in_context,
    logger,
    may_act_in_context,
    may_read_in_context,
    resource_contexts,
    with_context,
)
from scrud_django.core.facts import before_the_lookup
from scrud_django.core.requirements import DEFERRING_ITEM_METHODS
from scrud_django.mixins.resource_mixin import rbac_contexts_of  # noqa: F401

#: The viewset actions of an item's route whose handler looks the item up
#: with ``get_object()``, which asks its object check: those
#: `ItemRequestDefers` defers for. An ``@action`` is not among them.
ITEM_ACTIONS = frozenset({"retrieve", "update", "partial_update", "destroy"})


def defers_item_request(request, view) -> bool:
    """Whether `view`'s request check of `request` passes an undetermined
    decision (`ItemRequestDefers`): a `DEFERRING_ITEM_METHODS` request of
    one of `ITEM_ACTIONS` (DRF's ``view.action``, which scrudful also sets on
    its copy of an OPTIONS checking a method for ``Allow``), on a view the
    view serves the method on."""
    return (
        getattr(view, "action", None) in ITEM_ACTIONS
        and request.method in DEFERRING_ITEM_METHODS
        and request.method in getattr(view, "allowed_methods", ())
    )


# The attribute of the underlying request (an ``HttpRequest``, which DRF's
# ``Request`` and scrudful's copies share) recording that `ItemRequestDefers`
# passed an undetermined decision: an object check is owed.
_OBJECT_CHECK_OWED = "_scrud_object_check_owed"


def _underlying(request):
    return getattr(request, "_request", request)


def owe_object_check(request) -> None:
    """Record that `request`'s request check passed a decision it could not
    make (`ItemRequestDefers`): the object check owes it."""
    setattr(_underlying(request), _OBJECT_CHECK_OWED, True)


def settle_object_check(request) -> None:
    """Record that `request`'s object check ran and allowed it
    (``ListValidatorsMixin.check_object_permissions``), or that a new
    dispatch of it starts: nothing is owed."""
    vars(_underlying(request)).pop(_OBJECT_CHECK_OWED, None)


def object_check_owed(request) -> bool:
    """Whether `request`'s request check deferred a decision that no object
    check has settled since (`owe_object_check`): a view answering it so
    answers what the grants never allowed, and ``LockedWriteMixin``'s
    ``dispatch`` refuses it (``ImproperlyConfigured``)."""
    return bool(getattr(_underlying(request), _OBJECT_CHECK_OWED, False))


class ItemRequestDefers(IsAuthorized):
    """scoped-rbac's ``IsAuthorized``, whose request check of an item's
    route (`defers_item_request`: a GET, HEAD, PUT, PATCH or DELETE of the
    ``retrieve``, ``update``, ``partial_update`` or ``destroy`` action)
    passes an undetermined decision, as ``IsAuthorized`` passes a list's: a
    grant conditioned on ``stored`` (unknown before the lookup), or on a
    field the request carries no body for, is decided by the checks that
    follow, every one of which must allow: the object check
    (``get_object()``, which reads ``stored``), and for a PUT the workflow
    and post-save checks (spec ``2026-12-06-requester-grant-conditions-design``,
    "Left to the builder"). The core's `GrantsLeaf` does the same on the
    ninja and UI routes (`scrud_django.core.requirements
    .checking_item_request`).

    It overrides ``has_permission`` alone, so the core still trusts it to
    ask the grants (`scrud_django.drf.requirements.ViewLeaf`). The scrud
    resource views use it (`scrud_django.drf.views`).

    A decision it passes undetermined is owed an object check
    (`owe_object_check`): the view's ``check_object_permissions`` settles
    it. A view whose ``retrieve``, ``update`` or ``destroy`` answers without
    one (an override not calling ``get_object()``) is refused by
    ``LockedWriteMixin``'s ``dispatch`` (``ImproperlyConfigured``, inside a
    write's transaction, which rolls back), failing closed. A decision the
    grants make (allowed outright) owes nothing.

    Any other request is ``IsAuthorized``'s. An item's is checked as
    ``IsAuthorized.has_permission`` checks it (its body's contexts for a PUT;
    a copy, which `tests.test_upstream_drift` pins: follow-up
    ``item-write-deferral-hook``), first deciding
    (``list_request=False``), then, refused, with ``list_request=True``,
    both before the lookup (`scrud_django.core.facts.before_the_lookup`:
    ``stored`` and ``prior_states`` unknown, so a condition reading them is
    undetermined)."""

    def has_permission(self, request, view):
        if not (
            hasattr(view, "resource_type_iri_for")
            and defers_item_request(request, view)
        ):
            return super().has_permission(request, view)
        access.record_reasons(request, ())
        if request.method == "PUT" and not access.checks_allow(request):
            content = access.contexts_body(request.data)
            rbac_contexts, resource, written = access.request_contexts(
                request.method,
                content,
                access.call_contexts_from(
                    lambda body: self.contexts_from(view, body),
                    content,
                    where=f"{type(self).__name__}.contexts_from of "
                    f"{type(view).__name__}",
                ),
                put_keeps_context=getattr(view, "rbac_put_keeps_context", False)
                is True,
            )
        else:
            resource = None
            rbac_contexts = [SOME_CONTEXT]
            written = False
        permission = view_permission(request, view)

        def authorize(list_request):
            access.authorize_request(
                request,
                permission,
                rbac_contexts,
                resource,
                list_request=list_request,
                written=written,
            )

        try:
            # Before the lookup: a condition reading ``stored`` or
            # ``prior_states`` is undetermined (`before_the_lookup`).
            with before_the_lookup(request):
                try:
                    authorize(False)
                except access.AccessDenied:
                    # Refused or undetermined: passing now, it was
                    # undetermined.
                    authorize(True)
                    owe_object_check(request)
        except access.AccessDenied as exc:
            refusal = exc  # `exc` is unbound when the except clause ends.
            access.record_reasons(request, lambda: refusal.reasons)
            return False
        except access.AccessError as exc:
            raise drf_error(exc, request) from exc
        return True


def reads_each_context(leaf):
    """Whether the ``IsAuthorized`` `leaf` asks the grants reading each
    context as the object is there (`_reads_in_context`, given by
    `reading_content` to a leaf keeping scoped-rbac's
    ``has_context_permission``). One with a ``has_context_permission`` of its
    own does not: the scrud views then ask the grants so beside it."""
    return getattr(vars(leaf).get("has_context_permission"), "_scrud_in_context", False)


def _reads_in_context(leaf):
    """Give the ``IsAuthorized`` `leaf`, when it keeps scoped-rbac's
    ``has_context_permission``, one that asks it with `condition_resource`:
    its conditions read the object as it is in the context asked, and an
    operator gets the object itself. scoped-rbac's ``has_object_permission``
    asks it for each of the object's contexts, so the object checks read
    each context so. A leaf whose class (or instance) has a
    ``has_context_permission`` of its own is left alone: that code gets the
    object as stored, as it always did. Idempotent. Its class is unchanged,
    so `scrud_django.drf.filters.overrides_object_checks` still judges the
    class."""
    if "has_context_permission" in vars(leaf):
        return  # already given one, or one of the instance's own
    if type(leaf).has_context_permission is not IsAuthorized.has_context_permission:
        return
    asks = leaf.has_context_permission

    def has_context_permission(request, view, obj, context):
        resource = condition_resource(obj, context, every=_every_context.get())
        return asks(request, view, resource, context)

    has_context_permission._scrud_in_context = True
    leaf.has_context_permission = has_context_permission


def _leaves(permission):
    """The permissions composed into `permission` by DRF's ``&``, ``|`` and
    ``~`` (their ``op1``/``op2``), or `permission` itself."""
    if not isinstance(permission, (AND, OR, NOT)):
        yield permission
        return
    for name in ("op1", "op2"):
        operand = getattr(permission, name, None)
        if operand is not None:
            yield from _leaves(operand)


def reading_content(permissions):
    """`permissions` (an iterable of DRF permissions, composed ones
    included), each ``IsAuthorized`` among them whose class keeps
    scoped-rbac's ``contexts_for`` given `resource_contexts` as its
    ``contexts_for``, so that it reads a resource's contexts from the content
    the scrud views' checks give it. Judged by the class, as scoped-rbac's
    ``custom_contexts_for`` judges it, so such a permission still counts as
    keeping the default (a list stays on its SQL path). Idempotent: the same
    function every time, never a wrapper. Every ``IsAuthorized`` among them
    also reads each context as the object is in it (`_reads_in_context`).
    Returns the permissions, as a list."""
    permissions = list(permissions)
    for permission in permissions:
        for leaf in _leaves(permission):
            if not isinstance(leaf, IsAuthorized):
                continue
            if custom_contexts_for(leaf) is None:
                leaf.contexts_for = resource_contexts
            _reads_in_context(leaf)
    return permissions


@contextmanager
def checks_read_content(view):
    """While the block runs, every permission `view.get_permissions()`
    returns, whatever builds it, goes through `reading_content`: for the
    checks scoped-rbac and DRF run themselves (the detail route's object
    check and readability, which call ``get_permissions()`` on their own). A
    block inside another leaves the outer one in place."""
    own = view.get_permissions
    if getattr(own, "_scrud_reads_content", False):
        yield
        return

    def get_permissions():
        return reading_content(own())

    get_permissions._scrud_reads_content = True
    missing = object()
    previous = view.__dict__.get("get_permissions", missing)
    view.get_permissions = get_permissions
    try:
        yield
    finally:
        if previous is missing:
            del view.get_permissions
        else:
            view.get_permissions = previous
