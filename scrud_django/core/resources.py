"""A scrud resource without DRF: what a front end calls to serve a type's
list and items, with a Django request, the `ResourceType` and a neutral
requirement (`scrud_django.core.requirements`), as the DRF routes answer
(``ResourceViewMixin``): an item's lookup and object check (`load_for_read`),
whether it is readable (`object_readable`), what its reader gets
(`item_read`), its validators and Links, the status of its preconditions
(`item_preconditions`), and the ``Allow`` of an OPTIONS (`allowed_methods`,
and `allowed_methods_for`, given the key, which looks nothing up for a
requester refused every method). The list's and the writes' functions are re-exported from
`scrud_django.core.lists` and `scrud_django.core.writes`.

A refusal of an object the requester cannot read is a 404 (``Http404``),
for every method: another answer would reveal that it exists. A refusal of
one they can read is ``access.AccessDenied`` (403), for the front end to
answer as it answers access errors. The reasons a refusal of an item
carries (the messages of the requester's conditions) are told only to one
who may read it (`item_refusal_shows_reasons`).

The request check of a route (`check_request`: the list grant for a list's
GET, else ``has_permission`` of each entry of the requirement, a
`HookLeaf`'s included, after the others and outside the write's checks, with
the body for a write) runs before anything is looked up, as DRF's
``initial()`` asks the permissions before ``get_object()``: `load_for_read`,
`readable_queryset` (of a GET or HEAD) and `validate_write` ask it, so a
requester refused there gets a 403 whether the item exists or not. A front
end runs `scrud_django.core.bodies.check_body` on a write's body before any
of them, as DRF answers a malformed body 400 before any 403. Beyond that,
a requirement's `AnyOf` is DRF's ``|``: an option allows an object
only when each of its entries allows the request (``has_permission``) and
then the object, as DRF's ``OR.has_object_permission`` asks them
(`_object_permitted`; and the object checks of `readable_content` and
`readable_queryset`). A DRF view keeps its own checks
(``check_permissions``, ``check_object_permissions``), and its list and
readability ask an option's object checks alone.
"""

import copy
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime

