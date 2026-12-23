"""The toolkit for an app's own Django models served through ninja: scrud's
workflow check, signals and workflow actions, composed with scoped-rbac's
ninja blocks.

`workflow_check` governs a model by the workflow policies of its type IRI
(stored ``WorkflowPolicy`` resources whose ``resource_type`` is the IRI, else
the settings default, as for scrud's own types) and returns a
`ModelWorkflow`, whose `ModelWorkflow.save_checked` a hand-written router's
create and update call in place of ``scoped_rbac.ninja.save_checked``, and
whose `ModelWorkflow.delete_checked` its delete calls. The router's request
and object checks run inside `ModelWorkflow.covering` (scoped-rbac's hooks
wrapped with `ModelWorkflow.covered`), so that a grant conditioned on the
``scrud_workflow`` operator allows the writes the workflow check covers, as
on scrud's resource routes.

Any other ninja route (a hand-written API's, such as a plain ``NinjaAPI``
serving a legacy version beside scrud's) writes the model through
`ModelWorkflow.write` and `ModelWorkflow.delete`, which make the RBAC checks
a scrud own-model route makes for that write (a create as a POST to the
list, an update as a PUT to the item, whatever the route's method) and then
the checked save or delete, raising the same errors, for the route to answer
in its own shapes.
"""

import contextlib
import contextvars
import copy
import functools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import ninja
import pydantic
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connections, router, transaction
from django.db.models import IntegerField, Model, QuerySet
from django.db.models.fields import AutoFieldMixin
from django.db.models.signals import post_save
from django.http import Http404
from scoped_rbac import access
from scoped_rbac.ninja import (
    authorize_write,
    default_contexts_from,
    request_json,
    resolve_user,
)
from scoped_rbac.ninja import save_checked as rbac_save_checked
from scoped_rbac.policy import Permission

from scrud_django.core import refusals
from scrud_django.core.authz import (
    _consume_workflow_mark,
    _not_checking_write,
    request_actor,
)
from scrud_django.core.decisions import same_transitions
from scrud_django.core.facts import (
    after_the_lookup,
    before_the_lookup,
    reading_stored,
    record_write,
    write_scope,
)
from scrud_django.core.requirements import (
    DEFERRING_ITEM_METHODS,
    decided_before_the_lookup,
)
from scrud_django.core.resources import (
    COVERED_ITEM_METHOD,
    COVERED_LIST_METHOD,
    refusal_shows_reasons_of,
)
from scrud_django.core.signals import (
    acting_as,
    acting_user,
    scrud_post_delete,
    scrud_post_save,
)
from scrud_django.core.transitions import (
    checked_save,
    contexts_of,
    govern,
    governing,
    log_overrides,
    transitions_between,
)
from scrud_django.core.versions import audit_as, audit_label, check_version_label
from scrud_django.core.workflow import Create, Update, authorizing_write
from scrud_django.core.workflow import workflow_check as check_write
from scrud_django.exceptions import (
    CheckedBodyMismatch,
    RequestFieldsInvalidError,
    errors_logger,
)

__all__ = ["ModelWorkflow", "workflow_check"]

#: The saves (``post_save``) made while a checked create's `save` runs, as
#: ``(sender, pk, created, using)``: ``None`` outside one. Per context, so a
#: concurrent request's saves are never recorded in another's.
_recorded_saves: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "scrud_django_recorded_saves", default=None
)


def _record_save(sender, instance, created, using, **kwargs):
    """``post_save``'s receiver: records the save in the checked create
    running in this context, if any."""
    recorded = _recorded_saves.get()
    if recorded is not None:
        recorded.append((sender, instance.pk, created, using))


post_save.connect(
    _record_save, weak=False, dispatch_uid="scrud_django.ninja.workflow._record_save"
)


@contextlib.contextmanager
def _recording_saves():
    """The block of a checked create's `save`: yields the list its saves
    (``post_save``) are recorded in, a new one, restoring the enclosing
    block's (a checked create nested in a save) when it ends."""
    recorded: list = []
    token = _recorded_saves.set(recorded)
    try:
        yield recorded
    finally:
        _recorded_saves.reset(token)


#: The message refusing a checked create that names a stored row's key.
_STORED_KEY_MESSAGE = (
    "A create cannot name the primary key of a stored row: leave it out, or "
    "choose a key no row has."
)
#: The message refusing a checked create or update naming a key its field
#: cannot take.
_INVALID_KEY_MESSAGE = "Not a valid primary key."
#: The message refusing a checked create naming a key the database assigns.
_ASSIGNED_KEY_MESSAGE = "The database assigns this key: leave it out."
#: The message refusing a checked update naming a key with another value
#: than the stored row's.
_CHANGED_KEY_MESSAGE = "A key cannot be changed."

#: A key a create's values name (`ModelWorkflow._named_keys`): the name
#: used, the value as the key field stores it, that field, and the models
#: whose rows it names.
_NamedKey = tuple[str, Any, Any, list[type[Model]]]


def _key_chain(model: type[Model]) -> list[type[Model]]:
    """`model` and, while its primary key is a multi-table parent link,
    the parent it links to, and so on: the models whose rows one key
    names (a child's row and its ancestors')."""
    chain = [model]
    pk = model._meta.pk
    while pk.remote_field is not None and pk.remote_field.parent_link:
        model = pk.remote_field.model
        chain.append(model)
        pk = model._meta.pk
    return chain


def _keep_stored_keys(obj: Model | None, current: Model, keys) -> None:
    """Give `obj`, an instance of `current`'s model, `current`'s value (the
    stored row's, as locked) of each key field in `keys` (an update's
    `ModelWorkflow._key_fields`) where `obj` holds the same key in another
    form (``"7"`` for ``7``, a UUID as its text: equal once prepared,
    `_prepared`), so that it holds the stored value as Django reads it
    back. That covers a key the values echo in another form and one
    Django derives from it in the save (a multi-table child's parent link,
    which ``_save_parents`` copies from the parent's key as given). A key
    `obj` holds with another value (one a route's `save` set itself) is
    left as it is: scoped-rbac's ``PrimaryKeyChanged`` refuses the model's
    own."""
    if not isinstance(obj, type(current)):
        return
    for field in keys:
        value = getattr(obj, field.attname)
        stored = getattr(current, field.attname)
        if value != stored and _prepared(field, value) == _prepared(field, stored):
            setattr(obj, field.attname, stored)


def _keeping_stored_keys(
    save: Callable[[], Model | None], instance: Model, current: Model, keys
) -> Callable[[], Model | None]:
    """An update's `save`, then `_keep_stored_keys` on what it saved (what
    it returns, or `instance` for ``None``, as scoped-rbac's
    ``SaveCheck.update`` reads it): a key the route's save set in another
    form than the field's (an echo, ``"7"`` for ``7``), or one Django
    derived from it, is held as given, which scoped-rbac's
    ``PrimaryKeyChanged`` compares with the stored primary key as it is
    (``"7" != 7``), after the save. Its row is written the same (Django
    prepares it as stored)."""

    def run():
        saved = save()
        _keep_stored_keys(instance if saved is None else saved, current, keys)
        return saved

    return run


@dataclass(frozen=True)
class ModelWorkflow:
    """The workflow of `model`, governed by the policies of the type `iri`:
    the content they read of an instance is ``state_of(instance)`` (`state`),
    its contexts ``contexts_for(instance)``. Built by `workflow_check`, for
    the API `label` (``None``: unversioned)."""

    iri: str
    model: type[Model]
    state_of: Callable[[Model], Mapping]
    contexts_for: Callable[[Model], Sequence[str]]
    label: str | None = None

    def state(self, obj: Model) -> Mapping:
        """``state_of(obj)``: the content the workflow policies read of `obj`.
        ``TypeError``, naming the model, when it is not a ``Mapping``."""
        found = self.state_of(obj)
        if not isinstance(found, Mapping):
            raise TypeError(
                f"The workflow state_of of {self.model._meta.label} ({self.iri}) "
                f"must return a Mapping, not {type(found).__name__}."
            )
        return found

    def _governing(
        self,
    ) -> tuple[Callable[[Model], Mapping], Callable[[Model], Sequence[str]]]:
        """The state and contexts functions a write of `model` is checked
        with, read at each write: the governing registration's
        (``core.transitions.governing``) for a workflow built for an API
        version, or of a model an API version governs (a hand-written API's
        beside versions), whatever this workflow's own are; else (an
        unversioned app, as before versions) its own `state` and
        `contexts_for`."""
        governed = governing(self.model, self.iri, versioned=self.label is not None)
        if governed is None:
            return self.state, self.contexts_for
        return governed.state_of, governed.contexts_for

    def covering(self, request, *, item: bool):
        """The block in which a request or object check of `request` (on an
        item route with `item`, else on the list route) runs: with the
        ``scrud_workflow`` operator allowing for the writes the workflow
        check covers, a POST to the list or a PUT to an item, and refusing
        for any other method (GET, HEAD, PATCH, DELETE), as scrud's resource
        routes decide it (``core.resources``' ``COVERED_LIST_METHOD`` and
        ``COVERED_ITEM_METHOD``, which ``check_request``, ``check_object``
        and ``allowed_methods`` use). For a PUT or POST, `save_checked` then
        authorizes the transition itself. Wrap the create's
        ``authorize_write`` in it; scoped-rbac's hooks take `covered`.

        A covered check is allowed on the promise that the workflow check
        follows: wrap only the checks of a POST to the list or a PUT to an
        item whose write goes through `save_checked`. A covered route that
        saves any other way lets those ``scrud_workflow`` grants write
        unchecked."""
        covered = COVERED_ITEM_METHOD if item else COVERED_LIST_METHOD
        return authorizing_write(request, covered=request.method == covered)

    def covered(
        self,
        hook: Callable[..., Any],
        *,
        item: bool,
        lookup: str = "pk",
        queryset: QuerySet | None = None,
    ) -> Callable[..., Any]:
        """`hook` (``(request, **params)``: scoped-rbac's ``rbac_load``, or
        the ``before`` of ``item_check`` or ``list_check``) run inside
        `covering` (on an item route with `item`). The hook's attributes
        (``rbac_load``'s ``contexts_from`` and ``post_save_checked``, which
        ``item_check(load=...)`` reads) are kept. scrudful's OPTIONS checks
        each method on a copy of the request with that method, so a PUT a
        ``scrud_workflow`` grant allows is listed in ``Allow``, as on the
        resource routes. As for `covering`: wrap only the hooks of routes
        whose POST or PUT writes through `save_checked`.

        On an item route, a refusal it raises carries its ``reasons`` (the
        messages of the requester's conditions that refused it) only when
        the requester may read the row the route names (the row of
        `queryset`, by default the model's base manager, whose `lookup`
        field is the `lookup` path parameter, as ``rbac_load`` reads it),
        as on scrud's resource routes (`told_to_readers`).

        On an item route, a GET, HEAD, PUT, PATCH or DELETE is decided as on
        scrud's resource item routes, though scoped-rbac's hooks make a
        strict request check (`_on_the_row`): the request check is asked
        first before the lookup (``stored`` and ``prior_states`` unknown),
        refusing outright there (403, a missing row's too). Decided there,
        `hook` runs as it is, its object check reading the row it loads as
        ``stored``. What it cannot decide (a condition reading ``stored``,
        or a field the request lacks: any field on a body-less request, one
        a PUT's body leaves out) is decided on the row the route names,
        read as above (pass the load's `queryset`): with none, `hook`
        answers with ``stored`` unknown in its checks
        (``core.facts.before_the_lookup``: a condition reading it refuses,
        and a refusal it makes is a 404, whatever row its own lookup
        finds); else `hook` runs with that
        row as ``stored`` and its fields (``to_cel()``; ``{}`` for a model
        that gives none) over the request check's resource, as scrud's
        object check reads them (``core.facts.after_the_lookup``; a PUT's
        body is ``proposed``), and a refusal it makes then is a 404 for a
        requester who may not read the row, as the object check hides it.
        This widens a conditional-only grant on fields the request lacks,
        as on scrud's item routes. The lookup is made in ``item_check``'s
        ``before``, which scrudful runs before ninja's throttles: a deferred
        request for a missing row is a 404 before any throttle counts it.
        A hook's PUT is checked in the contexts its body writes, read by the
        hook's ``contexts_from`` (``rbac_load``'s), else scoped-rbac's
        ``default_contexts_from``, keeping the row's when it writes none
        (``post_save_checked``).

        `lookup` must be a path parameter of the route, as the hook's own:
        an item route without one raises ``ImproperlyConfigured``, as does
        a hook that loads another row than the one `lookup` names."""

        def shows(request, params):
            if lookup not in params:
                return False
            return self._row_readable(request, queryset, lookup, params[lookup])

        contexts_from = getattr(hook, "contexts_from", default_contexts_from)

        @functools.wraps(hook)
        def run(request, *args, **kwargs):
            if item and lookup not in kwargs:
                raise ImproperlyConfigured(
                    f"{self.iri}'s covered item hook {hook!r} has no {lookup!r}"
                    " path parameter: pass covered() the lookup its hook makes"
                )
            told = (
                self.told_to_readers(request, lambda: shows(request, kwargs))
                if item
                else contextlib.nullcontext()
            )
            with told, self.covering(request, item=item):
                if not item or request.method not in DEFERRING_ITEM_METHODS:
                    return hook(request, *args, **kwargs)
                with _options_denials(request):
                    return self._on_the_row(
                        hook,
                        request,
                        args,
                        kwargs,
                        lookup=lookup,
                        queryset=queryset,
                        contexts_from=contexts_from,
                    )

        return run

    def _on_the_row(
        self, hook, request, args, kwargs, *, lookup, queryset, contexts_from
    ):
        """`covered`'s item `hook` (scoped-rbac's ``rbac_load``, or
        ``item_check``'s ``before``), whose request check never defers, run
        as scrud's item routes decide: the request check asked before the
        lookup (``core.requirements.decided_before_the_lookup``), and what
        it could not decide asked again, with the hook's own checks, on
        the row the route names (``core.facts.after_the_lookup``)."""
        resolve_user(request)
        permission = self._permission(request)
        content = None
        if request.method == "PUT" and not access.checks_allow(request):
            content = access.contexts_body(request_json(request))
            contexts, resource, written = access.request_contexts(
                request.method,
                content,
                access.call_contexts_from(
                    contexts_from, content, where=f"{request.method} of {self.iri}"
                ),
                put_keeps_context=True,
            )
        else:
            contexts, resource, written = [access.SOME_CONTEXT], None, False
        decided = decided_before_the_lookup(
            request, permission, contexts, resource, written=written
        )
        proposed = None if content is None else access.body_mapping(content)
        if decided:
            # Decided without `stored`: the hook asks it again (alike) and
            # looks the row up itself, its object check reading that row as
            # `stored` (a PUT's too, `proposed` its body). Nothing is
            # looked up here.
            with after_the_lookup(
                request, stored=None, proposed=proposed, type_iri=self.iri
            ):
                return hook(request, *args, **kwargs)
        row = self._looked_up(queryset, lookup, kwargs)
        if row is None:
            # Missing here: the hook answers what it would (its load's 404;
            # a write scrudful loads again once saved, ``None``), and a
            # refusal it makes without the row is a 404. Its checks read
            # `proposed` (the item's facts) and `stored` unknown
            # (`before_the_lookup`, innermost): a condition reading `stored`
            # is undetermined, so refused, whatever row its load finds
            # that this lookup did not (a narrower `queryset`).
            with (
                after_the_lookup(
                    request, stored=None, proposed=proposed, type_iri=self.iri
                ),
                before_the_lookup(request),
            ):
                try:
                    return hook(request, *args, **kwargs)
                except access.AccessDenied:
                    raise access.ObjectNotFound() from None
        state_of, contexts_for = self._governing()
        with after_the_lookup(
            request,
            stored=state_of(row),
            fields=access.cel_mapping(request, row),
            stored_contexts=contexts_of(contexts_for, row),
            proposed=proposed,
            pk=row.pk,
            type_iri=self.iri,
        ):
            try:
                loaded = hook(request, *args, **kwargs)
            except access.AccessDenied:
                # Refused on the row (its request check reads the row's
                # fields, as the object check does): 403 for a reader of
                # the row, else 404, as the object check hides it.
                if self.readable(request, row):
                    raise
                raise access.ObjectNotFound() from None
        if isinstance(loaded, Model) and loaded.pk != row.pk:
            # Its checks were decided on `row`, not on what it loaded (one
            # of another pk reads none of the item's facts): never served.
            raise ImproperlyConfigured(
                f"{self.iri}'s covered item hook {hook!r} loaded the row "
                f"{loaded.pk!r}, not the row {row.pk!r} its {lookup!r} lookup "
                "names: pass covered() the lookup and queryset its hook uses"
            )
        return loaded

    def _looked_up(self, queryset, lookup: str, params) -> Model | None:
        """The row of `queryset` (``None``: the model's base manager) whose
        `lookup` field is the `lookup` parameter of `params`; ``None`` when
        there is none (or the value is malformed) or it is stored in a
        reserved context (its column, or one its ``contexts_for`` gives),
        which is missing to every method."""
        if lookup not in params:
            return None
        rows = self.model._base_manager.all() if queryset is None else queryset.all()
        try:
            row = rows.get(**{lookup: params[lookup]})
        except (
            rows.model.DoesNotExist,
            rows.model.MultipleObjectsReturned,
            TypeError,
            ValueError,
            DjangoValidationError,
        ):
            return None
        if access.stored_in_reserved_context(row):
            return None
        _, contexts_for = self._governing()
        if any(access.is_reserved_context(c) for c in contexts_of(contexts_for, row)):
            return None
        return row

    def readable(self, request, obj: Model) -> bool:
        """Whether `request`'s user may read the row `obj` (``http.GET`` on
        the workflow's type in one of its contexts, read as stored), as
        scoped-rbac's object check tells a 404 from a 403. A grant
        conditioned on ``scrud_workflow`` never makes it readable."""
        _, contexts_for = self._governing()
        with _not_checking_write(), reading_stored(request):
            return access.may_read(
                request, self.iri, obj, contexts_of(contexts_for, obj)
            )

    def _row_readable(self, request, queryset, lookup: str, value) -> bool:
        """Whether the row of `queryset` (``None``: the model's base
        manager) whose `lookup` field is `value` exists, is stored in no
        reserved context and is `readable` by `request`'s user
        (`scrud_django.core.resources.refusal_shows_reasons_of`)."""
        rows = self.model._base_manager.all() if queryset is None else queryset.all()
        return refusal_shows_reasons_of(
            rows, {lookup: value}, lambda obj: self.readable(request, obj)
        )

    @contextlib.contextmanager
    def told_to_readers(self, request, shows: Callable[[], bool]):
        """The block of a check (or write) of a row: a refusal leaving it
        (``access.AccessDenied``) keeps its ``reasons`` only when `shows`
        says its requester may read the row (a reason would reveal what
        they may not read: spec 2026-12-06 §4), else it is raised again
        without them (`scrud_django.core.refusals.without_reasons`), as
        scrud's resource routes answer it
        (`scrud_django.core.resources.item_refusal`). A refusal on the copy
        ``Allow`` checks a method on, or without reasons, passes as it
        is."""
        try:
            yield
        except access.AccessDenied as exc:
            if access.checks_allow(request) or not exc.reasons:
                raise
            if not shows():
                raise refusals.without_reasons(exc) from exc
            raise

    def save_checked(
        self,
        request,
        *,
        instance: Model | None,
        values: Mapping[str, Any],
        save: Callable[[], Model],
        queryset: QuerySet | None = None,
        check_stored: Callable[[Model], None] | None = None,
    ) -> Model:
        """Write `values` (the validated body) by calling `save`, a create
        (`instance` ``None``) or an update of `instance` (the stored row, as
        the route loaded it), checked as a resource write is, in one
        transaction on the model's write database.

        For an update the row is first read again on that database with
        ``select_for_update()``, held until the write commits, as a fresh
        instance (the stored row); ``scoped_rbac.access.ObjectNotFound``
        (404) when it was deleted meanwhile. Every input of the workflow
        check is read from that stored row, never from `instance`: the
        prior state and contexts are ``state(stored)`` and
        ``contexts_for(stored)``, the proposed ones those of a copy of the
        stored row with `values` set, and the 404-or-400 choice of a
        refusal is made on the stored row in its stored contexts. So
        `state_of` and `contexts_for` see the row's stored fields and
        relations only: not a queryset annotation, a cached related object
        or a plain attribute (an ``rbac_contexts``, say) of the route's
        `instance`, nor a value the route set on it outside `values`. Of
        `instance`, the write takes `values` and `save` only. Once the
        workflow check has passed, `instance` is given the stored column
        values, and loses its cached related objects and prefetches, before
        `save` runs (a write refused before `save` leaves it as passed, one
        refused after it is rolled back in the database but not on
        `instance`; a write committed
        meanwhile is not reverted; an edit the route made to a cached
        related object is not saved through `instance`: save the relation
        itself).

        It makes no RBAC object check of its own: a route calling it
        authorizes the row itself (``scoped_rbac.ninja.rbac_load``, on the
        row as it loaded it, before the transaction). For an update, pass
        that object check as `check_stored` (a callable taking the stored
        row and raising, ``access.AccessDenied`` or ``ObjectNotFound``,
        to refuse): it is run on the stored row as read again under the
        lock, in the transaction, before the workflow check, so a write
        that moved the row between the route's load and the lock is
        checked where the row now is (``tests.own_models``' routes pass
        it; follow-up ``own-model-load-to-lock-race``). A refusal there
        leaves `instance` as passed, saves and sends nothing. A create
        (`instance` ``None``) has no stored row to run it on: passing
        `check_stored` with one is a ``TypeError``, before anything is
        checked or saved, never a check silently skipped. `write` makes
        that check itself. An update never writes another row through a
        key: after `check_stored`, before step 1, `values` naming a key
        (``pk``, the primary key's name or ``attname``, and for a
        multi-table child each ancestor's primary key and parent link, by
        name and ``attname``) with another value than the stored row's
        (``None`` included; compared as the field stores both, so a key
        echoed back is accepted in any form the field takes, ``"7"`` for
        ``7``, and the object `save` returns is given the stored value of
        each key it holds equal to the stored one in another form, a
        multi-table child's link Django copies from an echoed parent key
        included, which scoped-rbac's ``PrimaryKeyChanged`` compares as it
        is after the save) is refused with
        ``scrud_django.exceptions.RequestFieldsInvalidError`` (400, keyed by
        the name used), as is a key value the field cannot take: saving a
        child with another parent's key saves that parent's row at it, which
        scoped-rbac's ``PrimaryKeyChanged`` (the model's own primary key
        only) does not see for a child with a primary key of its own or a
        second parent. ``pk`` must hold each key Django's ``Model.pk``
        setter sets (the primary key and each parent's key whose link is
        not it). Then:

        1. the workflow check (``core.workflow.workflow_check``) of a
           `Create`, or an `Update` from ``state(stored)``, of
           ``state(<a copy of the stored row, or a new model instance, with
           values set>)``:
           a ``WorkflowRequirementUnmetError`` when a transition's
           requirements are unmet (#73), a ``WorkflowTransitionError`` (or a
           subclass) when it is invalid or not authorized, hidden
           (``HiddenWorkflowTransitionError``) for a requester who may not
           read the stored row (``http.GET`` on the IRI in its contexts,
           ``scoped_rbac.access.may_read``, the object check a GET of it
           gets);
        2. a create never updates a stored row (a save of an instance whose
           primary key is stored updates that row, which would skip the PUT
           object check, the readability check and the transition from its
           stored state). A create naming a key the database assigns
           (``pk``, or the primary key's name or ``attname``, a value not
           ``None``, of a model whose primary key, or whose multi-table
           root ancestor's, is an ``AutoField``, ``BigAutoField`` or
           ``SmallAutoField``; for a multi-table child, also an ancestor's
           primary key or a parent link, which a save copies onto the
           link, updating that ancestor's row; ``pk`` also names each
           parent's key Django's ``Model.pk`` setter sets, for a child with
           a primary key of its own or a second parent), stored or free, or
           a key value the field cannot take (``"abc"`` for an integer key,
           infinity, an integer outside the write database's column range
           for the field, or ``None`` for a key the save does not fill, a
           natural key or one with only a ``db_default``; ``None`` for an
           ``AutoField``-family key or one with a ``default``, which
           Django's save fills, names no key), is
           refused before any lookup and before step 1 reads the proposed
           state (which a `schema_out` state could not read):
           ``scrud_django.exceptions.RequestFieldsInvalidError`` (400, its
           ``errors`` keyed by the name `values` gave the key; a free
           assigned key would also take an id a PostgreSQL sequence gives
           later). After step 1, a key the client chooses (a natural key,
           or a primary key with a ``default`` the client may supply, such
           as a UUID) is looked up on the write database, on the model's
           row and each ancestor's: the same 400 when a row is stored, the
           same answer wherever that row is, and created when none is. The
           lookup takes no lock: a row a concurrent write stores with the
           key after it is caught by step 3 (the save updated it; the
           model's own row only, follow-up
           ``checked-create-mti-parent-race``) or by the database's unique
           constraint (the save's insert fails). A key given as a model
           instance (a parent link by its name) is the value Django's
           descriptor sets, the instance's value of the field the link
           targets, not its ``pk``. A composite primary key named as
           ``pk`` (a tuple) is looked up; named by its member fields it is
           not (follow-up ``checked-create-db-filled-keys``, as are
           primary keys the database fills by other means than an
           ``AutoField``-family field);
        3. ``scoped_rbac.ninja.save_checked`` of `save` (and `queryset`, what
           the saved object is read back through), whose post-save check
           requires the request to be marked workflow-authorized for this
           write (``authorizing_write``); the save is not logged as skipping
           the workflow check (``checked_save``). A create's object must be
           a row of the workflow's own model that its `save` inserted (a
           ``post_save`` of the model's concrete class with ``created`` for
           its key, sent in this write), else the write is rolled back:
           the same ``RequestFieldsInvalidError`` when `values` names its
           key and the save updated that row (a ``post_save`` of it without
           ``created``: a concurrent write stored it after the lookup),
           else ``CheckedBodyMismatch``, logged (the route's save updated a
           stored row of another key, inserted an instance of another
           model, a subclass included, or wrote without sending
           ``post_save``, as a queryset ``update`` or ``bulk_create`` does;
           a save that inserts the key `values` names so, or by a checked
           create of the same model nested in it, then saves that row again
           cannot be told from the concurrent write, and gets the 400).
           That check sees the workflow model's own
           row only, not an ancestor row a multi-table save updates (Django
           sends no signal for it): a route's `save`, a create's or an
           update's, must not set a parent link or a parent's key itself
           (follow-up ``checked-create-mti-parent-race``). A
           create is checked there in ``contexts_for(obj)``, where the row
           lands, even for an object with no ``rbac_context`` or
           ``rbac_contexts`` of its own (its contexts read from a
           relation), which scoped-rbac's own check skips: the request's
           method on the IRI must be allowed on it in one of them
           (``AccessDenied`` otherwise, rolled back);
        4. the checked values are saved, field by field as the field
           stores them (by ``==`` of the values the field prepares, so a
           JSON field's ``1``, ``1.0`` and ``true`` are one value: follow-up
           ``checked-write-json-equality``), and the transitions are the
           authorized ones: ``CheckedBodyMismatch``
           (rolled back) when a field `values` names holds another value
           in the object `save` returns (for an update, the row read back),
           compared as the field stores both (`_same_field_value`: an aware
           datetime at another offset, a decimal at another scale, is the
           same value; a value the database assigns, such as a create's
           primary key, is not compared), or
           when the transitions recomputed from the stored state to it
           (``core.transitions.transitions_between``) are not those the
           check authorized (``core.decisions.same_transitions``: it wrote
           something else the policies read, a ``Model.save`` override, say);
        5. ``scrud_post_save``, with the check's decision (``decision``),
           whose workflow actions run once the write commits. A context the
           check overrode (a superuser's write) is logged as an override
           (``log_overrides``). The save is checked: nothing is logged as
           skipping the workflow check.

        The request's user acts (``acting_as``) for the whole write, the
        receivers' saves included. `save` must return one instance of the
        model (``TypeError`` otherwise: a list of many is scoped-rbac's, not a
        workflow write).

        The state and contexts the check reads are this workflow's own
        `state` and `contexts_for`, unless it was built for an API version
        or its model is governed by one: then the governing registration's
        (`_governing`), the same through every version.

        Any failure rolls the write back and sends nothing. The request's
        workflow mark is removed however it ends. Returns what
        ``scoped_rbac.ninja.save_checked`` returns."""
        return self._save_checked(
            request,
            instance=instance,
            values=values,
            save=save,
            queryset=queryset,
            check_stored=check_stored,
        )

    def _save_checked(
        self,
        request,
        *,
        instance: Model | None,
        values: Mapping[str, Any],
        save: Callable[[], Model],
        queryset: QuerySet | None = None,
        check_stored: Callable[[Model], None] | None = None,
    ) -> Model:
        """`save_checked`: `check_stored` (the route's object check, or
        `write`'s) is run on an update's row as read again and locked
        (`_lock_current`'s fresh instance, not `instance`), in the write's
        transaction, before the workflow check. `instance` is given the
        stored values only once both checks have passed (`_take_stored`).
        `check_stored` with no `instance` (a create) is a ``TypeError``."""
        # An update's refusal tells its reasons only to a reader of the row
        # as stored (read again: the write rolled back).
        told = (
            contextlib.nullcontext()
            if instance is None
            else self.told_to_readers(
                request, lambda: self._row_readable(request, None, "pk", instance.pk)
            )
        )
        with told, write_scope(request):
            return self._checked_save(
                request,
                instance=instance,
                values=values,
                save=save,
                queryset=queryset,
                check_stored=check_stored,
            )

    def _checked_save(
        self, request, *, instance, values, save, queryset, check_stored
    ) -> Model:
        model = self.model
        try:
            # What it writes, for every check it makes (`core.facts`).
            record_write(request, proposed=dict(values), type_iris=(self.iri,))
            if check_stored is not None and instance is None:
                raise TypeError(
                    f"save_checked of {self.model._meta.label}: check_stored is "
                    "given for a create (instance None), which has no stored "
                    "row to check; pass it for an update only."
                )
            state_of, contexts_for = self._governing()
            db = router.db_for_write(model, instance=instance)
            # The request's user acts for the save and for what the
            # receivers of scrud_post_save save.
            with acting_as(request_actor(request)), transaction.atomic(using=db):
                # Every input of the workflow check comes from the row as
                # stored (`current`, read again under the lock), never from
                # the caller's instance: of it, only `values` and `save`.
                current = None
                named = []
                assigned = set()
                if instance is not None:
                    current = self._lock_current(instance, db)
                    # The row as stored before the write, for every check
                    # from here on (`core.facts`).
                    record_write(
                        request,
                        stored=state_of(current),
                        stored_contexts=contexts_of(contexts_for, current),
                        pk=current.pk,
                    )
                    if check_stored is not None:
                        check_stored(current)
                    # An update never writes another row through a key (a
                    # parent's, saved at the key named): refused, as is a
                    # key its field cannot take, before `state_of` reads
                    # the proposed instance.
                    self._refuse_changed_keys(values, current, db)
                else:
                    # A key the database assigns, or one its field cannot
                    # take, is refused before `state_of` reads the proposed
                    # instance (a `schema_out` state would raise on it).
                    named, assigned = self._named_keys(values, db)
                applied = model() if current is None else copy.copy(current)
                for name, value in values.items():
                    setattr(applied, name, value)
                if current is not None:
                    # A key echoed back in another form ("7" for 7) is the
                    # stored row's: the proposed instance holds it as stored.
                    _keep_stored_keys(applied, current, self._key_fields())
                proposed = state_of(applied)
                contexts_after = contexts_of(contexts_for, applied)
                if current is None:
                    prior = None
                    contexts_before = []
                    write = Create(proposed, contexts_after=contexts_after)
                else:
                    prior = state_of(current)
                    contexts_before = contexts_of(contexts_for, current)
                    write = Update(
                        prior,
                        proposed,
                        readable=lambda: access.may_read(
                            request, self.iri, current, contexts_before
                        ),
                        stored_pk=current.pk,
                        contexts_before=contexts_before,
                        contexts_after=contexts_after,
                    )
                decision = check_write(request, type_iri=self.iri, write=write)
                stored_pk = None if current is None else current.pk
                if current is not None:
                    # Every check before the save has passed: only now is
                    # `instance` given the stored values `save` builds on.
                    self._take_stored(instance, current)
                else:
                    # A create never updates a stored row (a save of an
                    # instance whose key is stored updates it, unchecked).
                    self._refuse_stored_key(named, db)
                with (
                    _recording_saves() as saves,
                    authorizing_write(
                        request,
                        covered=True,
                        authorized=True,
                        type_iri=self.iri,
                        stored_pk=stored_pk,
                    ),
                    checked_save(model),
                ):
                    obj = rbac_save_checked(
                        request,
                        self.iri,
                        instance=instance,
                        save=save
                        if current is None
                        else _keeping_stored_keys(
                            save, instance, current, self._key_fields()
                        ),
                        model=model,
                        contexts_for=contexts_for,
                        queryset=queryset,
                    )
                    if not isinstance(obj, model):
                        # scoped-rbac takes a list for a create of many
                        # objects; a workflow write is of one.
                        raise TypeError(
                            f"save must return one {model._meta.label}, not "
                            f"{type(obj).__name__} (save_checked writes one "
                            "object)."
                        )
                    if instance is None:
                        self._check_inserted(obj, named, saves, db)
                        self._recheck_created(request, obj, contexts_for)
                self._check_saved_body(
                    obj,
                    {name: v for name, v in values.items() if name not in assigned},
                    state_of=state_of,
                    contexts_for=contexts_for,
                    decision=decision,
                    prior=prior,
                    contexts_before=contexts_before,
                )
                log_overrides(decision, subject=f"{model._meta.label} pk {obj.pk}")
                scrud_post_save.send(
                    sender=model,
                    instance=obj,
                    update_fields=None,
                    using=db,
                    resource_type_uri=self.iri,
                    transition_data=decision.transition_data,
                    transition_error=decision.transition_error,
                    transitions=decision.transitions,
                    decision=decision,
                    user=decision.actor,
                    prior_content=decision.prior,
                    action="CREATE" if instance is None else "UPDATE",
                    api_label=decision.api_label,
                )
                return obj
        finally:
            _consume_workflow_mark(request)

    def _key_names(self) -> dict[str, tuple[Any, list[type[Model]]]]:
        """Each name a write's `values` may give a stored row's key by,
        to the field the value is a key of and the models whose rows it
        names: ``pk`` and the primary key's name and ``attname``, and, for a
        model with multi-table parents, each ancestor's primary key and
        each parent link (name and ``attname``). Saving a child with a
        parent's key (``id``, or the link, ``entry_ptr``) updates that
        parent's row (Django copies it onto the link and updates the
        parent), so a key names the row of its model and of every model up
        the chain of primary-key parent links (`_key_chain`)."""
        model = self.model
        names: dict[str, tuple[Any, list[type[Model]]]] = {
            "pk": (model._meta.pk, _key_chain(model))
        }

        def add(field, models):
            for name in (field.name, field.attname):
                names.setdefault(name, (field, models))

        for owner in (model, *model._meta.get_parent_list()):
            add(owner._meta.pk, _key_chain(owner))
            for parent, link in owner._meta.parents.items():
                if link is not None:
                    add(link, _key_chain(parent))
        return names

    def _key_fields(self) -> list:
        """The key fields `_key_names` names, each once: the primary key,
        and for a multi-table child each ancestor's primary key and each
        parent link."""
        fields = []
        for field, _ in self._key_names().values():
            if field not in fields:
                fields.append(field)
        return fields

    def _named_keys(
        self, values: Mapping[str, Any], db: str
    ) -> tuple[list[_NamedKey], set[str]]:
        """The keys `values` names (`_key_names`): each name used, its value
        as the key field stores it (a model instance as the value Django
        sets, `_instance_value`), that field, and the models whose rows it
        names; and the names `values` gives ``None`` for a key the save
        fills (the root of its chain has an ``AutoField``-family primary
        key, or one with a ``default``, which Django's
        ``get_pk_value_on_save`` gives a ``None`` key): no key named, as
        when `values` leaves it out, so the saved row is not compared with
        ``None`` there. ``RequestFieldsInvalidError`` (400) keyed by the name used,
        before any lookup, for a key the database assigns (the root of its
        chain, `_key_chain`, has an ``AutoField``, ``BigAutoField`` or
        ``SmallAutoField`` primary key: a create naming one, stored or
        free, would overwrite a row or, on PostgreSQL, take an id its
        sequence gives later) and for a value the key field cannot take
        (``"abc"`` for an integer key, or one no column of it holds on
        `db`, `_key_value`; ``None`` for a key the save does not fill, a
        natural key or one with only a ``db_default``, which no check
        before the save would otherwise refuse). A key
        the client chooses (a natural key, or a primary key with a
        ``default`` the client may supply) is named. ``pk`` names the
        primary key and each key Django's ``Model.pk`` setter also sets
        (`_pk_parent_keys`), each refused or named on its own: a child with
        a primary key of its own, created with ``pk`` set to a stored
        parent's key, would otherwise save that parent's row."""
        named = []
        assigned = set()
        for name, (field, models) in self._key_names().items():
            if name not in values:
                continue
            value = values[name]
            if isinstance(value, Model):
                value = _instance_value(field, value)
            # ``pk`` also sets each parent's key whose link is not the
            # primary key (Django's ``Model.pk`` setter): each is a key
            # named, refused or looked up on its own model's chain.
            keys = [(field, models)]
            if name == "pk":
                keys += self._pk_parent_keys()
            for key_field, key_models in keys:
                root = key_models[-1]._meta.pk
                by_database = isinstance(root, AutoFieldMixin)
                if value is None:
                    # Django's save fills an AutoField's key, or a key
                    # with a default (``get_pk_value_on_save``), given None.
                    if not (by_database or root.has_default()):
                        raise RequestFieldsInvalidError({name: [_INVALID_KEY_MESSAGE]})
                    assigned.add(name)
                    continue
                if by_database:
                    raise RequestFieldsInvalidError({name: [_ASSIGNED_KEY_MESSAGE]})
                named.append(
                    (
                        name,
                        _key_value(name, key_field, value, db),
                        key_field,
                        key_models,
                    )
                )
        return named, assigned

    def _pk_parent_keys(self) -> list[tuple[Any, list[type[Model]]]]:
        """The keys setting ``pk`` sets besides the primary key (Django's
        ``Model.pk`` setter, ``_set_pk_val``): for each direct multi-table
        parent whose link is not the primary key (a child with a primary
        key of its own, or a second parent), that parent's primary key
        field, with the models whose rows it names (`_key_chain`)."""
        model = self.model
        return [
            (link.target_field, _key_chain(parent))
            for parent, link in model._meta.parents.items()
            if link is not None and link != model._meta.pk
        ]

    def _refuse_changed_keys(
        self, values: Mapping[str, Any], current: Model, db: str
    ) -> None:
        """Before an update's workflow check (and before `state_of` reads
        the proposed instance): ``RequestFieldsInvalidError`` (400, keyed by
        the name used) when `values` names a key (`_key_names`) with a value
        its field cannot take, or with another value than `current`, the
        stored row as locked, holds: ``None`` included. Saving a
        multi-table child whose parent key is not its own primary key (a
        child with a primary key of its own, or a second parent's) with
        another parent key saves that parent's row at it, overwriting
        another row, which scoped-rbac's ``PrimaryKeyChanged`` (the model's
        own primary key only) does not see. Setting ``pk`` also sets each
        parent's key whose link is not the primary key (Django's
        ``Model.pk`` setter), so ``pk`` must hold each of those too. A key
        echoed back with its stored value (compared as the field stores
        both, a model instance as the value Django sets, `_instance_value`)
        is accepted; `_save_checked` then gives the proposed instance and
        the object the save returns `current`'s value of each key they hold
        in another form (`_keep_stored_keys`), which scoped-rbac's post-save
        check reads."""
        for name, (field, _) in self._key_names().items():
            if name not in values:
                continue
            fields = [field]
            if name == "pk":
                fields += [key_field for key_field, _ in self._pk_parent_keys()]
            value = values[name]
            for each in fields:
                stored = _prepared(each, getattr(current, each.attname))
                if _key_value(name, each, value, db) != stored:
                    raise RequestFieldsInvalidError({name: [_CHANGED_KEY_MESSAGE]})

    def _refuse_stored_key(self, named: list[_NamedKey], db: str) -> None:
        """Before a create's save: ``RequestFieldsInvalidError`` (400,
        keyed by the name the values gave it) when a key `named` holds
        (`_named_keys`, which `_save_checked` reads before the proposed
        state: the model's, or a multi-table ancestor's) is a stored row's,
        each looked up on `db`. The same answer wherever the row is,
        readable by the requester or not. A key no row has (a natural key
        the client chooses) is created. The lookup takes no lock (a found
        row is refused at once, and a missing one is no row to lock): it
        only gives the friendlier 400. A row a concurrent transaction
        inserts with the key between the lookup and the save is caught
        after the save, by `_check_inserted` (the save updated it; the
        model's own row only, follow-up ``checked-create-mti-parent-race``),
        or by the database's unique constraint (the save's insert fails)."""
        for name, value, _, models in named:
            for model in models:
                stored = model._base_manager.using(db).filter(pk=value)
                if list(stored.values_list("pk", flat=True)[:1]):
                    raise RequestFieldsInvalidError({name: [_STORED_KEY_MESSAGE]})

    def _check_inserted(
        self, obj: Model, named: list[_NamedKey], saves: list, db: str
    ) -> None:
        """After a create's save: `obj`, what it returned, must be a row
        the save inserted on `db` (a ``post_save`` of the model's concrete
        class, ``created``, with `obj`'s key, among `saves`). Otherwise it
        is refused, rolling the write back on `db`. When the save updated
        `obj`'s row (a ``post_save`` of the model's concrete class without
        ``created``, with `obj`'s key, on `db`) and a key in `named`
        (`_named_keys` of the values) is `obj`'s, the row was stored
        meanwhile (by a concurrent write, between `_refuse_stored_key`'s
        lookup and the save): the same ``RequestFieldsInvalidError`` as a
        key stored before. Else the route's save wrote another row than the
        one checked (it updated a stored row of another key, inserted
        another model's, a subclass's included, or wrote by a means sending
        no ``post_save``, as ``bulk_create`` does): a
        ``CheckedBodyMismatch`` (500), logged. A save that inserts the key
        the values name by such a means (``bulk_create``, raw SQL, or a
        checked create of the same model nested in it, whose insert is
        recorded for that create only) and then saves that row again leaves
        the race's sign, an update of it: it cannot be told from the race
        inside the transaction, and gets the client's 400, unlogged.
        ``db`` is ``router.db_for_write(model)``. A create whose instance a
        database router sends to another alias (one picking it from the
        instance) never gets here: scoped-rbac's ``save_checked`` refuses
        it first (``ImproperlyConfigured``, a 500: the save cannot be
        checked or rolled back), while a router that reads the instance and
        answers the same alias passes. The ``CheckedBodyMismatch`` here is
        for a save that returns a row of ``db`` it did not insert there.
        The rollback covers ``db`` only (the transaction is
        opened on it), so a route's save must not go to another alias: its
        row may stay there. It sees the model's own row only: an ancestor
        row a multi-table save updates sends no ``post_save`` (follow-up
        ``checked-create-mti-parent-race``)."""
        concrete = self.model._meta.concrete_model
        pk = concrete._meta.pk
        key = _prepared(pk, obj.pk)

        def saved(inserted: bool) -> bool:
            # A save of `obj`'s row on `db`, inserting it or updating it.
            return any(
                bool(created) is inserted
                and using == db
                and issubclass(sender, Model)
                and sender._meta.concrete_model is concrete
                and _prepared(pk, saved_pk) == key
                for sender, saved_pk, created, using in saves
            )

        if saved(inserted=True):
            return
        # Each named value against what `obj` holds in that name's field
        # (a second parent's link holds that parent's key, not `obj.pk`):
        # the client's 400 only for the race's sign, an update of that row.
        stored = [
            name
            for name, value, field, _ in named
            if value == _prepared(field, getattr(obj, field.attname))
        ]
        if stored and saved(inserted=False):
            raise RequestFieldsInvalidError(
                {name: [_STORED_KEY_MESSAGE] for name in stored}
            )
        label = self.model._meta.label
        mismatch = CheckedBodyMismatch(
            f"The create of {label} ({self.iri}) returned pk {obj.pk}, which "
            "was not inserted by its save: the save updated a stored row, "
            "inserted an instance of another model (a subclass included), or "
            "wrote without sending post_save (as a queryset update or "
            "bulk_create does). A checked create inserts the row it returns; "
            f"the write is rolled back on {db!r} only."
        )
        errors_logger.error("Refused a checked save: %s", mismatch.diagnosis)
        raise mismatch

    def _recheck_created(self, request, obj: Model, contexts_for) -> None:
        """The post-save RBAC check of a create that scoped-rbac skips:
        ``SaveCheck.create`` rechecks only an object with an
        ``rbac_context`` or ``rbac_contexts`` of its own
        (``access.has_contexts``), even with `contexts_for` passed, so a
        model whose contexts come from a relation (an item in its parent's)
        would land in contexts the request was never authorized in. For
        such an object, ``access.recheck_saved``: the request's method on
        the IRI must be allowed on `obj` (as saved, read back) in one of
        ``contexts_for(obj)`` (``AccessDenied`` otherwise, rolling the write
        back; no contexts allow only a superuser). Follow-up
        ``scoped-rbac-create-recheck-skips-contexts-for``."""
        if access.has_contexts(obj):
            return
        # Read as the workflow check reads them (contexts_of): a bare str is
        # one context, never split into its characters; a non-str one is a
        # TypeError.
        access.recheck_saved(
            request,
            self._permission(request),
            obj,
            contexts_of(contexts_for, obj),
            None,
        )

    def _check_saved_body(
        self,
        obj: Model,
        values: Mapping[str, Any],
        *,
        state_of,
        contexts_for,
        decision,
        prior,
        contexts_before,
    ) -> None:
        """``CheckedBodyMismatch`` unless `obj`, what the save wrote (for an
        update, the row as read back), is what `decision` checked: each
        field `values` names holds its value there (`_same_field_value`:
        as the field and the database normalize it, so an aware datetime
        at another offset or a decimal at the field's scale is the same
        value), and the transitions from the stored state to `obj`'s are
        the decision's (`save_checked`, step 4)."""
        saved = state_of(obj)
        differing = sorted(
            name
            for name, value in values.items()
            if not _same_field_value(self.model, obj, name, value)
        )
        recomputed = transitions_between(
            self.iri,
            prior=prior,
            proposed=saved,
            contexts_before=contexts_before,
            # In no context before or after: the settings default under
            # None, as the workflow check applied it.
            contexts_after=contexts_of(contexts_for, obj),
            stored_pk=decision.stored_pk,
            actor=decision.actor,
        )
        if not differing and same_transitions(decision, recomputed):
            return
        label = self.model._meta.label
        detail = (
            f"the saved row differs in {', '.join(differing)} from the checked values"
            if differing
            else "it takes other workflow transitions"
        )
        mismatch = CheckedBodyMismatch(
            f"The save of {label} pk {obj.pk} ({self.iri}) wrote other content "
            f"than the workflow check authorized: {detail}. A checked save "
            "writes exactly the checked values (no Model.save override or "
            "save callable may change what the workflow reads); the write is "
            "rolled back.",
            checked=decision.proposed,
            saved=saved,
        )
        # Logged here, once: the error's detail is generic, and a route may
        # answer it in its own shape or let it escape as a 500.
        errors_logger.error("Refused a checked save: %s", mismatch.diagnosis)
        raise mismatch

    def _lock_current(self, instance: Model, db: str) -> Model:
        """Read `instance`'s row again on `db`, locked until the transaction
        ends (``select_for_update``), and return it as read: a fresh
        instance with no cache and no attribute of the caller's, which the
        object check of `write` and `delete` and every input of
        `save_checked`'s workflow check read. `instance` is left as it is
        (`_take_stored` updates it once every check before the save or
        delete has passed). ``access.ObjectNotFound`` when it is gone."""
        model = self.model
        try:
            return model._base_manager.using(db).select_for_update().get(pk=instance.pk)
        except model.DoesNotExist:
            raise access.ObjectNotFound() from None

    def _take_stored(self, instance: Model, current: Model) -> None:
        """Set `current`'s stored values (the row as `_lock_current` read
        it) on `instance` and drop `instance`'s cached related objects and
        prefetches (a parent loaded before, or changed by the route, is read
        again from the database when it is next read), just before the save
        or delete: a call refused by a check before it (the object check of
        `write` or `delete`, its 404 included, or the workflow check) leaves
        `instance` as the caller passed it."""
        for field in self.model._meta.concrete_fields:
            setattr(instance, field.attname, getattr(current, field.attname))
        instance._state.fields_cache.clear()
        instance.__dict__.pop("_prefetched_objects_cache", None)

    def delete_checked(
        self,
        request,
        *,
        instance: Model,
        delete: Callable[[], object] | None = None,
        check_stored: Callable[[Model], None] | None = None,
    ) -> None:
        """Delete `instance` with `delete` (default ``instance.delete``), then
        send ``scrud_post_delete`` (``pk`` the one it had), in one transaction
        on the model's write database, whose workflow actions run once it
        commits. The row is first read again on that database with
        ``select_for_update()`` (its stored values then set on `instance`),
        held until the delete commits, as a resource delete locks it;
        ``scoped_rbac.access.ObjectNotFound`` (404) when another request
        deleted it meanwhile, and nothing is sent. A delete runs no workflow
        check (follow-up ``delete-no-workflow-check``), as a resource's does
        not. It makes no RBAC check of its own either: a route calling it
        authorizes the row itself (``scoped_rbac.ninja.rbac_load``, on the
        row as it loaded it, before the transaction) and passes that object
        check as `check_stored` (a callable taking the stored row and
        raising to refuse), run on the row as read again under the lock,
        before the delete and before `instance` is given the stored values:
        a write that moved the row between the route's load and the lock is
        checked where the row now is (follow-up
        ``own-model-load-to-lock-race``). A refusal there deletes and sends
        nothing. `delete` makes that check itself."""
        self._delete_checked(
            request, instance=instance, delete=delete, check_stored=check_stored
        )

    def _delete_checked(
        self,
        request,
        *,
        instance: Model,
        delete: Callable[[], object] | None = None,
        check_stored: Callable[[Model], None] | None = None,
    ) -> None:
        """`delete_checked`: `check_stored` (the route's object check, or
        `delete`'s) is run on the row as read again and locked
        (`_lock_current`'s fresh instance, not `instance`), in the delete's
        transaction, before it is deleted and before `instance` is given the
        stored values (`_take_stored`)."""
        db = router.db_for_write(self.model, instance=instance)
        pk = instance.pk
        with acting_as(request_actor(request)), transaction.atomic(using=db):
            current = self._lock_current(instance, db)
            if check_stored is not None:
                check_stored(current)
            self._take_stored(instance, current)
            (instance.delete if delete is None else delete)()
            scrud_post_delete.send(
                sender=self.model,
                instance=instance,
                pk=pk,
                using=db,
                resource_type_uri=self.iri,
                action="DELETE",
                user=acting_user(),
                api_label=audit_label(),
            )

    def write(
        self,
        request,
        *,
        instance: Model | None,
        values: Mapping[str, Any],
        save: Callable[[], Model],
        queryset: QuerySet | None = None,
        api_label: str | None = None,
    ) -> Model:
        """Create (`instance` ``None``) or update `instance` from `values`
        (the validated body, by model field) by calling `save`, from any
        ninja route (a hand-written API's, a plain ``NinjaAPI`` beside
        scrud's), with every check a scrud own-model route applies to that
        write, whatever the route's own method:

        1. the user is resolved (``scoped_rbac.ninja.resolve_user``), and
           the write is authorized as a create is, a POST to the list, or as
           an update is, a PUT to the item: for a create,
           ``scoped_rbac.ninja.authorize_write`` in the contexts `values`
           writes (its ``rbac_context``; the default ``""`` when it names
           none) with `values` as the resource; for an update, the PUT in
           the contexts `values` writes (any, when it names none: the row
           keeps its own), before any lookup, where ``stored`` and
           ``prior_states`` are unknown: what it cannot decide there (a
           condition reading ``stored``) is left to step 2's object check,
           which reads the row as ``stored``;
        2. in one transaction, for an update: the row read again and locked
           (``select_for_update``; ``ObjectNotFound`` when it is gone), then
           `write`'s own object check, the PUT on that freshly read row in
           its contexts (``access.check_object_access``: ``AccessDenied``,
           or ``ObjectNotFound`` for a row the user may not read or one in
           a reserved context);
        3. in that transaction, what `save_checked` does (it makes no
           object check of its own; a route calling it directly authorizes
           the row itself): for a create, the refusal of a key the database
           assigns or one its field cannot take, for an update, the refusal
           of `values` naming a key of the row with another value than the
           stored one (``None`` included) or one its field cannot take, the
           workflow check, for a
           create the refusal of a key a stored row has (a create never
           updates one), the save (a create's must insert the row it
           returns, an instance of the workflow's own model; the check sees
           that row only, not an ancestor row a multi-table save updates,
           so a route's save must not set a parent link itself), the post-save
           RBAC check (a create's POST in ``contexts_for`` of the saved row,
           where it lands, not only in the contexts `values` names) and the
           checked-body check, then ``scrud_post_save`` and the workflow
           actions on commit.

        The RBAC checks run inside `covering`, so a grant conditioned on
        ``scrud_workflow`` allows them, the workflow check deciding. The
        object check reads the row as stored, a fresh instance read under
        the lock, never `instance` as passed: a route that changed
        `instance` (its ``rbac_context``, a cached parent its contexts are
        read from, an ``rbac_contexts`` attribute) before the call, or
        passes one read before another write moved the row, is checked on
        where the row is. The lock is taken before the object check, so no
        write can move the row between the check and the save (a request
        refused there has held the lock for one query). The workflow check
        reads the same stored row (`save_checked`): `state_of` and
        `contexts_for` see its stored fields and relations only, never an
        annotation or attribute of `instance`. `instance` contributes
        `values` and `save` only: once every check before the save has
        passed, it is given the stored column values and loses its cached
        related objects, so `values` are all the write changes. A refused
        write (the object check's ``AccessDenied`` or ``ObjectNotFound``, or
        the workflow check's refusal) leaves `instance` as passed.

        Every check reads a copy of `request` whose method is ``"POST"`` (a
        create) or ``"PUT"`` (an update), as scoped-rbac's post-save check
        reads the method; `request` itself is left as it was. With
        `api_label`, the write records that label (``core.versions.audit_as``):
        its decision, ``scrud_post_save``, outbox event and the workflow
        actions it schedules carry it, for audit (a legacy API's ``"v0"``,
        say); without one, the label of the API serving the request, if
        any. It never changes the label the lookups read
        (``serving_label``: slugs, hooks, the catalog), which stays the
        serving API's.

        It raises what scrud's own-model routes raise for the same refusals,
        untranslated, for the route to answer in its own shapes: an RBAC
        refusal is ``scoped_rbac.access.AccessDenied`` (``ObjectNotFound``
        for a row the user may not read or that is gone, ``ReservedContext``
        for a reserved one, the ``access.AccessError`` family), an unmet
        transition requirement
        ``scrud_django.exceptions.WorkflowRequirementUnmetError`` (#73), any
        other workflow refusal
        ``scrud_django.exceptions.WorkflowTransitionError`` (or a subclass,
        ``HiddenWorkflowTransitionError`` for a requester who may not read
        the policy or the row), a create naming a key the
        database assigns, a key value its field cannot take, or the
        natural key of a stored row, and an update naming a key of the row
        with another value than the stored one (``None`` included) or one
        its field cannot take,
        ``scrud_django.exceptions.RequestFieldsInvalidError`` (400: a
        create never updates a stored row, `save_checked` step 2; an
        update never writes another row through a key), and a
        save that wrote other content than it checked (a create's save
        updating a stored row, or inserting another model's, included)
        ``CheckedBodyMismatch``. Nothing is saved or sent then. An
        `api_label` that is not a plain ``str`` of 1 to 64 characters
        (``core.versions.MAX_LABEL_LENGTH``, which the outbox records)
        without a control character (``core.versions.check_api_label``; it
        need not match ``LABEL_PATTERN``) is a ``ValueError``, before any
        check. Returns the saved object."""
        labelled = (
            contextlib.nullcontext() if api_label is None else audit_as(api_label)
        )
        item = instance is not None
        # The facts the write records (`core.facts`), shared by the copy
        # its checks read, are cleared once it ends.
        with write_scope(request):
            return self._write(
                request,
                labelled=labelled,
                item=item,
                instance=instance,
                values=values,
                save=save,
                queryset=queryset,
            )

    def _write(self, request, *, labelled, item, instance, values, save, queryset):
        checked = copy.copy(request)
        checked.method = COVERED_ITEM_METHOD if item else COVERED_LIST_METHOD
        # What it writes, before its first check.
        record_write(checked, proposed=dict(values), type_iris=(self.iri,))
        with labelled:
            resolve_user(checked)
            # An update's request check tells its reasons only to a reader
            # of the row (`_save_checked` does so for its own checks).
            told = (
                self.told_to_readers(
                    checked,
                    lambda: self._row_readable(checked, None, "pk", instance.pk),
                )
                if item
                else contextlib.nullcontext()
            )
            with told, self.covering(checked, item=item):
                self._authorize_request(checked, item=item, values=values)
            return self._save_checked(
                checked,
                instance=instance,
                values=values,
                save=save,
                queryset=queryset,
                check_stored=self._stored_check(checked) if item else None,
            )

    def _authorize_request(
        self, request, *, item: bool, values: Mapping[str, Any]
    ) -> None:
        """`write`'s request-level RBAC check of `request` (already a POST
        or a PUT), before any lookup, as ``tests.own_models``' create
        (``authorize_write``) and update (``rbac_load`` with
        ``post_save_checked``, whose object check is `_stored_check`'s) make
        it; an update's defers what it cannot decide there to
        `_stored_check` (``core.requirements.decided_before_the_lookup``)."""
        body = access.contexts_body(dict(values))
        contexts = access.call_contexts_from(
            default_contexts_from,
            body,
            where=f"{request.method} of {self.iri}",
        )
        if not item:
            authorize_write(request, self.iri, contexts, access.body_mapping(body))
            return
        contexts, resource, written = access.request_contexts(
            request.method, body, contexts, put_keeps_context=True
        )
        # What it cannot decide before the lookup (a condition reading
        # ``stored``) is decided by `_stored_check`, which `_write` always
        # passes for an update, on the row read again and locked.
        decided_before_the_lookup(
            request, self._permission(request), contexts, resource, written=written
        )

    def _permission(self, request) -> Permission:
        """The permission `request`'s method asks on the IRI."""
        return Permission(access.action_iri_for(request.method), self.iri)

    def _stored_check(self, request) -> Callable[[Model], None]:
        """The object check of `request` (an item's PUT or DELETE), as
        ``scoped_rbac.ninja.rbac_load`` makes it after its lookup, for
        `_save_checked` and `_delete_checked` to run on the row they have
        read again and locked, in the write's transaction:
        ``access.ObjectNotFound`` for a row in a reserved context (its
        ``rbac_context`` column, or any of its contexts, the governing
        ``contexts_for``'s, so a row whose contexts come from a relation in
        one is missing too, even to a superuser), else
        ``access.check_object_access`` in its contexts (read through
        ``core.transitions.contexts_of``: one that is no ``str`` is a
        ``TypeError``), inside `covering`."""
        permission = self._permission(request)

        def check(stored: Model) -> None:
            if access.stored_in_reserved_context(stored):
                raise access.ObjectNotFound()
            _, contexts_for = self._governing()
            # Read as the workflow check reads them (contexts_of): a
            # non-str context is a TypeError, never a check without it.
            contexts = contexts_of(contexts_for, stored)
            # The object check drops reserved contexts (usable_contexts), so
            # a superuser would be allowed on a row with no other: refuse it
            # here, as the column's reserved context is.
            if any(access.is_reserved_context(context) for context in contexts):
                raise access.ObjectNotFound()
            with self.covering(request, item=True):
                access.check_object_access(request, permission, stored, contexts)

        return check

    def delete(
        self,
        request,
        *,
        instance: Model,
        delete: Callable[[], object] | None = None,
        api_label: str | None = None,
    ) -> None:
        """Delete `instance` from any ninja route, with the checks a scrud
        own-model route's DELETE applies: the user resolved, the RBAC check
        of a DELETE (``http.DELETE`` on the IRI, before any lookup; what it
        cannot decide there, a condition reading ``stored``, is left to the
        object check, which reads the row as ``stored``), then, in one
        transaction, the row read again and locked and `delete`'s own
        object check, the DELETE on that freshly read row in its contexts
        (``access.AccessDenied``, or ``ObjectNotFound`` for a row the user
        may not read, one in a reserved context or one gone, untranslated,
        as `write` raises them; a refusal carries its ``reasons`` only to a
        reader of the row, `told_to_readers`), and then what
        `delete_checked` does (it makes no RBAC check of its own; a route
        calling it directly authorizes the row itself): the delete and
        ``scrud_post_delete``.
        The object check never reads `instance` as passed, which a route
        may have changed (a cached parent its contexts are read from, say),
        or read before another write moved the row; the lock is taken
        before it, so no write moves the row between the check and the
        delete. A refused delete leaves `instance` as passed; one the check
        allows gives it the stored column values first. No workflow check: a delete runs none, as an
        own-model or resource delete does not (follow-up
        ``delete-no-workflow-check``, decided). The checks read a copy of
        `request` whose method is ``"DELETE"``; with `api_label`, the
        delete records that label (``scrud_post_delete`` carries it), as
        `write` records it, without changing the lookups' serving label
        (``ValueError`` first, as `write` raises it, for one it
        refuses)."""
        labelled = (
            contextlib.nullcontext() if api_label is None else audit_as(api_label)
        )
        checked = copy.copy(request)
        checked.method = "DELETE"
        with labelled:
            resolve_user(checked)
            # A refusal tells its reasons only to a reader of the row as
            # stored (read again once the delete's transaction is over).
            with self.told_to_readers(
                checked, lambda: self._row_readable(checked, None, "pk", instance.pk)
            ):
                with self.covering(checked, item=True):
                    # What it cannot decide before the lookup is decided by
                    # `_stored_check`, always passed below, on the row read
                    # again and locked.
                    decided_before_the_lookup(
                        checked,
                        self._permission(checked),
                        [access.SOME_CONTEXT],
                        written=False,
                    )
                self._delete_checked(
                    checked,
                    instance=instance,
                    delete=delete,
                    check_stored=self._stored_check(checked),
                )