from django.core.exceptions import (
    FieldError,
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.http import Http404
from scoped_rbac import access
from scoped_rbac.policy import Decision, Permission
from scrudful._django import aware, precondition_headers
from scrudful.conditional import (
    ConditionalResult,
    evaluate_preconditions,
    http_timestamp,
    quote_etag,
)

from scrud_django import collection_type_uri_for
from scrud_django.core import refusals
from scrud_django.core.authz import (
    _not_checking_write,
    content_of,
    decision_in_contexts,
    refusal_reasons_in_context,
    resource_contexts,
)
from scrud_django.core.errors import precondition_answer
from scrud_django.core.facts import reading_stored, record_write
from scrud_django.core.lists import (  # noqa: F401  (re-exported)
    content_filtered,
    evaluate_list_preconditions,
    list_etag,
    list_last_modified,
    read_view,
    readable_queryset,
)
from scrud_django.core.requirements import (
    REFUSALS,
    AnyOf,
    GrantsLeaf,
    Requirement,
    _own_request_check,
    _trusted,
    as_get,
    asks_grants_itself,
    checking_item_request,
    grants_allow,
    is_hook,
    option_allows_request,
    readable_by_grants,
    readable_by_object_checks,
    requirement_leaves,
)
from scrud_django.core.types import (
    BODY_METHODS,
    HookLeaf,
    requirement_for,
    type_options,
)
from scrud_django.core.workflow import authorizing_write
from scrud_django.core.writes import (  # noqa: F401  (re-exported)
    create,
    destroy,
    refuse_unserved,
    update,
    validate_write,
)
from scrud_django.headers import (
    get_context_uri_for,
    get_link_values_for,
    get_schema_uri_for,
)
from scrud_django.models import Resource
from scrud_django.registration import lock_if_workflow_policy

# The method of an item whose object check the workflow check covers: the
# PUT of its ``update`` action (``ResourceViewMixin.checks_workflow``, whose
# ``WORKFLOW_VIEW_ACTIONS`` also covers the list's POST, ``create``, which
# loads no object). A PATCH (``partial_update``) and a DELETE (``destroy``)
# are not covered, locked writes (``LOCKED_WRITE_METHODS``) though they are.
COVERED_ITEM_METHOD = "PUT"

# The method of the list the workflow check covers: the POST of ``create``.
COVERED_LIST_METHOD = "POST"

# The methods an item's and a list's routes serve whose use OPTIONS checks
# (`allowed_methods`), in DRF's order (``APIView.allowed_methods``, from
# ``http_method_names``): ``scrud_django.registration.resource_type_urls``.
# HEAD is GET's answer; OPTIONS is always allowed.
ITEM_METHODS = ("GET", "PUT", "DELETE")
LIST_METHODS = ("GET", "POST")


# The methods `allowed_methods` lists without checking them: HEAD with GET,
# OPTIONS always.
DERIVED_METHODS = ("HEAD", "OPTIONS")

# The methods whose preconditions scrudful does not evaluate
# (``scrudful._adapter.NO_PRECONDITION_METHODS``): their answer is no
# representation of the item (`item_preconditions`).
NO_PRECONDITION_METHODS = frozenset({"CONNECT", "OPTIONS", "TRACE"})


def served_methods(resource_type, *, item: bool) -> tuple[str, ...]:
    """The methods the route of `resource_type` serves (`item`: its detail
    route, else its list): a computed type (``TypeOptions.compute``, by its
    IRI) serves ``GET`` only; a type whose ``TypeOptions.methods`` are set,
    those of `ITEM_METHODS` or `LIST_METHODS`, then of `DERIVED_METHODS`,
    that they name; any other `ITEM_METHODS` or `LIST_METHODS`."""
    options = type_options(resource_type.type_uri)
    if options.compute is not None:
        return ("GET",)
    route = ITEM_METHODS if item else LIST_METHODS
    if options.methods is not None:
        return tuple(
            method for method in route + DERIVED_METHODS if method in options.methods
        )
    return route


# The order of the methods ``Allow`` lists, as scrudful's ``allow_value``
# orders them (its ``METHOD_KEYS``).
ALLOW_ORDER = ("GET", "PUT", "POST", "DELETE", "OPTIONS", "HEAD", "PATCH", "TRACE")


def route_allow(resource_type, *, item: bool) -> tuple[str, ...]:
    """The methods ``Allow`` lists for the route of `resource_type` (`item`:
    its detail route, else its list), as the 405 of a method the route does
    not serve carries it (RFC 9110, section 15.5.6): `served_methods`, with
    ``HEAD`` if and only if ``GET`` is served (HEAD is answered as GET, so a
    ``methods`` naming ``HEAD`` alone lists none) and ``OPTIONS`` always, in
    `ALLOW_ORDER`."""
    methods = set(served_methods(resource_type, item=item)) - {"HEAD"}
    methods.add("OPTIONS")
    if "GET" in methods:
        methods.add("HEAD")
    return tuple(method for method in ALLOW_ORDER if method in methods)


def _as_method(request, method):
    """`request` itself when its method is `method`, else a shallow copy of
    it whose method is (as `as_get` copies it)."""
    if request.method == method:
        return request
    clone = copy.copy(request)
    clone.method = method
    return clone


def _options_copy(request, method):
    """A shallow copy of `request` whose method is `method` and whose
    ``META["REQUEST_METHOD"]`` is ``"OPTIONS"``: the copy on which scrudful
    checks one method of an OPTIONS for ``Allow`` (``access.checks_allow``),
    whose PUT or POST is checked without a body (`allowed_methods`; and
    `load_for_read` given no body)."""
    clone = copy.copy(request)
    clone.method = method
    clone.META = {**request.META, "REQUEST_METHOD": "OPTIONS"}
    return clone


def readable_content(
    read, content, requirement: Requirement | Sequence, *, permission=None
):
    """Whether the resource's `content` is readable by `read` (a GET of the
    detail route): the grants (`readable_by_grants`, ``http.GET`` on each
    leaf's type; with `permission`, `grants_allow` for it instead) **and**
    the object checks a list asks (`readable_by_object_checks`, each
    ``AnyOf`` option asking its request checks of `read` first, as DRF's
    ``|`` answers a GET), with ``scrud_workflow`` refusing
    (`_not_checking_write`): it never makes an object readable.

    `requirement` is taken through `Requirement.of`: one that asks no
    grants (empty, or hooks only) is ``ImproperlyConfigured``: it would read
    as readable by anyone."""
    requirement = Requirement.of(requirement, caller="readable_content")
    # A GET of the detail route: an option's request check passes what it
    # cannot decide to its object checks, which follow (`check_request`).
    with checking_item_request():
        return _readable_content(
            read,
            content,
            requirement,
            permission=permission,
            request_checks=True,
        )


def _readable_content(
    read, content, requirement, *, grants=True, permission=None, request_checks=False
):
    """`readable_content` without its guard: the DRF views'
    (``ListValidatorsMixin.object_readable``), whose requirement is empty or
    hooks only for a view with no ``IsAuthorized``, which then reads as
    readable, as scoped-rbac's ``is_readable`` has it (a refusal by its
    other permissions stays a 403). Their object checks ask no request
    check (`request_checks`, the facade's). `content` is stored: a condition
    reads it as stored (`reading_stored`), whatever write the request
    makes."""
    with _not_checking_write(), reading_stored(read):
        if grants:
            if permission is None:
                allowed = readable_by_grants(requirement, read, content)
            else:
                allowed = grants_allow(requirement, read, content, permission)
            if not allowed:
                return False
        return readable_by_object_checks(
            requirement, read, content, request_checks=request_checks
        )


def object_readable(
    request, resource_type, obj: Resource, requirement: Requirement | Sequence
) -> bool:
    """Whether `obj` (a `Resource` of `resource_type`) is readable by
    `request`'s user, as a GET of its detail route has it, whatever the
    request's method (`as_get`): `readable_content` of its content. Tells a
    404 from a 403 (`load_for_read`)."""
    return readable_content(as_get(request), content_of(obj), requirement)


def item_refusal_shows_reasons(
    resource_type, pk, readable: Callable[[Resource], bool]
) -> bool:
    """Whether a refusal (401 or 403) of a request to the item `pk` of
    `resource_type` may carry its ``reasons``, the messages of the
    requester's conditions that refused it: only when the item exists (a
    `pk` that is no key does not), is not stored in a reserved context, and
    `readable` holds of it, the front end's readability of the item for the
    requester as a GET of its detail route has it (`object_readable`, or the
    DRF view's). Whoever may not read it must not learn what the conditions
    ask of it (spec 2026-12-06 §4: a reason would reveal content the
    requester may not read), as the UI shows them no condition's message
    (``scrud_django.ui.authz.refusal_messages``).

    The row is read as the router reads it, unlocked: a refused request
    never waits for the lock or holds it. Call it before the answer marks
    the request's transaction for rollback (DRF's exception handler does),
    after which no query can run."""
    queryset = Resource.objects.filter(resource_type=resource_type)
    return refusal_shows_reasons_of(queryset, {"pk": pk}, readable)


def refusal_shows_reasons_of(queryset, lookup: Mapping, readable) -> bool:
    """`item_refusal_shows_reasons` of the object of `queryset` that
    `lookup` (``{field: value}``) names, any model's (an own model's,
    ``scrud_django.drf.mixins.GenericViewMixin``): ``False`` when there is
    none (a value the field cannot take, or a lookup the queryset cannot
    filter by, included: told nothing), or it is stored in a reserved
    context; else whether `readable` holds of it."""
    try:
        obj = queryset.get(**lookup)
    except (
        ObjectDoesNotExist,
        MultipleObjectsReturned,
        FieldError,
        TypeError,
        ValueError,
        ValidationError,
    ):
        return False
    if access.stored_in_reserved_context(obj):
        return False
    return bool(readable(obj))


@contextmanager
def item_refusal(request, resource_type, pk, requirement: Requirement | Sequence):
    """The block in which `request` to the item `pk` of `resource_type` is
    checked (and written): a refusal (``access.AccessDenied``, 403 or 401)
    leaving it carries its ``reasons`` only when the requester may read the
    item (`item_refusal_shows_reasons`, with `object_readable` of
    `requirement`); for anyone else it is raised again without them (its
    class and message kept, `refusals.without_reasons`), as the DRF routes
    withhold them (``scrud_django.drf.exceptions.reasons_withheld``). A
    front end wraps an item route's checks and write in it (the ninja
    routes, the UI's item pages and the studio's answers). A refusal
    without reasons, any other error, and a refusal on the copy ``Allow``
    checks a method on (``access.checks_allow``: never answered), pass as
    they are."""
    try:
        yield
    except access.AccessDenied as exc:
        if access.checks_allow(request):
            raise
        if exc.reasons and not item_refusal_shows_reasons(
            resource_type,
            pk,
            lambda obj: object_readable(request, resource_type, obj, requirement),
        ):
            raise refusals.without_reasons(exc) from exc
        raise


def found_item(resource_type, obj: Resource) -> Resource:
    """`obj`, the item an item's lookup found, with `resource_type` (the
    type the front end read) cached on it when it is of it, so it is not
    read again; ``Http404`` for one stored in a context reserved once
    normalised (``access.stored_in_reserved_context``), as scoped-rbac
    answers it, before any check."""
    if obj.resource_type_id == resource_type.pk:
        Resource.resource_type.field.set_cached_value(obj, resource_type)
    if access.stored_in_reserved_context(obj):
        raise Http404
    return obj


def check_grants_in_each_context(request, content, requirement, permission) -> None:
    """Refuse (``access.AccessDenied``) the resource's `content` unless the
    grants allow `permission` on it, each context read as the resource is
    there (`grants_allow`), unless every leaf of `requirement` asks them so
    itself (`asks_grants_itself`: a leaf of a trusted class whose
    ``reads_each_context`` is true) or is a type's hooks (`is_hook`). Object
    checks only narrow; a leaf of any other class gets the grants asked
    beside it, whatever it says."""
    if all(
        asks_grants_itself(leaf) or is_hook(leaf)
        for leaf in requirement_leaves(requirement)
    ):
        return
    if not grants_allow(requirement, request, content, permission):
        # Its reasons, as `grants_allow` read the grants (deferred).
        raise access.AccessDenied(
            reasons=lambda: refusal_reasons_in_context(
                request, permission, content, resource_contexts(content)
            )
        )


def _object_permitted(request, resource_type, content, requirement, *, body=None):
    """Whether `requirement` allows `request` on the resource's `content`:
    every entry's ``has_object_permission``, an ``AnyOf`` allowing through
    any option each of whose entries allows the request first
    (``has_permission``, `option_allows_request`), as DRF's ``|`` asks
    them; then the grants in each context (`check_grants_in_each_context`).
    An option's request check reads `body` (the parsed body of a PUT or
    POST, as the route's request check, `check_request`, reads it); without
    one, a PUT or POST is checked as ``Allow`` checks it (`_options_copy`),
    as `load_for_read` checks it given none: whether the requester may write
    in some context, which does not pair an option's request check of the
    body with its object check as DRF's ``|`` does, so a write loaded
    without its body is paired again by `validate_write` (`update`), given
    the body. A leaf's ``PermissionDenied``
    refuses; its ``Http404`` is raised, as is any other access error of a
    request check (a body naming a reserved context, 400)."""
    permission = Permission(
        access.action_iri_for(request.method), resource_type.type_uri
    )
    if body is None and request.method in BODY_METHODS:
        asked = _options_copy(request, request.method)
    else:
        asked = request

    def meets(entry):
        if isinstance(entry, AnyOf):
            return any(
                option_allows_request(option, asked, body)
                and all(meets(e) for e in option)
                for option in entry.options
            )
        return entry.has_object_permission(request, content)

    try:
        # An item's object check: an option's request check passes what it
        # cannot decide to the option's object checks, which follow, as on
        # the route (`check_request`).
        with checking_item_request():
            if not all(meets(entry) for entry in requirement):
                return False
        check_grants_in_each_context(request, content, requirement, permission)
    except access.AccessDenied as exc:
        refusal = exc  # `exc` is unbound when the except clause ends.
        access.record_reasons(request, lambda: refusal.reasons)
        return False
    except PermissionDenied:
        return False
    return True


def check_object(
    request,
    resource_type,
    obj: Resource,
    requirement: Requirement | Sequence,
    *,
    covered,
    body: Mapping | None = None,
):
    """The object check of `request` on `obj`, as the detail route asks it
    (``check_object_permissions``): run with ``scrud_workflow`` allowing when
    the workflow check covers the write (`covered`, `authorizing_write`). An
    ``AnyOf`` option asks its request checks first, with `body`
    (`_object_permitted`). A refusal of an object `object_readable` refuses
    is ``Http404``; of a readable one, ``access.AccessDenied``.
    `requirement` is taken through `Requirement.of`: one that asks no
    grants (empty, or hooks only) is ``ImproperlyConfigured``: it would
    allow anyone.

    It asks no top-level request check (DRF's ``check_permissions``): a
    caller runs `check_request` first, as `load_for_read` and
    `validate_write` do."""
    requirement = Requirement.of(requirement, caller="check_object")
    with authorizing_write(request, covered=covered):
        permitted, reasons = _decided_with_reasons(
            request,
            lambda: _object_permitted(
                request, resource_type, content_of(obj), requirement, body=body
            ),
        )
    if permitted:
        return
    if not object_readable(request, resource_type, obj, requirement):
        raise Http404
    raise access.AccessDenied(reasons=reasons)


def stored_write_decision(request, resource_type, content: Mapping) -> Decision:
    """What the object check of a PUT (`request`, carrying the user) would
    decide on the stored `content` of a resource of `resource_type`, three
    valued. `request` must be a PUT: the type's hook leaf (`HookLeaf`) asks
    its ``checks`` of a write only, skipping them for a safe method
    (``core.types.SAFE_METHODS``). ``DENIED`` when one of the type's hooks
    (each `is_hook` leaf of `requirement_for`: its ``object_checks``, and
    its ``checks`` in each context the content is stored in) refuses, by
    returning anything but ``True`` or raising a refusal (`REFUSALS`), as
    the route's ``has_object_permission`` asks them; else the grants' decision for
    ``http.PUT`` on the type in the content's contexts
    (`decision_in_contexts`, each context reading the content as it is
    there), ``UNDETERMINED`` where a condition cannot be decided.

    A type's requirement is its `GrantsLeaf` and, when it has hooks, its
    `HookLeaf`, with no ``AnyOf``: the two things `_object_permitted` asks.
    Each context's grants are decided by `decision_in_context`, which the
    grants leaf's object check (``GrantsLeaf.has_context_permission``) also
    decides by: one decision, shared with the route.
    It sets no marks: the caller runs it under the facts and the write's
    marks the route's object check reads (as `check_object` runs it under
    `authorizing_write`)."""
    for leaf in requirement_leaves(requirement_for(resource_type)):
        if not is_hook(leaf):
            continue
        try:
            if not leaf.has_object_permission(request, content):
                return Decision.DENIED
        except REFUSALS:
            return Decision.DENIED
    permission = Permission("http.PUT", resource_type.type_uri)
    return decision_in_contexts(
        request, permission, content, resource_contexts(content)
    )


def load_for_read(
    request,
    resource_type,
    pk,
    *,
    requirement: Requirement | Sequence,
    method: str,
    lock_using: str | None = None,
    body: Mapping | None = None,
    request_checked: bool = False,
) -> Resource:
    """The resource `pk` of `resource_type`, looked up and checked for a
    `method` request (every method's lookup, not only a read's), as the
    detail route answers it (``initial()``, then ``get_object()``). A front
    end given a body runs `scrud_django.core.bodies.check_body` on it
    first, as DRF answers a malformed body 400 before any 403:

    - first, before any lookup, the request check of the item's route for
      `method` (`check_request`), with `body`, the parsed body of a PUT (or
      of any method `BODY_METHODS` names): its refusal is
      ``access.AccessDenied`` whether `pk` exists or not, so that it tells
      nothing of it. Without a `body` a PUT is checked as ``Allow`` checks
      it (`allowed_methods`, on a body-less copy, `_options_copy`): whether
      the requester may PUT in some context; the body's contexts are then
      the caller's to check (`validate_write` asks them, then the post-save
      check), and so is pairing an ``AnyOf`` option's request check of the
      body with its object check, as DRF's ``|`` does (`validate_write`
      asks the object check again with the body, `check_object`);
    - then a `method` the type does not serve (``TypeOptions.methods``) is
      refused (`scrud_django.core.writes.refuse_unserved`, 405, with the item
      route's ``Allow``: `route_allow`); DRF's view and the ninja routes
      answer it before any authorization (follow-up
      ``core-unserved-order``);
    - missing, or a `pk` that is no key, it is ``Http404``; so is one stored
      in a context reserved once normalised (`found_item`, which caches the
      type on it). The lookup is not narrowed by readability, as the DRF
      route's is not (a resource's contexts are rows, not a column, so
      scoped-rbac's detail scope keeps it): the object check decides, which
      no ``SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]`` caps;
    - the object check for `method` (`check_object`) runs with
      ``scrud_workflow`` allowing for the PUT of the update action, which
      the workflow check covers (`COVERED_ITEM_METHOD`), and refusing for
      any other method;
    - a refusal of an unreadable object is ``Http404``, of a readable one
      ``access.AccessDenied``.

    With `lock_using`, the row is read on that database with
    ``select_for_update()`` (call it inside a transaction there), after the
    ``WorkflowPolicy`` type lock when `resource_type` is ``WorkflowPolicy``
    or ``WorkflowPolicyRevision``
    (`scrud_django.registration.lock_if_workflow_policy`), as every write of
    either takes them: a policy's row locked first deadlocks with another
    writer holding the type lock and waiting for the row. Else the row is
    read as the router reads.

    With `request_checked`, the caller asked the request check itself
    (`check_request` of `request` on the item route, with `body`) before
    the checks DRF's ``initial()`` asks after it (a UI page's prefix and
    headers, `scrud_django.ui.pages`): it is not asked again; everything
    after it is.

    `requirement` is taken through `Requirement.of`: one that asks no
    grants (empty, or hooks only) is ``ImproperlyConfigured``, before any
    lookup: it would let anyone load any resource."""
    requirement = Requirement.of(requirement, caller="load_for_read")
    if not request_checked:
        if body is None and method in BODY_METHODS:
            checked = _options_copy(request, method)
        else:
            checked = _as_method(request, method)
        # The object check follows, below: what it cannot decide yet, it
        # defers to it.
        with checking_item_request():
            check_request(
                checked, resource_type, requirement, list_route=False, body=body
            )
    # A HEAD is served where a GET is.
    refuse_unserved(resource_type, "GET" if method == "HEAD" else method, item=True)
    queryset = Resource.objects.filter(resource_type=resource_type)
    if lock_using is not None:
        lock_if_workflow_policy(resource_type, lock_using)
        queryset = queryset.using(lock_using).select_for_update()
    try:
        obj = queryset.get(pk=pk)
    except (Resource.DoesNotExist, TypeError, ValueError, ValidationError):
        # DRF's get_object_or_404: a pk that is no key is missing too.
        raise Http404 from None
    found_item(resource_type, obj)
    if body is not None and method == request.method and _writes_a_body(request):
        # The content before the write, for its object check and every
        # check after it (`core.facts`).
        record_write(
            request,
            stored=content_of(obj),
            type_iris=(resource_type.type_uri,),
            pk=obj.pk,
        )
    check_object(
        _as_method(request, method),
        resource_type,
        obj,
        requirement,
        covered=method == COVERED_ITEM_METHOD,
        body=body,
    )
    return obj


def item_validators(obj: Resource) -> tuple[str, datetime]:
    """`obj`'s ``(etag, last_modified)``: its ``etag`` (unquoted) and
    ``modified_at``, as ``ScrudfulMeta`` gives scrudful."""
    return (obj.etag, obj.modified_at)


def item_read(request, resource_type, obj: Resource) -> tuple[Mapping, str, datetime]:
    """``(content, etag, last_modified)`` of `obj` (of `resource_type`, loaded
    for `request` by `load_for_read`) as its reader gets it, as the detail
    route answers a GET: the content and ETag (unquoted) the type's
    ``TypeOptions.read_view`` gives (a UI branch version narrowed to the
    items its reader may read), else its stored ones (`content_of`,
    `item_validators`), and its ``modified_at``."""
    content, etag = read_view(request, resource_type, obj)
    return content, etag, obj.modified_at


def _item_preconditions_result(
    request, *, etag, last_modified, method
) -> ConditionalResult | None:
    method = method.upper()
    if method in NO_PRECONDITION_METHODS:
        return None
    return evaluate_preconditions(
        method,
        precondition_headers(request),
        etag=None if etag is None else quote_etag(etag),
        last_modified=http_timestamp(aware(last_modified)),
        exists=True,
        require_precondition=True,
    )


def item_preconditions(
    request,
    *,
    etag: str | None,
    last_modified: datetime | None,
    method: str,
) -> int | None:
    """The status a request of `method` to an item route answers for its
    preconditions (``If-Match``, ``If-Unmodified-Since``,
    ``If-None-Match``, ``If-Modified-Since`` of `request`), against the
    item's `etag` (unquoted) and `last_modified` (`item_read`'s), as
    scrudful's DRF viewset evaluates them on the detail route
    (``scrudful.conditional.evaluate_preconditions`` of an existing
    resource, `require_precondition`): ``None`` to proceed, else 304 (a GET
    or HEAD whose ``If-None-Match`` or ``If-Modified-Since`` matches), 412
    (a precondition that fails), 428 (a PUT, PATCH or DELETE without
    ``If-Match`` or ``If-Unmodified-Since``) or 400 (a malformed
    ``If-Match`` or ``If-None-Match``). An OPTIONS (or TRACE, CONNECT) has
    none evaluated. `item_precondition_answer` gives the answer itself."""
    result = _item_preconditions_result(
        request, etag=etag, last_modified=last_modified, method=method
    )
    return None if result is None else result.status


def item_precondition_answer(
    request, *, etag: str | None, last_modified: datetime | None, method: str
) -> tuple[int, dict | list, dict[str, str]] | None:
    """``(status, body, headers)`` of the DRF item route's answer to a
    failed precondition (`item_preconditions` evaluates them; the answer is
    `scrud_django.core.errors.precondition_answer`'s: a 304 with its
    validators, or a 400, 412 or 428 as the route words it), else ``None``
    to proceed."""
    result = _item_preconditions_result(
        request, etag=etag, last_modified=last_modified, method=method
    )
    return None if result is None else precondition_answer(request, result)


def item_link_targets(
    request, resource_type, *, namespace: str | None = None
) -> tuple[str | None, str | None]:
    """The targets of `item_links`: the URL of `resource_type`'s schema and
    of its JSON-LD context (each ``None`` when the type has none), as
    ``ScrudfulMeta`` gives scrudful its links: absolute against `request`,
    within the URL namespace it was resolved under. Without a request (a
    link described, as scrudful builds its HTTP Schema Resource), the paths
    of scrud's own routes, within `namespace` first (that of the API
    describing them; `scrud_django.core.urls.absolute_reverse`)."""
    return (
        get_schema_uri_for(resource_type, request, namespace),
        get_context_uri_for(resource_type, request, namespace),
    )


def item_links(request, resource_type) -> list[str]:
    """The Link values of a resource of `resource_type` that ``ScrudfulMeta``
    produces (`scrud_django.headers.get_link_values_for`): its schema
    (``rel="describedby"``) and its JSON-LD context, each absolute against
    `request`, either left out when the type has none."""
    return get_link_values_for(resource_type, request)


def _request_checks_pass(request, requirement, body=None):
    """Whether every entry of `requirement` (any option of an ``AnyOf``)
    allows ``has_permission(request, body)`` (`body` ``None``: a request
    check without a body). ``PermissionDenied`` refuses; any other error (an
    access error of the body, a 400) is raised.

    A type's hooks (a `HookLeaf`, of any subclass) are asked after the other
    entries, and outside the block the caller runs it in
    (`_not_checking_write`: ``scrud_workflow`` refuses there), as the DRF
    route asks them (``check_request_hooks``) once its own request check,
    run in ``write_checks``, is over."""

    def meets(entry):
        if isinstance(entry, AnyOf):
            return any(all(meets(e) for e in option) for option in entry.options)
        if isinstance(entry, HookLeaf):
            with _not_checking_write():
                return entry.has_permission(request, body)
        return entry.has_permission(request, body)

    hooks = [entry for entry in requirement if isinstance(entry, HookLeaf)]
    others = [entry for entry in requirement if not isinstance(entry, HookLeaf)]
    try:
        return all(meets(entry) for entry in others + hooks)
    except PermissionDenied:
        return False


def _as_list_requirement(requirement):
    """`requirement` as a list's GET asks its request checks: each leaf
    trusted to ask the grants (`_trusted`) as a `GrantsLeaf` of its type's
    list type (``collection_type_uri_for``), as DRF's ``IsAuthorized``
    names the collection type on the ``list`` action, and not its item
    type; any other entry (a type's hooks) as it is, ``AnyOf`` options
    included. A trusted leaf with a request check of its own
    (`_own_request_check`) is asked as it is too, beside the list grant:
    what it refuses beyond the grants stays refused."""

    def as_list(entry):
        if isinstance(entry, AnyOf):
            return [
                AnyOf(
                    tuple(
                        tuple(e for item in option for e in as_list(item))
                        for option in entry.options
                    )
                )
            ]
        if not _trusted(entry):
            return [entry]
        listed = GrantsLeaf(collection_type_uri_for(entry.type_iri))
        return [listed, entry] if _own_request_check(entry) else [listed]

    # Derived from a checked requirement: each trusted leaf stays one.
    return Requirement.unchecked(
        [e for entry in Requirement.unchecked(requirement) for e in as_list(entry)]
    )


def _writes_a_body(request) -> bool:
    """Whether `request` is a write whose body its checks read: a POST or
    PUT, not scrudful's body-less copy of an OPTIONS
    (``access.checks_allow``)."""
    return request.method in ("POST", "PUT") and not access.checks_allow(request)


def check_request(
    request,
    resource_type,
    requirement: Requirement | Sequence,
    *,
    list_route: bool,
    body: Mapping | None = None,
) -> None:
    """The request check of `request` on `resource_type`'s list
    (`list_route`) or item route, as the DRF route asks it before it looks
    anything up (``check_permissions``): ``access.AccessDenied`` unless

    - for a GET or HEAD of the list, every entry of `requirement` (any
      option of an ``AnyOf``) as the list asks it (`_as_list_requirement`:
      each grants leaf as a `GrantsLeaf` of its list type,
      ``collection_type_uri_for``, not its item type, as DRF names the
      collection type on the ``list`` action) allows ``has_permission`` of
      a GET copy (`as_get`) without a body: the list grant. A requester
      with the list grant and no item grant lists, an empty list once the
      item grants filter it, as on DRF;
    - for any other request (an item's, whatever its method; a POST to the
      list, a create), every entry of `requirement` allows
      ``has_permission(request, body)``: `body` is the parsed body, whose
      contexts a PUT or POST is checked in (``None`` is checked as a body
      that writes none, in the default context ``""``, unless `request` is
      the body-less copy ``Allow`` checks, ``access.checks_allow``).

    It decides: an undetermined decision (a condition reading ``stored``,
    ``null`` before the lookup) refuses, so a caller that looks the item up
    itself without its object check lets nothing through. A caller whose
    item's object check follows (`load_for_read`, `validate_write`,
    `scrud_django.core.writes.item_write_answer`, the ninja and UI item
    routes) asks it inside `checking_item_request`, where a `GrantsLeaf`
    passes a GET's, HEAD's, PUT's, PATCH's or DELETE's undetermined decision
    to that object check and, for a PUT, the workflow and post-save checks,
    each of which must allow, as the DRF route's ``ItemRequestDefers`` does.
    A create and a list defer nothing more than scoped-rbac does.

    The front end runs `scrud_django.core.bodies.check_body` on a write's
    body first: DRF answers a malformed body 400 before any 403.

    It runs with ``scrud_workflow`` allowing for the writes the workflow
    check covers (a POST to the list, `COVERED_LIST_METHOD`, and an item's
    PUT, `COVERED_ITEM_METHOD`) and refusing for any other, as the DRF
    route's ``write_checks``; but a type's hooks (each `HookLeaf`) are asked
    after the other entries and outside that block, where it refuses, as
    the DRF route asks them (``check_request_hooks``) once its
    ``write_checks`` is over (`_request_checks_pass`). A leaf's
    ``PermissionDenied`` refuses; another access error (a body naming a
    reserved context, 400) is raised.

    `requirement` is taken through `Requirement.of`: one that asks no
    grants (empty, or hooks only) is ``ImproperlyConfigured``: it would
    allow anyone."""
    requirement = Requirement.of(requirement, caller="check_request")
    if list_route and request.method in ("GET", "HEAD"):
        read = as_get(request)
        with authorizing_write(read, covered=False):
            allowed, reasons = _decided_with_reasons(
                read,
                lambda: _request_checks_pass(read, _as_list_requirement(requirement)),
            )
    else:
        if body is not None and _writes_a_body(request):
            # The write's facts, before its first check (`core.facts`), and
            # the types its checks name.
            record_write(
                request,
                proposed=body,
                type_iris=(
                    resource_type.type_uri,
                    *(
                        getattr(leaf, "type_iri", None)
                        for leaf in requirement_leaves(requirement)
                    ),
                ),
            )
        covered = COVERED_LIST_METHOD if list_route else COVERED_ITEM_METHOD
        with authorizing_write(request, covered=request.method == covered):
            allowed, reasons = _decided_with_reasons(
                request, lambda: _request_checks_pass(request, requirement, body)
            )
    if not allowed:
        raise access.AccessDenied(reasons=reasons)


def _decided_with_reasons(request, decide) -> tuple[bool, tuple[str, ...]]:
    """``(allowed, reasons)``: `decide`'s decision, and, when it refuses,
    the reasons its checks recorded (``access.record_reasons``, cleared
    first), read now: in the block the caller runs it in, whose facts the
    checks read (`scrud_django.core.refusals`)."""
    access.record_reasons(request, ())
    allowed = decide()
    reasons = () if allowed else access.recorded_reasons(request)
    access.record_reasons(request, ())
    return allowed, reasons


def allowed_methods(
    request,
    resource_type,
    obj: Resource | None,
    requirement: Requirement | Sequence,
    *,
    list_requirement: Requirement | Sequence | None = None,
    methods: Sequence[str] | None = None,
) -> list[str]:
    """The methods the ``Allow`` of the OPTIONS `request` lists, as the DRF
    route's (scrudful's ``_allowed_methods`` over ``ResourceViewMixin``)
    lists them for its requester, in its order (`ALLOW_ORDER`): of the item
    `obj` (a `Resource` of `resource_type`, as its lookup found it), or of
    the list for ``None``.

    1. Each method the route serves (`methods`, by default
       `served_methods`: GET alone for a computed type) is
       checked with the request checks (``has_permission``) of `requirement`
       on a body-less copy of `request` with that method (`_options_copy`),
       ``scrud_workflow`` allowing for the PUT of an item and the POST of
       the list (the workflow check covers them). They name the item's type,
       as the DRF route's do, but for the list's GET, whose are those of
       `list_requirement` (by default a `GrantsLeaf` of the type's list
       type, ``collection_type_uri_for``): the DRF route names the list's
       type for its ``list`` action only. An item's pass an undetermined
       decision, as its route's request check does (`check_request`): step
       2 decides.
    2. Only when one passed, for an item: the object is as the first method
       that passed loads it (``Http404`` for one stored in a reserved
       context, `found_item`), and each method that passed is checked
       against it (`check_object`, covered as in `load_for_read`). The first
       one's ``Http404`` (an object it cannot read) is raised: it is the
       OPTIONS's answer, as a GET's would be. Another's refuses only it, as
       does any ``access.AccessDenied``.

    `methods` are upper-cased and checked in `ALLOW_ORDER` (a method not
    in it after those, in the order given), so the answer does not depend on
    the caller's order or case.

    OPTIONS is always listed, and HEAD with GET. The item is given already
    loaded: on the DRF route a requester refused every method gets ``Allow:
    OPTIONS`` whether the object exists or not (nothing is loaded then),
    which a caller that answers a missing item with a 404 before calling
    this does not reproduce: a front end given the key calls
    `allowed_methods_for`, which looks the item up only once a method passed.

    `requirement` (and a given `list_requirement`) is taken through
    `Requirement.of`: one that asks no grants (empty, or hooks only) is
    ``ImproperlyConfigured``: it would list every method for anyone."""
    requirement = Requirement.of(requirement, caller="allowed_methods")
    if list_requirement is not None:
        list_requirement = Requirement.of(list_requirement, caller="allowed_methods")
    checked = _checked_methods(resource_type, methods, item=obj is not None)
    copies = {method: _options_copy(request, method) for method in checked}
    allowed = _request_allowed(
        copies, resource_type, requirement, list_requirement, item=obj is not None
    )
    return _allowed_methods(resource_type, obj, requirement, checked, copies, allowed)


def _allowed_methods(
    resource_type,
    obj: Resource | None,
    requirement: Requirement,
    checked: tuple[str, ...],
    copies: dict,
    allowed: dict[str, bool],
) -> list[str]:
    """Step 2 of `allowed_methods`, given step 1's answer (`allowed`, by
    method, of the methods `checked` on their `copies`): each method's
    request check is asked once, whether `allowed_methods` or
    `allowed_methods_for` asked it. `allowed` is updated."""
    loader = next((method for method in checked if allowed[method]), None)
    if obj is not None and loader is not None:
        found_item(resource_type, obj)
        for method in checked:
            if not allowed[method]:
                continue
            try:
                check_object(
                    copies[method],
                    resource_type,
                    obj,
                    requirement,
                    covered=method == COVERED_ITEM_METHOD,
                )
            except Http404:
                if method == loader:
                    raise
                allowed[method] = False
            except access.AccessDenied:
                allowed[method] = False
    allowed["HEAD"] = allowed.get("GET", False)
    allowed["OPTIONS"] = True
    return [method for method in ALLOW_ORDER if allowed.get(method)]


def _checked_methods(resource_type, methods, *, item: bool) -> tuple[str, ...]:
    """The methods whose use OPTIONS checks, upper-cased, in `ALLOW_ORDER`
    (a method not in it after those, in the order given): `methods`, by
    default those the route serves (`served_methods`) but `DERIVED_METHODS`,
    which are not checked."""
    if methods is None:
        methods = [
            method
            for method in served_methods(resource_type, item=item)
            if method not in DERIVED_METHODS
        ]
    upper = dict.fromkeys(method.upper() for method in methods)
    return tuple(
        [method for method in ALLOW_ORDER if method in upper]
        + [method for method in upper if method not in ALLOW_ORDER]
    )


def _request_allowed(
    copies, resource_type, requirement, list_requirement, *, item: bool
) -> dict[str, bool]:
    """Whether the request check of each method allows it, by method: on its
    body-less copy (`copies`, by method, `_options_copy`), as step 1 of
    `allowed_methods` asks it (the list's GET with `list_requirement`, by
    default a `GrantsLeaf` of the type's list type)."""
    if item:
        covered = COVERED_ITEM_METHOD
        requirements = {}
    else:
        covered = COVERED_LIST_METHOD
        if list_requirement is None:
            list_requirement = Requirement.of(
                [GrantsLeaf(collection_type_uri_for(resource_type.type_uri))],
                caller="allowed_methods",
            )
        requirements = {"GET": list_requirement}
    allowed = {}
    for method, copy_ in copies.items():
        with (
            authorizing_write(copy_, covered=method == covered),
            checking_item_request() if item else nullcontext(),
        ):
            allowed[method] = _request_checks_pass(
                copy_, requirements.get(method, requirement)
            )
    return allowed


def allowed_methods_for(
    request,
    resource_type,
    pk: str | None,
    requirement: Requirement | Sequence,
    *,
    list_requirement: Requirement | Sequence | None = None,
    methods: Sequence[str] | None = None,
) -> list[str]:
    """The methods the ``Allow`` of the OPTIONS `request` lists, as the DRF
    route answers it, given the key `pk` of the item (a path parameter, as
    it came) or ``None`` for the list, rather than the item loaded
    (`allowed_methods`, whose arguments the others are):

    1. each method's request check (step 1 of `allowed_methods`) runs
       first, before any lookup;
    2. a requester refused every method gets ``["OPTIONS"]`` whatever `pk`
       is: nothing is looked up, so the answer tells nothing of whether the
       item exists, as on the DRF route, which loads nothing then;
    3. else the item is looked up as `load_for_read` looks it up (``Http404``
       for a missing key or one that is no key), and step 2 of
       `allowed_methods` answers with it, without asking the request checks
       of step 1 again (``Http404`` for one stored in a reserved context or
       hidden from the first method allowed).

    For the list (`pk` ``None``) it is `allowed_methods` without an item.

    `requirement` (and a given `list_requirement`) is taken through
    `Requirement.of`: one that asks no grants (empty, or hooks only) is
    ``ImproperlyConfigured``, before any lookup."""
    requirement = Requirement.of(requirement, caller="allowed_methods_for")
    if list_requirement is not None:
        list_requirement = Requirement.of(
            list_requirement, caller="allowed_methods_for"
        )
    if pk is None:
        return allowed_methods(
            request,
            resource_type,
            None,
            requirement,
            list_requirement=list_requirement,
            methods=methods,
        )
    checked = _checked_methods(resource_type, methods, item=True)
    copies = {method: _options_copy(request, method) for method in checked}
    allowed = _request_allowed(
        copies, resource_type, requirement, list_requirement, item=True
    )
    if not any(allowed.values()):
        return ["OPTIONS"]
    try:
        obj = Resource.objects.filter(resource_type=resource_type).get(pk=pk)
    except (Resource.DoesNotExist, TypeError, ValueError, ValidationError):
        # DRF's get_object_or_404: a pk that is no key is missing too.
        raise Http404 from None
    # The request checks were asked above: they are not asked again.
    return _allowed_methods(resource_type, obj, requirement, checked, copies, allowed)