@contextlib.contextmanager
def _options_denials(request):
    """The block of `covered`'s own refusals, answered as scoped-rbac's
    hooks answer theirs while scrudful checks a method for an OPTIONS's
    ``Allow`` (on a copy of the request whose ``META["REQUEST_METHOD"]``
    stays ``"OPTIONS"``): ``PermissionDenied`` for ``access.AccessDenied``
    (the method is left out) and ``Http404`` for ``access.ObjectNotFound``.
    Any other request gets the ``AccessError`` family as raised."""
    try:
        yield
    except (access.AccessDenied, access.ObjectNotFound) as exc:
        if request.META.get("REQUEST_METHOD") != "OPTIONS":
            raise
        if isinstance(exc, access.ObjectNotFound):
            raise Http404(exc.message) from exc
        raise PermissionDenied(exc.message) from exc


def _concrete_field(model: type[Model], name: str):
    """The concrete field of `model` that the attribute `name` sets (its
    name, or its ``attname``: ``author`` or ``author_id``), else
    ``None``."""
    for field in model._meta.concrete_fields:
        if name in (field.name, field.attname):
            return field
    return None


def _prepared(field, value):
    """`value` as `field` stores it, in Python: parsed (``to_python``; a
    related field's value is its target's, a model instance the value
    Django sets, `_instance_value`) and prepared (``get_prep_value``: an
    aware datetime under ``USE_TZ``). ``value`` itself when the field
    refuses it."""
    if field.is_relation:
        if isinstance(value, Model):
            value = _instance_value(field, value)
        field = field.target_field
    try:
        return field.get_prep_value(field.to_python(value))
    except (DjangoValidationError, TypeError, ValueError):
        return value


def _instance_value(field, value: Model):
    """The value Django sets for `field` given the model instance `value`:
    for a relation, the instance's value of the field it targets (its
    ``attname``, as the forward descriptor reads it), which is not the
    instance's ``pk`` for a subclass instance with a primary key of its own
    or a second parent's; for any other field, its ``pk``."""
    if field.is_relation:
        return getattr(value, field.target_field.attname)
    return value.pk


def _key_value(name: str, field, value, db: str):
    """`value`, given in `values` under `name` as a key of `field`, as the
    field stores it (a model instance as the value Django sets,
    `_instance_value`; a related field's value as its target's):
    ``RequestFieldsInvalidError`` (400, keyed by `name`) when the field
    cannot take it (``"abc"`` for an integer key, infinity, whose
    conversion overflows) or, for an integer field, no column of it holds
    it on `db` (outside the backend's ``integer_field_range`` for the
    field's internal type, when it has one: on PostgreSQL, MySQL and
    MariaDB 32 bits for an ``IntegerField``; on SQLite 64 bits for every
    integer field), which would otherwise be found by no lookup and fail
    only at the INSERT."""
    if isinstance(value, Model):
        value = _instance_value(field, value)
    target = field.target_field if field.is_relation else field
    try:
        key = target.get_prep_value(target.to_python(value))
    except (DjangoValidationError, TypeError, ValueError, OverflowError):
        raise RequestFieldsInvalidError({name: [_INVALID_KEY_MESSAGE]}) from None
    if not _in_column_range(target, key, db):
        raise RequestFieldsInvalidError({name: [_INVALID_KEY_MESSAGE]})
    return key


def _in_column_range(field, value, db: str) -> bool:
    """Whether a column of the integer `field` holds the int `value` on
    `db` (``connection.ops.integer_field_range`` of its internal type; a
    bound ``None`` is none). True for any other field or value, and for an
    internal type the backend gives no range for."""
    if not isinstance(field, IntegerField) or not isinstance(value, int):
        return True
    try:
        low, high = connections[db].ops.integer_field_range(field.get_internal_type())
    except KeyError:
        return True
    return (low is None or value >= low) and (high is None or value <= high)


def _same_field_value(model: type[Model], obj: Model, name: str, value) -> bool:
    """Whether the checked `value` of the attribute `name` is what `obj`
    (the saved row) holds, compared as the field stores both, in Python
    (``==`` of the prepared values): an aware datetime is the same instant
    at any offset, a decimal the same amount at any scale, a date given as
    text the date it parses to; a JSON field's ``1``, ``1.0`` and ``true``
    are one value (follow-up ``checked-write-json-equality``). An
    attribute that is no concrete field (a property, a many-to-many) is not
    stored with the row: not compared (the transitions are)."""
    field = _concrete_field(model, name)
    if field is None:
        return True
    return _prepared(field, value) == _prepared(field, getattr(obj, field.attname))


def _dumped(schema_out: type[ninja.Schema]) -> Callable[[Model], Mapping]:
    """The default ``state_of``: the JSON `schema_out` gives of an instance,
    what the API answers with. A create's proposed state is that of an
    unsaved instance, which has no primary key yet (nor any value the
    database sets): a schema that requires one cannot give it, a
    ``TypeError`` naming the model, the schema and pydantic's first error."""

    def state_of(obj: Model) -> Mapping:
        try:
            found = schema_out.from_orm(obj)
        except pydantic.ValidationError as error:
            if not obj._state.adding:
                raise
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            raise TypeError(
                f"{schema_out.__name__} cannot give the workflow state of an "
                f"unsaved {type(obj)._meta.label} (a create's proposed state): "
                f"{where}: {first['msg']}. Make those fields optional in "
                f"{schema_out.__name__} (e.g. id: int | None = None), or pass "
                "state_of= to workflow_check."
            ) from error
        return found.model_dump(mode="json")

    return state_of


def workflow_check(
    iri: str,
    *,
    model: type[Model],
    schema_out: type[ninja.Schema] | None = None,
    state_of: Callable[[Model], Mapping] | None = None,
    contexts_for: Callable[[Model], Sequence[str]] | None = None,
    label: str | None = None,
) -> ModelWorkflow:
    """The `ModelWorkflow` of `model` (an app's own model) under the workflow
    policies of the type `iri`, which governs it
    (``core.transitions.govern``: a save outside the toolkit is logged as
    skipping the workflow check). The content the policies read of an
    instance is ``state_of(instance)``, or, with `schema_out` instead, the
    JSON the API answers with (``schema_out.from_orm(instance)
    .model_dump(mode="json")``): pass exactly one (``TypeError`` otherwise).
    A create's state is that of an unsaved instance, without a primary key:
    `schema_out`'s fields the database fills in must be optional (``id: int
    | None = None``), else the create is a ``TypeError`` saying so.
    Its contexts are ``contexts_for(instance)``, by default
    ``scoped_rbac.access.object_contexts`` (its ``rbac_contexts``, else its
    ``rbac_context``), as for scoped-rbac's blocks: pass the same
    ``contexts_for`` to both. Call it once per model, where its router is
    built (a URLconf imported twice governs it again, alike).

    A router built for an API version (``api(label=...)``'s router
    factories) passes ``label=ctx.label``. A model served by several
    versions is one resource with one state machine, whichever version
    carries the write: every version must register the same state, an
    explicit `state_of` over the model's fields (the same callable,
    defined once) or the same `schema_out` class, and the same
    `contexts_for`. The first registration governs the model; a version
    registering another (each version's own `schema_out`, say) is
    ``scrud_django.E017`` and does not replace it
    (``core.transitions.govern``). A versioned workflow, and any workflow of
    a model a version governs, checks its writes with the governing
    registration's state and contexts, not its own, so a transition is
    decided alike whichever route carries it, whether or not the system
    checks ran. Unversioned, the last registration governs, as before
    versions, and each workflow checks with its own. A `label` no version
    could have is a ``ValueError`` (``core.versions.check_version_label``),
    before anything is governed."""
    check_version_label(label, what=f"workflow_check({iri!r})")
    if (schema_out is None) == (state_of is None):
        raise TypeError(
            "workflow_check takes exactly one of schema_out (the state is its "
            "JSON) or state_of."
        )
    workflow = ModelWorkflow(
        iri=iri,
        model=model,
        state_of=_dumped(schema_out) if state_of is None else state_of,
        contexts_for=access.object_contexts if contexts_for is None else contexts_for,
        label=label,
    )
    govern(
        model,
        iri,
        state_of=workflow.state,
        contexts_for=workflow.contexts_for,
        source=schema_out if state_of is None else state_of,
        label=label,
    )
    return workflow
