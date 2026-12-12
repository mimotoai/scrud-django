import functools
import importlib.resources
import json
import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Literal
from uuid import uuid4

import reversion
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import router, transaction
from django.db.models.functions import Length
from django.db.utils import InterfaceError, OperationalError, ProgrammingError
from django.http import Http404
from django.shortcuts import get_list_or_404, get_object_or_404
from django.urls import path
from django.utils import timezone

from scrud_django import services
from scrud_django.core.types import (
    TypeOptions,
    _partial_parts,
    _same_hook_code,
    _same_hooks,
    _same_state,
    _same_value,
    mark_route,
    note_type_slug,
    register_type_options,
    unversioned_type_iri,
    versioned_type_iri,
)
from scrud_django.core.urls import note_api_routes, note_fixed_slugs
from scrud_django.core.versions import check_version_label, serving_label
from scrud_django.models import Resource, ResourceType
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
    WORKFLOW_POLICY_TYPE_HELD,
    WORKFLOW_POLICY_TYPE_URI,
    lock_workflow_policy_type,
    takes_policy_lock,
)

logger = logging.getLogger(__name__)


def write_db(instance=None):
    """The database `ResourceRegistration` writes resources to
    (``router.db_for_write(Resource)``, with `instance` as the router's
    ``instance`` hint when there is one): its transactions open there, and the
    resource, its ``ResourceContext`` rows and its ``ResourceRemoval`` stamps
    are all saved there, so that the ``WorkflowPolicy`` lock and the writes
    share one transaction. Route ``Resource``,
    ``ResourceType``, ``ResourceContext`` and ``ResourceRemoval`` writes to
    one alias (the ``scrud_django.E004`` check)."""
    if instance is None:
        return router.db_for_write(Resource)
    return router.db_for_write(Resource, instance=instance)


def lock_if_workflow_policy(resource_type, using):
    """When `resource_type` is ``WorkflowPolicy`` or ``WorkflowPolicyRevision``
    (`takes_policy_lock`), take `lock_workflow_policy_type` on database
    `using`. Call it first inside the
    write's transaction on that same database (``transaction.atomic(using=
    write_db())``; ``select_for_update`` outside a transaction is an error on
    PostgreSQL). `ResourceRegistration`'s writes, and so the API's, then lock
    the type row before they write the ``Resource`` row, in that one order: a
    PUT and a DELETE of the same policy cannot deadlock.

    Public: server code that locks a ``WorkflowPolicy`` resource's row itself
    (``Resource.objects.select_for_update()``) and then saves or deletes it
    must call this in the same transaction, on every database, BEFORE the
    ``select_for_update()``, with the type read without the row lock. Its
    save or delete takes this lock too, and taking it after the row's lock
    deadlocks with an API write of the policy, which holds this lock and
    waits for the row::

        db = write_db()
        with transaction.atomic(using=db):
            lock_if_workflow_policy(
                get_resource_type_for("workflow-policies", using=db), db
            )
            policy = Resource.objects.using(db).select_for_update().get(pk=pk)
            ...
            policy.save()  # or policy.delete()

    A plain ``save()`` or ``delete()`` without a row lock of its own needs
    nothing: it takes this lock before the row."""
    if takes_policy_lock(resource_type.type_uri):
        lock_workflow_policy_type(using)


@contextmanager
def type_locked(resource_type, using):
    """Lock `resource_type`'s row on database `using` (``select_for_update``,
    ``FOR NO KEY UPDATE`` where the database has it, as
    `lock_workflow_policy_type` takes it) until the caller's transaction there
    ends; call it first inside that transaction. A conditional create takes
    it (``ResourceViewMixin.conditional_create_lock``, which
    ``LockedWriteMixin.initial`` enters once the request is authorized) so
    that conditional creates of a type run one at a time. The other writes
    of the type do not take it first: a foreign key check of a row they
    insert that refers to the type (a resource, a removal stamp) may wait
    for it, holding nothing it waits for, and ``FOR NO KEY UPDATE`` does not
    block PostgreSQL's (``FOR KEY SHARE``).

    For ``WorkflowPolicy`` and ``WorkflowPolicyRevision``
    (`takes_policy_lock`) it is `lock_workflow_policy_type` (the same rows,
    taken in the same order their writes take them), which then is not
    taken again while the block runs."""
    from django.db import connections

    if not takes_policy_lock(resource_type.type_uri):
        no_key = connections[using].features.has_select_for_no_key_update
        list(
            ResourceType.objects.using(using)
            .select_for_update(no_key=no_key)
            .filter(pk=resource_type.pk)
        )
        yield
        return
    connection = connections[using]
    lock_workflow_policy_type(using)
    previous = getattr(connection, WORKFLOW_POLICY_TYPE_HELD, False)
    setattr(connection, WORKFLOW_POLICY_TYPE_HELD, True)
    try:
        yield
    finally:
        setattr(connection, WORKFLOW_POLICY_TYPE_HELD, previous)


def type_db():
    """The database `ResourceType` rows are written to
    (``router.db_for_write(ResourceType)``). A write of resources, and the
    registration of a type (`ResourceTypeRegistration`), read the resource
    type there, never through ``db_for_read`` (a replica may be stale), with
    the type's documents (`TYPE_DOCUMENTS`, `get_resource_type_for`)."""
    return router.db_for_write(ResourceType)


# The documents of a resource type, read with the type, on its database
# (`get_resource_type_for`): its schema, which a write validates the body
# against, with its own type (whether it is a JSON Schema; the Link's route);
# its context, linked with its own type's route; its indexing policy, which
# search indexing reads.
TYPE_DOCUMENTS = (
    "schema__resource_type",
    "context__resource_type",
    "indexing_policy",
)


def latest_revision_first(queryset):
    """`queryset` of ``ResourceType`` rows ordered latest revision first: a
    longer revision, then the greater string (``"10"`` after ``"9"``), and
    rows of the same revision oldest (lowest primary key) first. Reads
    (`get_resource_type_for`) and registration (`ResourceTypeRegistration`)
    order a type's rows this way, so that registration updates the row
    every process reads."""
    return queryset.order_by(Length("revision").desc(), "-revision", "pk")


def get_resource_type_for(slug, using=None):
    """The latest revision of the resource type `slug` (404 if none), read on
    database `using` (``None``: as the router reads it). Read on a given
    database, its documents (`TYPE_DOCUMENTS`) come with it, from the same
    database: loaded later, as related objects, they would be read where
    ``db_for_read`` (given the type as hint) says, which for a router that
    ignores the hint is a replica that may not have the type's latest
    schema.

    A slug has one row, unless rows were stored past registration (which
    updates a type's row in place) or two processes registered a new type at
    once (``type-registration-race`` in ``docs/follow-ups.md``). The latest
    revision is the highest number (``"10"`` after ``"9"``): a longer
    revision, then the greater string, which orders revisions written as
    numbers without leading zeros (as registration's are) numerically on
    every database; rows of the same revision are read oldest (lowest
    primary key) first, so every process reads the same one.

    A type whose registration is pending (`register_or_defer`: it failed with
    a database error when its routes were built) is registered first
    (`retry_registration`; a version's, pending by IRI, as
    `get_resource_type_for_iri` retries it, a built-in type's read by its
    slug included), and that registration's error raised if it fails
    again.

    Run as an API version (`scrud_django.core.versions.serving_label`: the
    UI's pages run as the version they bind to), a slug that version
    registered a type under is read by that type's IRI
    (`get_resource_type_for_iri`): a version may serve a stored type under
    a slug of its own, not the row's. Any other slug is the version's only
    when an unversioned registration names it
    (`scrud_django.core.types.unversioned_type_iri`: not for a type the
    version serves under another slug), and is read by that type's IRI
    too; else it is not the version's (404), whatever row stores it: the
    slug column is not unique, and a row keeps its first registration's
    slug, which may be a version's slug for another type. Only a built-in
    type's slug (`built_in_slug`) is read by the slug column, as outside
    any version (``unversioned-slug-column-ambiguity`` in
    ``docs/follow-ups.md``)."""
    label = serving_label()
    type_iri = versioned_type_iri(slug, label)
    if type_iri is None and label is not None and slug not in _BUILT_INS:
        type_iri = unversioned_type_iri(slug, label)
        if type_iri is None:
            raise Http404("No ResourceType matches the given query.")
        # Its registration pending by its slug (unversioned).
        retry_registration(slug)
    if type_iri is not None:
        found = get_resource_type_for_iri(type_iri, using)
        if found is None:
            raise Http404("No ResourceType matches the given query.")
        return found
    built_in = _BUILT_INS.get(slug) if label is not None else None
    if built_in is not None:
        # A version's registration of a built-in type is pending by its IRI
        # (`register_or_defer` with a label), not by its slug.
        retry_registration_of(built_in.arguments["resource_type_uri"])
    retry_registration(slug)
    queryset = latest_revision_first(ResourceType.objects.filter(slug=slug))
    if using is not None:
        queryset = queryset.using(using).select_related(*TYPE_DOCUMENTS)
    return get_list_or_404(queryset[:1])[0]


def get_resource_type_for_iri(type_uri, using=None):
    """The latest revision of the resource type `type_uri` (``None`` if
    none), read on database `using` as `get_resource_type_for` reads a slug's
    (its documents with it), its rows ordered the same way
    (`latest_revision_first`). An API version reads its types by IRI: it
    may serve a type under a slug of its own, not the row's (which keeps the
    slug of its first registration).

    A type whose registration by an API version is pending
    (`register_or_defer` with a `label`) is registered first
    (`retry_registration_of`), and that registration's error raised if it
    fails again."""
    retry_registration_of(type_uri)
    queryset = latest_revision_first(ResourceType.objects.filter(type_uri=type_uri))
    if using is not None:
        queryset = queryset.using(using).select_related(*TYPE_DOCUMENTS)
    return next(iter(queryset[:1]), None)


def get_locked_resource(resource_type, slug, using):
    """The `Resource` of `resource_type` with primary key `slug` (404 if
    none), read on database `using` with its row locked
    (``select_for_update``) until the caller's transaction there ends. Take
    `lock_if_workflow_policy` first. Its type is `resource_type` itself, not
    loaded again (through the read router)."""
    resource = get_object_or_404(
        Resource.objects.using(using).select_for_update(),
        resource_type=resource_type,
        pk=int(slug),
    )
    Resource.resource_type.field.set_cached_value(resource, resource_type)
    return resource


def _save_type_row(resource_type, comment, using=None):
    """Save `resource_type`'s row (on `using`, else where the router says)
    in a reversion revision commented `comment`."""
    with reversion.create_revision(using=using):
        resource_type.save(using=using)
        reversion.set_comment(comment)


def store_type(
    type_uri: str,
    slug: str,
    revision: int,
    schema: dict,
    context: dict,
    *,
    using: str,
) -> ResourceType:
    """Store the type `type_uri` from its documents: create its row and its
    schema and context resources, or update the existing row in place
    (revision, ETag, modification time, and the documents, which
    `register_json_file` keeps when unchanged), whatever ``DEBUG`` is. It
    registers no service, builds no URLs and notes no slug.

    `using` must be the database `ResourceType` and `Resource` rows are
    written to (`type_db`, `write_db`: the ``scrud_django.E004`` check keeps
    them one alias), since the documents are written through
    `ResourceRegistration`, which writes there: another is a ``ValueError``,
    so that a row and its documents never land in different databases."""
    if using != type_db() or using != write_db():
        raise ValueError(
            f"store_type(using={using!r}): types and resources are written to "
            f"{type_db()!r} and {write_db()!r}."
        )
    revision = str(revision)
    with transaction.atomic(using=using):
        stored = latest_revision_first(
            ResourceType.objects.using(using)
            .select_related(*TYPE_DOCUMENTS)
            .filter(type_uri=type_uri)
        ).first()
        resource_type = stored or ResourceType(
            type_uri=type_uri, slug=slug, uses_reversion=True
        )
        resource_type.slug = slug
        resource_type.revision = revision
        resource_type.schema = register_json_schema(
            lambda: schema, resource_type.schema
        )
        resource_type.context = register_json_ld_context(
            lambda: context, resource_type.context
        )
        resource_type.etag = uuid4().hex
        resource_type.modified_at = timezone.now()
        _save_type_row(
            resource_type,
            'Update resourcetype' if stored else 'Add resourcetype',
            using=using,
        )
    return resource_type


def delete_stored_type(resource_type: ResourceType, *, using: str) -> None:
    """Delete `resource_type`'s row, then its schema and context resources
    (their foreign keys are ``PROTECT``, so the row goes first)."""
    documents = [
        document
        for document in (resource_type.schema, resource_type.context)
        if document
    ]
    with transaction.atomic(using=using):
        resource_type.delete(using=using)
        for document in documents:
            document.delete(using=using)


class ResourceTypeRegistration:
    def __init__(
        self,
        resource_type_uri: str,
        revision: str = '1',
        schema_resource: Resource = None,
        schema_func: callable = None,
        schema_uri: str = None,
        context_resource: Resource = None,
        context_func: callable = None,
        context_uri: str = None,
        indexing_policy_resource: Resource = None,
        indexing_policy_func: callable = None,
        slug: str = None,
        viewset_class: object = None,
        uses_reversion: bool = True,
        register_service: bool = True,
        build_urls: bool = True,
        keep_stored_slug: bool = False,
    ):
        """
        Register resource type model.

        With `build_urls` (the default) its DRF routes are built too
        (`urls`, served by `viewset_class`, default ``ResourceViewSet``);
        without, `urls` is empty and nothing of DRF is loaded, for a front
        end that builds its own routes (`TypeSpec.register`); a
        `viewset_class` would serve nothing then, and is a ``TypeError``.

        With `keep_stored_slug` (an API version's registration, which may
        serve the type under a slug of its own), a stored row keeps its slug
        under ``DEBUG`` too: the row keeps the slug of its first
        registration.

        Constructed directly, it claims nothing of the type's IRI and is
        not checked against the process's other registrations of it (one
        representation per stored type, one kind per IRI): register
        through a `TypeSpec` (or `json_resource_type`,
        `computed_resource_type`) to have that check.
        """
        if not build_urls and viewset_class is not None:
            raise TypeError(
                "ResourceTypeRegistration(build_urls=False) builds no routes: "
                "it takes no viewset_class."
            )
        note_type_slug(slug)
        _note_code_schema(resource_type_uri, schema_func, schema_resource)
        # Read on the type's write database, with the documents compared
        # below with the files (register_json_file): a lagging replica would
        # leave a schema edited since in place, add a second row for a type
        # it does not have yet, and (outside DEBUG) save its stale copy of
        # the row back. Of several rows of the type (`type-registration-race`),
        # the one reads use (`latest_revision_first`) is updated.
        search = latest_revision_first(
            ResourceType.objects.using(type_db())
            .select_related(*TYPE_DOCUMENTS)
            .filter(type_uri=resource_type_uri)
        )

        stored = search[0] if search else None
        if stored is None:
            self.resource_type = ResourceType(
                type_uri=resource_type_uri,
                schema_uri=schema_uri,
                context_uri=context_uri,
                slug=slug,
                etag=uuid4().hex,
                modified_at=timezone.now(),
                uses_reversion=uses_reversion,
                revision=revision,
            )
        elif settings.DEBUG:
            # Under DEBUG (in development) the row follows the arguments.
            # The stored schema, context and indexing policy are updated in
            # place below (register_json_file), not stored again on every
            # process start.
            self.resource_type = ResourceType(
                pk=stored.pk,
                type_uri=resource_type_uri,
                schema_uri=schema_uri,
                context_uri=context_uri,
                slug=stored.slug if keep_stored_slug else slug,
                etag=stored.etag,
                modified_at=stored.modified_at,
                uses_reversion=uses_reversion,
                revision=revision,
                schema=stored.schema,
                context=stored.context,
                indexing_policy=stored.indexing_policy,
            )
        else:
            self.resource_type = stored
        before = None if stored is None else stored_fields(stored)

        if schema_resource is None and schema_func:
            self.resource_type.schema = register_json_schema(
                schema_func, self.resource_type.schema
            )
        else:
            self.resource_type.schema = schema_resource

        if context_resource is None and context_func:
            self.resource_type.context = register_json_ld_context(
                context_func, self.resource_type.context
            )
        else:
            self.resource_type.context = context_resource

        if indexing_policy_resource is None and indexing_policy_func:
            self.resource_type.indexing_policy = register_indexing_policy(
                indexing_policy_func, self.resource_type.indexing_policy
            )
        else:
            self.resource_type.indexing_policy = indexing_policy_resource
        self.resource_type.uses_reversion = uses_reversion
        # A process start that changes nothing writes nothing: the row (its
        # ETag and modification time included) and its reversion history
        # stay as they are.
        if before is None or stored_fields(self.resource_type) != before:
            if before is not None and settings.DEBUG:
                self.resource_type.etag = uuid4().hex
                self.resource_type.modified_at = timezone.now()
            _save_type_row(
                self.resource_type,
                'Update resourcetype' if search else 'Add resourcetype',
            )

        # Register with service catalog
        if register_service:
            services.add_service(self.resource_type.type_uri, self.resource_type.slug)
        self.viewset_class = viewset_class
        if build_urls:
            if self.viewset_class is None:
                from scrud_django.drf import views

                self.viewset_class = views.ResourceViewSet
            self.register_urls()
        else:
            self.urls = []

    def register_urls(self):
        """Register resource type url."""
        if self.viewset_class is None:
            raise TypeError(
                "register_urls() needs a viewset_class: this registration was "
                "built with build_urls=False and builds no routes."
            )
        self.urls = resource_type_urls(self.resource_type.slug, self.viewset_class)


# The marker `content_filtered_viewset` gives the subclass it builds: the
# class it was built from.
_CONTENT_FILTERED_FROM = "_scrud_content_filtered_from"


def drf_only_authorization_of(viewset_class) -> str | None:
    """What `viewset_class`, serving a type's DRF routes, authorizes beyond
    the core's checks (the type's grants and hooks,
    `scrud_django.core.types.requirement_for`), as a description naming it;
    ``None`` for scrud's own viewsets, whose authorization is exactly the
    core's: ``ResourceViewSet`` (``permission_classes = [IsAuthorized]``,
    which the core's ``GrantsLeaf`` asks as it does), the built-in document
    types' ``JsonSchemaViewSet`` and ``JsonLdViewSet`` (only their media
    type differs), ``ResourceViewSetGenericFilter`` (its filters list, they
    do not authorize), ``ComputedResourceViewSet`` (an authenticated user,
    as `scrud_django.core.computed` asks, and the type's ``compute``),
    ``FamilyResourceViewSet`` (a ``ResourceViewSet`` running its type's
    ``prepare_write``, a hook the core runs too), and the subclass
    `content_filtered_viewset` builds of one of them.

    Any other class is a custom ``viewset_class``: it may hold
    ``IsAuthorized`` subclasses (or their ``&``, ``|`` and ``~``
    compositions) in its permissions, or authorize in its own methods,
    which only DRF applies."""
    from scrud_django.drf import views
    from scrud_django.drf.computed import ComputedResourceViewSet
    from scrud_django.drf.families import FamilyResourceViewSet

    own = (
        views.ResourceViewSet,
        views.ResourceViewSetGenericFilter,
        views.JsonSchemaViewSet,
        views.JsonLdViewSet,
        ComputedResourceViewSet,
        FamilyResourceViewSet,
    )
    built_from = vars(viewset_class).get(_CONTENT_FILTERED_FROM, viewset_class)
    if built_from in own:
        return None
    return (
        f"its API routes are served by the custom viewset_class "
        f"{viewset_class.__module__}.{viewset_class.__qualname__}, whose "
        "permissions (IsAuthorized subclasses and their compositions) and "
        "methods only DRF applies"
    )


def stored_fields(resource_type):
    """The fields of `resource_type`'s row that registration sets, other than
    its ETag and modification time, which follow a change of them."""
    return {
        field.attname: getattr(resource_type, field.attname)
        for field in ResourceType._meta.concrete_fields
        if field.attname not in ("id", "etag", "modified_at")
    }


def resource_type_urls(slug, viewset_class):
    """The list and detail routes of the resource type `slug`, served by
    `viewset_class`. They need no database: the views read the type by its
    slug (`get_resource_type_for`) on each request. Each view is marked
    with what `viewset_class` authorizes beyond the core's checks
    (`scrud_django.core.types.mark_route`, `drf_only_authorization_of`).
    The routes are noted outside any URL namespace
    (`scrud_django.core.urls.note_api_routes`), where the UI finds them."""
    drf_only = drf_only_authorization_of(viewset_class)
    note_api_routes([slug], namespace=None)
    note_fixed_slugs(None, [slug])
    names = ResourceType(slug=slug)
    scrud_list = viewset_class.as_view(
        {
            'get': 'list',
            'head': 'list',
            'post': 'create',
        },  # noqa: E231
        resource_type_name=slug,
    )
    scrud_detail = viewset_class.as_view(
        {
            'get': 'retrieve',
            'head': 'retrieve',
            'put': 'update',
            'delete': 'destroy',
        },
        resource_type_name=slug,
    )
    return [
        path(
            f'{slug}/',
            mark_route(scrud_list, drf_only, slug),
            name=names.route_name_list(),
        ),
        path(
            f'{slug}/<str:slug>/',
            mark_route(scrud_detail, drf_only, slug),
            name=names.route_name_detail(),
        ),
    ]


# Resource types whose registration failed with a database error when their
# routes were built (`register_or_defer`), by slug: the function that
# registers each (the last unversioned registration's). A type is registered
# when it is next read (`retry_registration`, from `get_resource_type_for`)
# and forgotten here once that registration commits, or once another
# claimed registration of the type (not a built-in type's) writes its row
# (`_written`); a registration that
# fails after it was left pending is forgotten here with its claim
# (`_forget_pending`), a standing one of the type pending in its place.
_PENDING_REGISTRATIONS = {}
# The same, of the registrations of API versions, by type IRI (the row they
# store is the type's, whatever slug a version serves it under): the first
# version's of each, which stores the row with its slug; retried by
# `retry_registration_of`, from `get_resource_type_for_iri`.
_PENDING_IRIS = {}
# Database alias -> what `probe` found there: True (reachable and migrated),
# False (unreachable, or not migrated) or None (it could not be told: the
# probe failed otherwise). Kept while registrations keep failing, as at a
# URLconf import while the database is unreachable, where asking again would
# cost every registration a second connection timeout; forgotten when a
# registration succeeds or a pending one is retried (`retry_registration`).
_PROBED = {}
_PENDING_LOCK = threading.RLock()


@dataclass(eq=False)
class _Deferral:
    """A registration left pending (`register_or_defer`): under `key` of
    `pending` (`_PENDING_REGISTRATIONS`, by slug, where `by_slug`; else
    `_PENDING_IRIS`, by IRI), retried by `register`, which stores the type
    `type_uri`; made by the registration whose claim on that type is
    `claim` (`_Claim`; ``None`` for a built-in type's, which claims
    none)."""

    pending: dict
    key: str
    register: Callable
    type_uri: str
    claim: "_Claim | None"
    by_slug: bool


# Every registration left pending (`_Deferral`), in the order they were
# deferred. Under one key, the one pending (the key's value in its dict)
# is the last deferred by slug, the first by IRI; the others wait behind it,
# so that when it is dropped (its registration failed, `_drop_deferrals`)
# the next one standing is pending in its place. Those under a key no longer
# pending (retried, or registered since) are forgotten when the key is next
# deferred. Guarded by `_PENDING_LOCK`.
_DEFERRALS: list[_Deferral] = []


def _drop_deferrals(dropped: Callable[[_Deferral], bool]) -> None:
    """Forget the deferrals for which `dropped(deferral)` is true
    (`_DEFERRALS`). A key whose pending registration is one of them is
    given the next one still waiting under it (the last by slug, the
    first by IRI), or forgotten when none is; a key whose pending
    registration is another's (deferred since, or set otherwise) keeps
    it. Run holding `_PENDING_LOCK`."""
    gone = [deferral for deferral in _DEFERRALS if dropped(deferral)]
    if not gone:
        return
    _DEFERRALS[:] = [
        deferral
        for deferral in _DEFERRALS
        if not any(deferral is other for other in gone)
    ]
    for deferral in gone:
        pending, key = deferral.pending, deferral.key
        if pending.get(key) is not deferral.register:
            continue
        waiting = [
            other
            for other in _DEFERRALS
            if other.pending is pending and other.key == key
        ]
        if not waiting:
            del pending[key]
        else:
            pending[key] = (waiting[-1] if deferral.by_slug else waiting[0]).register


def _forget_pending(claim: "_Claim") -> None:
    """Forget what the registration whose claim is `claim` left pending, as
    `_drop_deferrals` does: its claim is withdrawn (it failed, or its
    ``api()`` build did), or its API version forgotten, so its retry would
    write a row no API registers, over a corrected registration's. A
    registration of the type still standing stays pending."""
    with _PENDING_LOCK:
        _drop_deferrals(lambda deferral: deferral.claim is claim)


def _written(type_uri: str, slug: str) -> None:
    """Forget the registrations of the type `type_uri` pending by `slug`
    or by `type_uri`, as `_drop_deferrals` does: a registration of it
    wrote its row with `slug`, and its transaction committed, so none is
    needed for the row to be stored, and a stale one (a registration no
    API stands for) would write its own over it."""

    def of_the_row(deferral):
        if deferral.by_slug:
            pending, key = _PENDING_REGISTRATIONS, slug
        else:
            pending, key = _PENDING_IRIS, type_uri
        return (
            deferral.type_uri == type_uri
            and deferral.pending is pending
            and deferral.key == key
        )

    with _PENDING_LOCK:
        _drop_deferrals(of_the_row)


def register_or_defer(
    register,
    type_uri,
    slug,
    viewset_class,
    register_service=True,
    retry=None,
    urls_func=None,
    label=None,
    claim=None,
):
    """The routes of the resource type `slug` that `register` registers (a
    function returning its `ResourceTypeRegistration`), run in a
    transaction on `type_db`. Once that transaction commits, a claimed
    registration (with a `claim`) forgets the registrations of the type
    pending by the row's slug or by its IRI (`_written`): the row is
    stored. A built-in type's registration (no claim) forgets none: it
    may answer from its module-level cache, storing nothing, and its
    pending registration is what registers it again.

    When it fails with a database error (``OperationalError`` or
    ``ProgrammingError``: the database is unreachable, or not migrated yet,
    as when ``migrate`` or ``check`` imports the URLconf), the routes are
    still returned, built from `slug` and `viewset_class` (they need no
    database; `urls_func` builds them, default `resource_type_urls`), the
    type is added to the service catalog (`type_uri`) when
    `register_service`, and its registration is left pending
    (`_PENDING_REGISTRATIONS`): it is retried when the type is next read, so
    a process that started while the database was unreachable serves the
    type once it is back, without a restart. Until then a request for the
    type fails with the retry's error (a 500), not a 404. The retry calls
    `retry` (default: `register`). A registration by the API version `label` is
    left pending by its IRI (`_PENDING_IRIS`), which the version reads its
    type by (`get_resource_type_for_iri`). What is left pending is
    recorded with the registration's `claim` (`_Claim`, ``None`` for a
    built-in type's), and forgotten when that claim is withdrawn, should
    the registration (or its ``api()`` build) fail after
    (`_forget_pending`): a registration of the type still standing is then
    pending in its place (`_DEFERRALS`).

    The failure is logged as a warning while the database is unreachable,
    not migrated, or its migration state cannot be read (a database error;
    `migrated_and_reachable`), and as an error on a database that is
    reachable and migrated: there it is a fault (a missing grant, a schema
    out of step with the migrations) that fails every request for the type
    until it is fixed. It is an error too when the migration state cannot
    be told for another reason (a broken migration graph), which `probe`
    logs with its traceback. The answer is kept for the registrations that
    fail after it (`_PROBED`)."""
    note_type_slug(slug)
    db = type_db()
    try:
        with transaction.atomic(using=db):
            registered = register()
            urls = registered.urls
            row = getattr(registered, "resource_type", None)
            if claim is not None and row is not None:
                # A claimed registration reads and writes the row; a
                # built-in type's (no claim) may answer from its cache,
                # writing nothing, so it drops nothing pending.
                transaction.on_commit(
                    functools.partial(_written, row.type_uri, row.slug), using=db
                )
    except (OperationalError, ProgrammingError) as e:
        migrated = probe(db)
        if migrated is None:
            logger.error(
                "Could not register resource type %r (%s: %s) on database %r, "
                "whose migration state could not be told (logged above): "
                "requests for it fail until its registration succeeds. Its "
                "routes are served, and its registration is retried when it is "
                "next read.",
                slug,
                type(e).__name__,
                e,
                db,
            )
        elif migrated:
            logger.error(
                "Could not register resource type %r (%s: %s) on database %r, "
                "which is reachable and migrated: requests for it fail until "
                "its registration succeeds. Its routes are served, and its "
                "registration is retried when it is next read.",
                slug,
                type(e).__name__,
                e,
                db,
            )
        else:
            logger.warning(
                "Could not register resource type %r (%s: %s): database %r is "
                "unreachable or not migrated (as before the first migrate). Its "
                "routes are served, and it is registered when it is next read.",
                slug,
                type(e).__name__,
                e,
                db,
            )
        by_slug = label is None
        pending, key = (
            (_PENDING_REGISTRATIONS, slug) if by_slug else (_PENDING_IRIS, type_uri)
        )
        deferral = _Deferral(pending, key, retry or register, type_uri, claim, by_slug)
        with _PENDING_LOCK:
            if key not in pending:
                # What waited under it was registered, or forgotten.
                _DEFERRALS[:] = [
                    other
                    for other in _DEFERRALS
                    if not (other.pending is pending and other.key == key)
                ]
            _DEFERRALS.append(deferral)
            if by_slug:
                pending[key] = deferral.register
            else:
                # The first version's registration stays pending: the row
                # takes the slug of the first registration (spec §2).
                pending.setdefault(key, deferral.register)
        if register_service:
            services.add_service(type_uri, slug)
        return (urls_func or resource_type_urls)(slug, viewset_class)
    with _PENDING_LOCK:
        _PROBED.pop(db, None)
    return urls


def probe(alias):
    """`migrated_and_reachable` for database `alias`, or ``None`` when it
    raises (not a database error: a broken migration graph, of any app, a
    misconfigured database), which is logged as an error with its traceback
    on the ``scrud_django.registration`` logger. The answer is kept
    (`_PROBED`) for the registrations that fail after it."""
    with _PENDING_LOCK:
        if alias in _PROBED:
            return _PROBED[alias]
    try:
        migrated = migrated_and_reachable(alias)
    except Exception as error:  # noqa: BLE001
        # Log and go on: the URLconf import must not fail on it.
        logger.error(
            "Could not tell whether database %r is reachable and migrated: %s: %s",
            alias,
            type(error).__name__,
            error,
            exc_info=True,
        )
        migrated = None
    with _PENDING_LOCK:
        _PROBED[alias] = migrated
    return migrated


def migrated_and_reachable(alias):
    """Whether database `alias` can be reached and has all of scrud_django's
    migrations applied (`scrud_django.checks.scrud_migrations_pending`).
    ``False`` on a database error (``OperationalError``,
    ``ProgrammingError``, ``InterfaceError``): the database is unreachable,
    or its migration table cannot be read. Any other error, such as a broken
    migration graph (``NodeNotFoundError``, ``BadMigrationError``, of any
    app), ``ConnectionDoesNotExist`` or ``ImproperlyConfigured``, is raised:
    it says nothing about the database."""
    from scrud_django.checks import scrud_migrations_pending

    try:
        return not scrud_migrations_pending(alias)
    except (OperationalError, ProgrammingError, InterfaceError):
        return False


def retry_registration(slug):
    """Register the resource type `slug` if its registration is pending
    (`register_or_defer`; `_retry_pending` of `_PENDING_REGISTRATIONS`).

    A pending type registered under another slug (its stored row's, kept
    outside ``DEBUG``) than the one its routes were built for raises
    ``ImproperlyConfigured``: its routes would read a type that is not
    there."""

    def check(registration):
        registered = registration.resource_type
        if registered.slug != slug:
            raise ImproperlyConfigured(
                f"The resource type {registered.type_uri!r} is stored with "
                f"the slug {registered.slug!r}, but its routes were built "
                f"for {slug!r}: register it with its stored slug, or under "
                "DEBUG to store the new one."
            )

    _retry_pending(_PENDING_REGISTRATIONS, slug, check=check)


def retry_registration_of(type_uri):
    """Register the resource type `type_uri` if an API version's
    registration of it is pending (`register_or_defer` with a `label`;
    `_retry_pending` of `_PENDING_IRIS`). Its stored row's slug is not
    compared with any: a version reads its type by IRI."""
    _retry_pending(_PENDING_IRIS, type_uri)


def _retry_pending(pending, key, check=None):
    """Run the registration pending in `pending` (`_PENDING_REGISTRATIONS`
    by slug, or `_PENDING_IRIS` by IRI) under `key`, if any, in a
    transaction on `type_db` (a savepoint inside the caller's), raising its
    error if it fails again; ``check(registration)`` (when given) is asked
    of what it returns inside that transaction, and may raise. It is
    forgotten as pending once that transaction commits, and logged then,
    with the other registrations of the type pending by its row's slug or
    IRI (`_written`): if the caller's is rolled back (a refused write), so
    is the registration, and it is retried on the next read. A retry also
    forgets what `probe` found on `type_db`: a registration that fails
    after it asks again.

    The process lock guards `pending` (and `_PROBED`) only; the
    registration runs without it. Its row locks last until the caller's
    transaction commits, so under the lock a thread waiting for them in the
    database would hold it while the thread holding them waited for it
    (reading another pending type): a deadlock the database cannot detect.
    Two threads of a process may then register the same type at once, as
    two processes may (``type-registration-race`` in
    ``docs/follow-ups.md``)."""
    with _PENDING_LOCK:
        register = pending.get(key)
    if register is None:
        return
    db = type_db()
    with _PENDING_LOCK:
        _PROBED.pop(db, None)
    with transaction.atomic(using=db):
        registration = register()
        if check is not None:
            check(registration)

        def forget():
            with _PENDING_LOCK:
                if pending.get(key) is not register:
                    return
                del pending[key]
                row = getattr(registration, "resource_type", None)
                if row is not None:
                    _written(row.type_uri, row.slug)
            logger.info("Registered resource type %r, which was pending.", key)

        transaction.on_commit(forget, using=db)


class ResourceRegistration:
    @staticmethod
    def register(content: str, register_type: str) -> Resource:
        """
        Register resource content for the given resource type name.

        Parameters
        ----------
        content : dict
        register_type : str

        Returns
        -------
        Resource

        """
        resource_type = get_resource_type_for(register_type, using=type_db())
        resource = Resource(content=content, resource_type=resource_type)
        resource = ResourceRegistration.register_instance(resource)
        return resource

    @staticmethod
    def register_instance(resource: Resource) -> Resource:
        """
        Register the resource for the given resource type.

        Parameters
        ----------
        resource : Resource
        resource_type : ResourceType

        Returns
        -------
        Resource

        """
        db = write_db(resource)
        with transaction.atomic(using=db):
            lock_if_workflow_policy(resource.resource_type, db)
            resource.etag = uuid4().hex
            resource.modified_at = timezone.now()
            if resource.resource_type.uses_reversion:
                with reversion.create_revision():
                    resource.save(using=db)
                    reversion.set_comment('Add Resource')
            else:
                resource.save(using=db)
        return resource

    @staticmethod
    def update(content: str, register_type: str, slug: str) -> Resource:
        """
        Update resource content for the given resource type name and slug.

        In one transaction on `write_db`: take `lock_if_workflow_policy`, read
        the resource with its row locked (`get_locked_resource`) and write it
        (`update_locked`). Nothing is read through the read router.

        Parameters
        ----------
        content : dict
        register_type : str
        slug : str

        Returns
        -------
        Resource

        """
        db = write_db()
        with transaction.atomic(using=db):
            resource_type = get_resource_type_for(register_type, using=type_db())
            lock_if_workflow_policy(resource_type, db)
            # note: for now slug is used as ID
            resource = get_locked_resource(resource_type, slug, db)
            return ResourceRegistration.update_locked(
                resource, content, resource_type=resource_type, using=db
            )

    @staticmethod
    def update_locked(
        resource: Resource, content, *, resource_type: ResourceType, using: str
    ) -> Resource:
        """
        Write `content` to `resource`, a row the caller read on database
        `using`, inside its transaction there, after it took
        `lock_if_workflow_policy` and then locked the row
        (`get_locked_resource`), in that order. `resource_type` is the
        resource's type (its row is not written). The instance is saved as it is:
        the row is not read again, so what the caller checked is what is
        written over. `update` and the API's PUT use it.
        """
        resource.resource_type = resource_type
        resource.content = content
        resource.etag = uuid4().hex
        resource.modified_at = timezone.now()
        if resource_type.uses_reversion:
            with reversion.create_revision():
                resource.save(using=using)
                reversion.set_comment('Change Resource')
        else:
            resource.save(using=using)
        return resource

    @staticmethod
    def delete(register_type: str, slug: str):
        """
        Delete resource for the given resource type name and slug.

        In one transaction on `write_db`: take `lock_if_workflow_policy`, read
        the resource with its row locked (`get_locked_resource`) and delete it
        (`delete_locked`).

        Parameters
        ----------
        register_type : str
        slug : str

        """
        db = write_db()
        with transaction.atomic(using=db):
            resource_type = get_resource_type_for(register_type, using=type_db())
            lock_if_workflow_policy(resource_type, db)
            # note: for now slug is used as ID
            resource = get_locked_resource(resource_type, slug, db)
            ResourceRegistration.delete_locked(
                resource, resource_type=resource_type, using=db
            )

    @staticmethod
    def delete_locked(resource: Resource, *, resource_type: ResourceType, using: str):
        """
        Delete `resource`, read and locked as for `update_locked`.
        `resource_type` is its type (its row is not written). `delete` and the
        API's DELETE use it.
        """
        resource.delete(using=using)


JSON_SCHEMA_REGISTRATION_ = None
JSON_SCHEMA_RESOURCE_TYPE_ = None
JSON_LD_RESOURCE_TYPE_ = None
JSON_LD_REGISTRATION_ = None
INDEXING_POLICY_RESOURCE_TYPE_ = None
INDEXING_POLICY_REGISTRATION_ = None
WORKFLOW_POLICY_RESOURCE_TYPE_ = None
WORKFLOW_POLICY_REGISTRATION_ = None
WORKFLOW_POLICY_REVISION_RESOURCE_TYPE_ = None
WORKFLOW_POLICY_REVISION_REGISTRATION_ = None


def _static_document(name):
    """The text of the document `name` of ``scrud_django.static``."""
    return importlib.resources.files("scrud_django.static").joinpath(name).read_text()


# What `ResourceTypeRegistration` takes for each built-in type (`_BUILT_INS`,
# `built_in_type_specs`).
_JSON_SCHEMA_TYPE = MappingProxyType(
    {
        "resource_type_uri": "http://json-schema.org/draft-04/schema",
        "revision": "1",
        "schema_uri": "http://json-schema.org/draft-04/schema",
        "slug": "json-schema",
    }
)
_JSON_LD_TYPE = MappingProxyType(
    {
        "resource_type_uri": "http://www.w3.org/ns/json-ld#context",
        "revision": "1",
        "slug": "json-ld",
    }
)
_INDEXING_POLICY_TYPE = MappingProxyType(
    {
        "resource_type_uri": "http://api.openteams.com/json-ld/IndexingPolicy",
        "revision": "1",
        "slug": "indexing-policies",
        "schema_func": functools.partial(
            _static_document, "IndexingPolicy-schema.json"
        ),
        "context_func": functools.partial(_static_document, "IndexingPolicy-ld.json"),
    }
)
_WORKFLOW_POLICY_TYPE = MappingProxyType(
    {
        "resource_type_uri": WORKFLOW_POLICY_TYPE_URI,
        "revision": "1",
        "slug": "workflow-policies",
        "schema_func": functools.partial(
            _static_document, "WorkflowPolicy-schema.json"
        ),
        "context_func": functools.partial(_static_document, "WorkflowPolicy-ld.json"),
    }
)
_WORKFLOW_POLICY_REVISION_TYPE = MappingProxyType(
    {
        "resource_type_uri": WORKFLOW_POLICY_REVISION_TYPE_URI,
        "revision": "1",
        "slug": WORKFLOW_POLICY_REVISION_SLUG,
        "schema_func": functools.partial(
            _static_document, "WorkflowPolicyRevision-schema.json"
        ),
        "context_func": functools.partial(
            _static_document, "WorkflowPolicyRevision-ld.json"
        ),
    }
)


def register_json_schema_resource_type(force=False):
    global JSON_SCHEMA_RESOURCE_TYPE_
    global JSON_SCHEMA_REGISTRATION_
    if JSON_SCHEMA_RESOURCE_TYPE_ is None or force:
        JSON_SCHEMA_REGISTRATION_ = ResourceTypeRegistration(
            **_JSON_SCHEMA_TYPE, build_urls=False
        )
        JSON_SCHEMA_RESOURCE_TYPE_ = JSON_SCHEMA_REGISTRATION_.resource_type
    return JSON_SCHEMA_RESOURCE_TYPE_


def register_json_ld_resource_type(force=False):
    global JSON_LD_RESOURCE_TYPE_
    global JSON_LD_REGISTRATION_
    if JSON_LD_RESOURCE_TYPE_ is None or force:
        JSON_LD_REGISTRATION_ = ResourceTypeRegistration(
            **_JSON_LD_TYPE, build_urls=False
        )
        JSON_LD_RESOURCE_TYPE_ = JSON_LD_REGISTRATION_.resource_type
    return JSON_LD_RESOURCE_TYPE_


def register_indexing_policy_resource_type(force=False):
    global INDEXING_POLICY_RESOURCE_TYPE_
    global INDEXING_POLICY_REGISTRATION_
    if INDEXING_POLICY_RESOURCE_TYPE_ is None or force:
        INDEXING_POLICY_REGISTRATION_ = ResourceTypeRegistration(
            **_INDEXING_POLICY_TYPE, build_urls=False
        )
        INDEXING_POLICY_RESOURCE_TYPE_ = INDEXING_POLICY_REGISTRATION_.resource_type
    return INDEXING_POLICY_RESOURCE_TYPE_


def workflow_policy_resource_type(force=False):
    global WORKFLOW_POLICY_RESOURCE_TYPE_
    global WORKFLOW_POLICY_REGISTRATION_
    if WORKFLOW_POLICY_RESOURCE_TYPE_ is None or force:
        WORKFLOW_POLICY_REGISTRATION_ = ResourceTypeRegistration(
            **_WORKFLOW_POLICY_TYPE, build_urls=False
        )
        WORKFLOW_POLICY_RESOURCE_TYPE_ = WORKFLOW_POLICY_REGISTRATION_.resource_type
    return WORKFLOW_POLICY_RESOURCE_TYPE_


def workflow_policy_revision_resource_type(force=False):
    global WORKFLOW_POLICY_REVISION_RESOURCE_TYPE_
    global WORKFLOW_POLICY_REVISION_REGISTRATION_
    if WORKFLOW_POLICY_REVISION_RESOURCE_TYPE_ is None or force:
        WORKFLOW_POLICY_REVISION_REGISTRATION_ = ResourceTypeRegistration(
            **_WORKFLOW_POLICY_REVISION_TYPE, build_urls=False
        )
        WORKFLOW_POLICY_REVISION_RESOURCE_TYPE_ = (
            WORKFLOW_POLICY_REVISION_REGISTRATION_.resource_type
        )
    return WORKFLOW_POLICY_REVISION_RESOURCE_TYPE_


def register_json_file(file_contents_func, previous_revision, resource_type):
    """The resource of `resource_type` holding the JSON that
    `file_contents_func` returns (a string or the parsed value):
    `previous_revision` (the resource registered before, or ``None``)
    updated with it, or kept as it is when it already holds it (so that a
    process start writes nothing and changes no validator), else a new
    one."""
    contents = file_contents_func()
    if type(contents) is str:
        contents = json.loads(contents)
    if previous_revision and previous_revision.content == contents:
        return previous_revision
    if previous_revision:
        resource = ResourceRegistration.update(
            contents, resource_type.slug, previous_revision.id
        )
    else:
        resource = ResourceRegistration.register(contents, resource_type.slug)
    return resource


def register_json_schema(schema_func, previous_revision):
    resource_type = register_json_schema_resource_type()
    return register_json_file(schema_func, previous_revision, resource_type)


def register_json_ld_context(context_func, previous_revision):
    resource_type = register_json_ld_resource_type()
    return register_json_file(context_func, previous_revision, resource_type)


def register_indexing_policy(indexing_policy_func, previous_revision):
    resource_type = register_indexing_policy_resource_type()
    return register_json_file(indexing_policy_func, previous_revision, resource_type)


#: The media types a document type's resources are served as
#: (`TypeSpec.document_media_type`): JSON Schema's and JSON-LD contexts'.
#: ``scrud_django.ninja.negotiation.DOCUMENT_RENDERERS`` is keyed by them.
DOCUMENT_MEDIA_TYPES: frozenset[str] = frozenset(
    {"application/schema+json", "application/ld+json"}
)
DocumentMediaType = Literal["application/schema+json", "application/ld+json"]

# What `ResourceTypeRegistration` takes to store a type of each kind but its
# IRI and slug, which are the `TypeSpec`'s own: the arguments a spec may
# hold (`TypeSpec._storage`)...
_STORAGE_ARGUMENTS = {
    "json": frozenset(
        {
            "revision",
            "schema_resource",
            "schema_func",
            "schema_uri",
            "context_resource",
            "context_func",
            "context_uri",
            "indexing_policy_func",
            "uses_reversion",
            "register_service",
        }
    ),
    "computed": frozenset({"schema_func", "context_func"}),
}
# ... and those every type of the kind is stored with. A computed type has
# no list, so it is left out of the service catalog (the URL of each type's
# list), and keeps no reversion history.
_KIND_ARGUMENTS = {
    "json": MappingProxyType({}),
    "computed": MappingProxyType({"uses_reversion": False, "register_service": False}),
}


@dataclass(frozen=True)
class _BuiltIn:
    """A built-in type: what `ResourceTypeRegistration` takes to store it
    (`arguments`), the function registering it through its module-level
    cache, the global name of its cached registration and the media type of
    its documents."""

    arguments: Mapping[str, Any]
    register: Callable[..., Any]
    registration_name: str
    document_media_type: str | None


# The built-in types (`built_in_type_specs`), by slug.
_BUILT_INS = MappingProxyType(
    {
        built_in.arguments["slug"]: built_in
        for built_in in (
            _BuiltIn(
                _JSON_SCHEMA_TYPE,
                register_json_schema_resource_type,
                "JSON_SCHEMA_REGISTRATION_",
                "application/schema+json",
            ),
            _BuiltIn(
                _JSON_LD_TYPE,
                register_json_ld_resource_type,
                "JSON_LD_REGISTRATION_",
                "application/ld+json",
            ),
            _BuiltIn(
                _INDEXING_POLICY_TYPE,
                register_indexing_policy_resource_type,
                "INDEXING_POLICY_REGISTRATION_",
                None,
            ),
            _BuiltIn(
                _WORKFLOW_POLICY_TYPE,
                workflow_policy_resource_type,
                "WORKFLOW_POLICY_REGISTRATION_",
                None,
            ),
            _BuiltIn(
                _WORKFLOW_POLICY_REVISION_TYPE,
                workflow_policy_revision_resource_type,
                "WORKFLOW_POLICY_REVISION_REGISTRATION_",
                None,
            ),
        )
    }
)
# The slugs of the built-in types, by IRI.
_BUILT_IN_SLUGS = MappingProxyType(
    {
        built_in.arguments["resource_type_uri"]: slug
        for slug, built_in in _BUILT_INS.items()
    }
)


def built_in_slug(type_uri: str) -> str | None:
    """The slug of the built-in type `type_uri` (`built_in_type_specs`),
    ``None`` for any other type."""
    return _BUILT_IN_SLUGS.get(type_uri)


def _no_arguments() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True, kw_only=True)
class TypeSpec:
    """A resource type as every front end registers it, without any of their
    routes: its kind (``"json"``, stored; ``"computed"``), IRI, slug, hooks
    (`options`: a computed type's, and only its, have a ``compute``) and
    the media type its resources are served as when it is a document type
    (one of `DOCUMENT_MEDIA_TYPES`: ``"application/schema+json"`` for JSON
    Schema, ``"application/ld+json"`` for JSON-LD contexts; ``None``
    otherwise, and always for a computed type). On ninja, the media type does
    what the viewset class a DRF registration chooses
    (``JsonSchemaViewSet``, ``JsonLdViewSet``) does.

    Build one with `json_resource_type_spec`, `computed_resource_type_spec`
    or `built_in_type_specs`, which also give it the rest of what
    `ResourceTypeRegistration` takes to store it (its revision, schema,
    context, ...): those are private, and its IRI and slug are always the
    fields', so a spec derived with ``dataclasses.replace`` stores its row
    where it records its hooks. A spec whose fields disagree (an unknown
    kind, a kind or media type that is not a plain ``str``, or ``None``
    for the media type (a subclass's own ``==`` would decide their
    comparisons), an empty slug or IRI or one that is not a plain ``str``
    (a subclass's own ``__hash__`` would miss the registries keyed by it,
    and its own ``==`` decide its comparisons), a computed type without
    ``compute`` or a json one with it, a computed type with any hook but
    its ``compute`` (its ``checks``, ``object_checks`` and ``content_filter``
    would never be asked), another media type, a plain spec that reuses a
    built-in type's IRI or slug, a built-in type with hooks, IRI or slug of
    its own) is ``ImproperlyConfigured``. (A slug that is not one URL segment
    is refused by the ninja ``api()`` alone: DRF takes, for example, a dotted
    one.) `register` registers it. The DRF registrations
    (`json_resource_type`, `computed_resource_type`,
    `built_in_resource_type_urls`) register theirs with their own routes.

    A spec the helper functions build is an instance of a private subclass
    (``_BuiltTypeSpec``, which its ``repr`` shows) that carries those
    private arguments; it compares equal only to specs built the same way
    (with equal fields and arguments), never to a plain `TypeSpec` of the
    same public fields."""

    kind: Literal["json", "computed"]
    resource_type_uri: str
    slug: str
    options: TypeOptions
    document_media_type: DocumentMediaType | None
    # The arguments `ResourceTypeRegistration` stores the type with but its
    # IRI and slug (`_STORAGE_ARGUMENTS`), and whether it is a built-in type
    # (`_BUILT_INS`, by slug), which registers through its module-level
    # cache and records no hooks. Set by `_build` alone.
    _storage: Mapping[str, Any] = field(
        init=False, repr=False, hash=False, default_factory=_no_arguments
    )
    _built_in: bool = field(init=False, repr=False, default=False)

    @classmethod
    def _build(
        cls,
        *,
        storage: Mapping[str, Any] = MappingProxyType({}),
        built_in: bool = False,
        **fields,
    ) -> "TypeSpec":
        """The spec of `fields` stored with `storage` (a built-in type's
        when `built_in`): the constructor of `json_resource_type_spec`,
        `computed_resource_type_spec` and `built_in_type_specs`."""
        return _BuiltTypeSpec(**fields, _storage=storage, _built_in=built_in)

    def __post_init__(self):
        object.__setattr__(self, "_storage", MappingProxyType(dict(self._storage)))
        name = f"TypeSpec({self.slug!r})" if type(self.slug) is str else "TypeSpec"
        _refuse_names_not_plain(name, self.resource_type_uri, self.slug)
        # Before any ``in`` or ``==`` of them: a ``str`` subclass's own
        # ``==`` or ``!=`` (one answering True, or raising) would decide
        # every comparison of the spec's kind or media type.
        if type(self.kind) is not str:
            raise ImproperlyConfigured(
                f"{name}: its kind is the str 'json' or 'computed', not "
                f"a {type(self.kind).__qualname__}."
            )
        if self.document_media_type is not None and (
            type(self.document_media_type) is not str
        ):
            raise ImproperlyConfigured(
                f"{name}: its document_media_type is None or a str, not "
                f"a {type(self.document_media_type).__qualname__}."
            )
        if self.kind not in _STORAGE_ARGUMENTS:
            raise ImproperlyConfigured(
                f"{name}: its kind is 'json' or 'computed', not {self.kind!r}."
            )
        if not isinstance(self.options, TypeOptions):
            raise ImproperlyConfigured(
                f"{name}: its options are a TypeOptions, not {self.options!r}."
            )
        computed = self.kind == "computed"
        if computed != (self.options.compute is not None):
            raise ImproperlyConfigured(
                f"{name}: a computed type, and only one, has options.compute."
            )
        if computed and replace(self.options, ui_authorization=None) != TypeOptions(
            compute=self.options.compute
        ):
            raise ImproperlyConfigured(
                f"{name}: a computed type's hooks are its compute alone: its "
                "checks, object_checks and content_filter would never be asked."
            )
        if self.document_media_type is not None and (
            computed or self.document_media_type not in DOCUMENT_MEDIA_TYPES
        ):
            raise ImproperlyConfigured(
                f"{name}: a json type's document_media_type is one of "
                f"{sorted(DOCUMENT_MEDIA_TYPES)} or None, a computed type's "
                f"None, not {self.document_media_type!r}."
            )
        if not self._built_in:
            for built_in in _BUILT_INS.values():
                built_in_uri = built_in.arguments["resource_type_uri"]
                built_in_slug = built_in.arguments["slug"]
                if self.slug == built_in_slug or self.resource_type_uri == built_in_uri:
                    raise ImproperlyConfigured(
                        f"{name} ({self.resource_type_uri}): the built-in type "
                        f"{built_in_uri} has the slug {built_in_slug!r}; only "
                        "built_in_type_specs() describe it."
                    )
        unknown = set(self._storage) - _STORAGE_ARGUMENTS[self.kind]
        if unknown:
            raise ImproperlyConfigured(
                f"{name}: a {self.kind} type is not stored with {sorted(unknown)}."
            )
        if self._built_in:
            built_in = _BUILT_INS.get(self.slug)
            if (
                built_in is None
                or computed
                or self.resource_type_uri != built_in.arguments["resource_type_uri"]
                or self.document_media_type != built_in.document_media_type
                or self.options != TypeOptions()
                or self._storage
            ):
                raise ImproperlyConfigured(
                    f"{name}: a built-in type is registered as it is: it takes "
                    "no hooks, nor another IRI, slug or media type."
                )

    def with_slug(self, slug: str) -> "TypeSpec":
        """This spec served under `slug`: the same type (IRI, hooks, stored
        documents), as a version serves it under a slug of its own
        (``api(label=..., replace={"todos": spec.with_slug("tasks")})``).
        Its ``ResourceType`` row keeps the slug it was first registered
        with. A built-in type keeps its own slug (``ImproperlyConfigured``)."""
        return replace(self, slug=slug)

    def document_functions(self) -> tuple[Callable | None, Callable | None]:
        """The functions of the type's JSON Schema and JSON-LD context, as
        it is registered with them (``schema_func``, ``context_func``; each
        ``None`` when it has none): a computed type's are the documents an
        API version serves for it (``scrud_django.core.documents``)."""
        arguments = self._registration_arguments()
        return arguments.get("schema_func"), arguments.get("context_func")

    def _registration_arguments(self) -> Mapping[str, Any]:
        """What `ResourceTypeRegistration` takes to store the type: its IRI
        and slug, with its kind's arguments and its own."""
        if self._built_in:
            return _BUILT_INS[self.slug].arguments
        return {
            **_KIND_ARGUMENTS[self.kind],
            **self._storage,
            "resource_type_uri": self.resource_type_uri,
            "slug": self.slug,
        }

    def _register_row(self, force=False, *, versioned=False):
        """Store the type's row (`ResourceTypeRegistration`): a built-in
        type's through its module-level cache, registered again when
        `force`. An API version's (`versioned`) adds nothing to the
        unversioned service catalog (`_register_type` adds the version's
        entry) and keeps a stored row's slug."""
        if self._built_in:
            built_in = _BUILT_INS[self.slug]
            built_in.register(force=force)
            return globals()[built_in.registration_name]
        arguments = dict(self._registration_arguments())
        if versioned:
            arguments.update(register_service=False, keep_stored_slug=True)
        return ResourceTypeRegistration(**arguments, build_urls=False)

    def register(
        self,
        *,
        urls_func: Callable[[str], list] | None = None,
        label: str | None = None,
    ) -> list:
        """Register the type: its claim on its IRI first (one IRI is a
        stored type or a computed type in the process, whoever registers
        it: the other kind is ``ImproperlyConfigured``, naming both
        registrations and both kinds; and the process keeps the first
        stored spec registered for its IRI, unversioned or by any version:
        a spec whose representation differs from it,
        `representation_differences`, is ``ImproperlyConfigured``, naming
        both registrations and what differs; so is a computed spec
        registered again with a `label` whose ``schema_func``,
        ``context_func`` or slug differs from the one that label registered
        it with, `_refuse_other_computed`; either way nothing of it is
        registered; between unversioned registrations alone, hooks follow
        `register_type_options`' rules), then record its hooks
        (`register_type_options`, not for a built-in type: unversioned,
        they replace those registered for its IRI under the same slug, a
        different set logging a warning, while a set differing from another
        slug's, or, for a stored type, from a version's, is
        ``ImproperlyConfigured``; with a `label`, a set differing from the
        one the label registered before, or, for a stored type, from its
        unversioned registration's, is ``ImproperlyConfigured``; nothing is
        recorded then), then store its row and add it to
        the service catalog (unless `register_service` is false),
        in a transaction on `type_db` (`register_or_defer`: on a database
        error the registration is left pending, and retried when the type
        is next read; should it fail after, as when `urls_func` raises,
        it is forgotten with its claim). Nothing of a front end is built
        here.

        With a `label` (an API version's label, as ``api(label=...)``
        registers its types), the hooks and the catalog entry are that
        version's, under this spec's slug, and nothing unversioned is
        recorded; the type's row is the type's, by IRI: a stored row keeps
        its slug (the slug of the type's first registration).

        Returns its routes, ``urls_func(slug)`` (built when it registers, or
        when its registration is deferred), or ``[]`` without `urls_func`.
        A `label` no version could have is a ``ValueError``
        (`scrud_django.core.versions.check_version_label`), before anything
        is registered."""
        return self._register(urls_func=urls_func, label=label)

    def _register(
        self,
        *,
        urls_func: Callable[[str], list] | None = None,
        label: str | None = None,
        claims: list | None = None,
    ) -> list:
        """`register`, appending its claim on its IRI (`_Claim`; a built-in
        type's spec claims none) to `claims`, when given, once it is
        registered: ``api()`` withdraws them should its build fail after
        (`_withdraw_claims`)."""
        check_version_label(label, what=f"TypeSpec.register({self.slug!r})")
        register_row = self._register_row
        if label is not None:
            register_row = functools.partial(self._register_row, versioned=True)
        with _claiming_representation(self, label) as claim:
            urls = _register_type(
                self.resource_type_uri,
                self.slug,
                None if self._built_in else self.options,
                register_row,
                register_service=self._registration_arguments().get(
                    "register_service", True
                ),
                urls_func=urls_func,
                label=label,
                claim=claim,
            )
            if claims is not None and claim is not None:
                claims.append(claim)
            return urls


# The arguments a spec may hold that are no part of the type's
# representation: ``register_service`` adds the type to the service catalog
# (each API version's its own) and touches no ResourceType field, and an
# unversioned registration adds it there whatever an earlier one left out.
_UNCOMPARED_ARGUMENTS = frozenset({"register_service"})


def representation_differences(spec: TypeSpec, other: TypeSpec) -> list[str]:
    """What of `spec` and `other` (two specs of one stored type) differs but
    their slug: ``"options"`` (their hooks), ``"document_media_type"``, and
    each argument they store the type with (``"schema_func"``,
    ``"context_func"``, ``"revision"``, ...) but ``register_service`` (which
    touches no ResourceType field), sorted after them. Empty when
    they are one representation, served under any slugs. Functions (hooks,
    document functions) are the same when they are one by name, by the
    values they close over and default to (each call of a spec helper
    builds new, equal closures), by their code (two lambdas are not one)
    and, bound to an object, by that object (the same one, or an equal
    one), as `register_type_options` compares an unversioned and a
    versioned registration of a stored type (`_same_hook_code`). Their
    kinds and media types are compared type-strictly (`_same_value`; a
    `TypeSpec` holds only plain ``str`` ones). A comparison that raises an
    ``Exception`` means they differ (`_same_hooks`, `_same_argument`,
    `_same_value`): it raises no ``Exception``."""
    names = []
    if not _same_hooks(spec.options, other.options, same=_same_hook_code):
        names.append("options")
    if not _same_value(spec.document_media_type, other.document_media_type):
        names.append("document_media_type")
    if not _same_value(spec.kind, other.kind) or not _same_value(
        spec._built_in, other._built_in
    ):
        names.append("kind")
    mine, theirs = spec._storage, other._storage
    names.extend(
        sorted(
            name
            for name in (set(mine) | set(theirs)) - _UNCOMPARED_ARGUMENTS
            if not _same_argument(mine.get(name, _ABSENT), theirs.get(name, _ABSENT))
        )
    )
    return names


_ABSENT = object()


def _same_argument(value, other) -> bool:
    """Whether two arguments a type is stored with are one. Functions are
    one by `_same_hook_code`; two ``functools.partial`` objects of one
    type, when their functions are one by these rules
    (``functools.partial(SCHEMA.copy)`` built again is the same), their
    arguments and keywords, read through the ``partial`` type
    (`_partial_parts`), are the same type-strictly (`_same_value`: a
    URLconf imported again builds equal partials; arguments referring to
    themselves, or whose comparison raises, are not the same), and their
    own instance state is the same too (`_same_state`, type-strictly as
    their arguments: a partial's attributes, and a subclass's slots, which
    its ``__call__`` may read; state or arguments holding a function built
    again are not the same); any other
    callable object, a built-in method
    (``SCHEMA.copy``: the same method of the same object, by Python's
    ``==``) included, when it is of the same type and equal by its own
    ``__eq__`` (an object with none, built again, is another
    representation); a callable and an argument that is not (a function
    and ``None``, for one not given) are never one, whatever ``__eq__``
    says; two other arguments (strings, resources, ``None``) by ``==``.
    Fails closed: anything unsure is different, and a comparison that
    raises an ``Exception`` (an ``__eq__`` raising) means not the same,
    never an ``Exception`` out of ``api()``."""
    try:
        return _compared_argument(value, other)
    except Exception:  # arguments referring to themselves, an exotic __eq__
        return False


def _compared_argument(value, other) -> bool:
    """`_same_argument`, which catches what this raises."""
    if callable(value) != callable(other):
        return False
    if not callable(value):
        return bool(value == other)
    if issubclass(type(value), functools.partial) or issubclass(
        type(other), functools.partial
    ):
        if type(value) is not type(other):
            return False
        (func, *arguments), (other_func, *other_arguments) = (
            _partial_parts(value),
            _partial_parts(other),
        )
        return (
            _same_argument(func, other_func)
            and _same_value(arguments, other_arguments)
            and _same_state(value, other)
        )
    if _same_hook_code(value, other):
        return True
    if type(value) is not type(other) or getattr(value, "__code__", None) is not None:
        return False
    return bool(value == other)


#: The kind of a type IRI's registrations, as messages name it.
_KIND_NAMES = MappingProxyType({"json": "stored", "computed": "computed"})


@dataclass
class _Representation:
    """How the process registers a type IRI: its `kind` (``"json"``, a
    stored type, or ``"computed"``), the representation of a stored type
    registered first (`spec`; a computed type's is each registration's
    own, and ``None`` for one registered without a spec), and who registers
    it (`registrants`: each API version's label, ``None`` for the
    unversioned registrations, with the slug it first registered it under),
    in order, with how many of each registrant's claims stand (`claims`:
    running or registered), so that a failed claim withdraws only its
    own, and, a computed type's, the spec each API version registered it
    with first (`computed_specs`, by label), which its declaration fixes
    (`_refuse_other_computed`)."""

    kind: str
    spec: TypeSpec | None
    registrants: dict[str | None, str]
    claims: dict[str | None, int] = field(default_factory=dict)
    computed_specs: dict[str, TypeSpec] = field(default_factory=dict)


# How each type IRI is registered in the process (by IRI), unversioned and
# by API versions alike (`_claiming_representation`).
_REPRESENTATIONS: dict[str, _Representation] = {}
_REPRESENTATIONS_LOCK = threading.Lock()
# The type IRIs whose documents an API version's own-model router factories
# register (`claim_router_documents`), as (label, IRI) pairs: no type spec
# of the version may serve them. Guarded by `_REPRESENTATIONS_LOCK`.
_ROUTER_DOCUMENTS: set[tuple[str, str]] = set()


def code_claimed(type_iri: str) -> bool:
    """Whether code has claimed the type `type_iri`: a representation or
    kind registered for it, a built-in type, or a router factory's
    documents for it."""
    if built_in_slug(type_iri) is not None:
        return True
    with _REPRESENTATIONS_LOCK:
        return type_iri in _REPRESENTATIONS or any(
            iri == type_iri for _, iri in _ROUTER_DOCUMENTS
        )


# The schema hooks of the types ``ResourceTypeRegistration`` was constructed
# with (by IRI), as ``(schema_func, schema_resource)``: types registered
# without a `TypeSpec` claim nothing (`_REPRESENTATIONS`), so
# `code_declared_schemas` finds them here. Guarded by `_REPRESENTATIONS_LOCK`.
_CODE_SCHEMAS: dict[str, tuple] = {}


def _note_code_schema(iri, schema_func, schema_resource) -> None:
    if schema_func is not None or schema_resource is not None:
        with _REPRESENTATIONS_LOCK:
            _CODE_SCHEMAS[iri] = (schema_func, schema_resource)


def code_declared_schemas() -> dict[str, dict]:
    """The JSON Schema of each type registered by code (a `TypeSpec`,
    stored or computed, or a ``ResourceTypeRegistration``), by type IRI,
    where it can be had: a ``schema_func`` that returns the schema (a dict
    or its JSON text) or a ``schema_resource`` holding it. A type whose
    schema is a URI alone, or whose function raises, is left out."""
    hooks: dict[str, list] = {}
    with _REPRESENTATIONS_LOCK:
        for iri, entry in _REPRESENTATIONS.items():
            for spec in (entry.spec, *entry.computed_specs.values()):
                if spec is not None:
                    storage = spec._storage
                    hooks.setdefault(iri, []).append(
                        (storage.get("schema_func"), storage.get("schema_resource"))
                    )
        for iri, pair in _CODE_SCHEMAS.items():
            hooks.setdefault(iri, []).append(pair)
    found = {}
    for iri, pairs in hooks.items():
        for schema_func, schema_resource in pairs:
            schema = None
            try:
                if schema_func is not None:
                    schema = schema_func()
                    if type(schema) is str:
                        schema = json.loads(schema)
                elif schema_resource is not None:
                    schema = schema_resource.content
            except Exception:
                continue
            if isinstance(schema, dict):
                found.setdefault(iri, schema)
                break
    return found


def claimed_iris() -> frozenset[str]:
    """Every type IRI code has claimed (`code_claimed`)."""
    with _REPRESENTATIONS_LOCK:
        return frozenset(
            {
                *_BUILT_IN_SLUGS,
                *_REPRESENTATIONS,
                *(iri for _, iri in _ROUTER_DOCUMENTS),
            }
        )


def _registrant(label: str | None, slug: str) -> str:
    if label is None:
        return f"an unversioned API (slug {slug!r})"
    return f"the API version {label!r} (slug {slug!r})"


def _other_registrants(entry: _Representation, label: str | None) -> str:
    return " and ".join(
        _registrant(other, slug)
        for other, slug in entry.registrants.items()
        if other != label
    )


def _refuse_names_not_plain(name: str, iri, slug) -> None:
    """``ImproperlyConfigured`` (for `name`, the registration) unless the
    type IRI `iri` and the slug `slug` are non-empty plain ``str``s: a
    ``str`` subclass's own ``__hash__`` would miss the registries keyed by
    them (a claim registered before it, whose representation would then
    not be compared), and its own ``==`` would decide their comparisons."""
    for field_name, value in (("slug", slug), ("resource_type_uri", iri)):
        if type(value) is not str or not value:
            shown = (
                repr(value) if type(value) is str else f"a {type(value).__qualname__}"
            )
            raise ImproperlyConfigured(
                f"{name}: its {field_name} is a non-empty str, not {shown}."
            )


def _refuse_other_representation(spec: TypeSpec, label: str | None) -> None:
    """``ImproperlyConfigured`` when the type IRI of `spec` was registered
    with another kind (stored against computed), or, a stored type's, with
    another representation than `spec`'s (registering it for the API
    version `label`, ``None`` unversioned). A built-in type's spec is
    registered as it is, by every API. Run holding
    `_REPRESENTATIONS_LOCK`."""
    if not spec._built_in:
        _refuse_other_claim(spec.resource_type_uri, spec.slug, spec.kind, spec, label)


def _refuse_other_claim(
    iri: str, slug: str, kind: str, spec: TypeSpec | None, label: str | None
) -> None:
    """``ImproperlyConfigured`` when the type `iri` was registered with
    another kind than `kind`, whoever registered it, or, a stored type's,
    with another representation than `spec`'s (`representation_differences`).
    Kinds are compared type-strictly (`_same_value`, which raises no
    ``Exception``): one not found the same is another kind, and a kind not
    found ``"computed"`` has its representation compared. Two computed
    registrations of one IRI, by different labels or unversioned, are each
    one's own (follow-up ``versioned-computed-row-churn``); registered
    again for the label `label`, a computed type's spec is compared with
    the one the label registered it with (`_refuse_other_computed`). A
    type whose documents a router factory of the version `label`
    registered is refused as a spec there (`claim_router_documents`). An
    IRI or slug that is not a non-empty plain ``str`` is refused first
    (`_refuse_names_not_plain`: hashed otherwise, it would miss the claims
    registered before it). Run holding `_REPRESENTATIONS_LOCK`."""
    _refuse_names_not_plain("A registration of a type", iri, slug)
    if label is not None and (label, iri) in _ROUTER_DOCUMENTS:
        name = _registrant(label, slug)
        raise ImproperlyConfigured(
            f"{name[:1].upper()}{name[1:]} registers a type spec of {iri!r}, "
            "whose documents a router factory of the version registered "
            "(ApiContext.register_documents): the version would serve two "
            "sets of documents for one type. Serve the type through its "
            "spec or through the own-model router, not both."
        )
    first = _REPRESENTATIONS.get(iri)
    if first is None:
        return
    if not _same_value(first.kind, kind):
        _refuse_other_kind(first, iri, slug, kind, label)
    if _same_value(kind, "computed"):
        _refuse_other_computed(first, iri, slug, spec, label)
        return
    differing = representation_differences(first.spec, spec)
    if _unversioned_alone(first, label):
        # Among unversioned registrations alone, hooks follow
        # `register_type_options`' rules, as before versions: under another
        # slug the very same ones, under the same slug replaced (with a
        # warning).
        differing = [name for name in differing if name != "options"]
    if not differing:
        return
    name = _registrant(label, slug)
    others = _other_registrants(first, label)
    if label not in first.registrants:
        registered = f"with another representation than {others} registered first"
    elif others:
        registered = (
            f"again with another representation than it and {others} registered before"
        )
    else:
        registered = "again with another representation than it registered before"
    raise ImproperlyConfigured(
        f"{name[:1].upper()}{name[1:]} registers the stored type "
        f"{iri!r} {registered} (different "
        f"{', '.join(differing)}): a stored type has one ResourceType row, "
        "whose schema, context and indexing policy every registration "
        "writes, and one set of hooks guarding its writes, wherever it is "
        "served, so every API serving the type would check its writes "
        "against the later one. Serve one spec of the type wherever it is "
        "served (spec.with_slug(...) serves it under another slug; a hook "
        "bound to an object needs the same object, or one equal to it by "
        "an __eq__ of its own), or give the other representation a type IRI "
        "of its own."
    )


def _refuse_other_computed(
    first: _Representation,
    iri: str,
    slug: str,
    spec: TypeSpec | None,
    label: str | None,
) -> None:
    """``ImproperlyConfigured`` when the API version `label` registered the
    computed type `iri` (`first`) with a spec that differs from `spec` by
    its slug or by an argument it stores the type with (``schema_func``,
    ``context_func``, compared by `_same_argument`, as
    `representation_differences` compares a stored type's): the version's
    documents of the type (`core.documents`), which every URLconf routing
    the label serves, are its declaration's, fixed for the process. Its
    ``compute`` hook is compared as it registers
    (`core.types._register_versioned`). Another label's spec, an
    unversioned registration, and one without a spec (DRF's
    `computed_resource_type`) are not compared. Run holding
    `_REPRESENTATIONS_LOCK`."""
    earlier = first.computed_specs.get(label) if label is not None else None
    if earlier is None or spec is None:
        return
    differing = [] if earlier.slug == slug else ["slug"]
    mine, theirs = earlier._storage, spec._storage
    differing.extend(
        sorted(
            name
            for name in set(mine) | set(theirs)
            if not _same_argument(mine.get(name, _ABSENT), theirs.get(name, _ABSENT))
        )
    )
    if not differing:
        return
    name = _registrant(label, slug)
    raise ImproperlyConfigured(
        f"{name[:1].upper()}{name[1:]} registers the computed type {iri!r} "
        "again with another spec than it registered before (different "
        f"{', '.join(differing)}; slug {earlier.slug!r} before): a label's "
        "declaration is fixed for the process, and every API built for it "
        "serves the documents (JSON Schema and JSON-LD context) of the type "
        "it registered first, so another would replace them under every "
        "URLconf routing the version. Declare the type alike wherever the "
        "label is built, or give the other declaration a label of its own."
    )


@contextmanager
def claim_router_documents(label: str, iri: str):
    """Claim the type `iri`'s documents in the API version `label` for an
    own-model router factory (``ApiContext.register_documents``), for the
    block registering them: ``ImproperlyConfigured`` when the version
    serves the type through a type spec (a stored or computed type it
    registered, whose documents are its spec's; a built-in type, which
    every version serves), before anything is registered. Claimed, the
    type is the factory's in the version: a type spec of it registered
    later for `label` is refused (`_refuse_other_claim`). A claim new to
    the block is withdrawn when the block raises; the label's are
    forgotten with it (`_forget_representations`). An IRI that is not a
    non-empty plain ``str`` is refused first, as a type spec's is
    (hashed otherwise, it would miss the claims registered before it)."""
    if type(iri) is not str or not iri:
        shown = repr(iri) if type(iri) is str else f"a {type(iri).__qualname__}"
        raise ImproperlyConfigured(
            f"A router factory of the API version {label!r} registers "
            f"documents of a type whose IRI is not a non-empty str: {shown}."
        )
    with _REPRESENTATIONS_LOCK:
        entry = _REPRESENTATIONS.get(iri)
        if (entry is not None and label in entry.registrants) or iri in {
            built_in.arguments["resource_type_uri"] for built_in in _BUILT_INS.values()
        }:
            raise ImproperlyConfigured(
                f"A router factory of the API version {label!r} registers "
                f"documents of the type {iri!r}, which the version serves "
                "through a type spec: its documents are the spec's (a "
                "computed type's schema_func and context_func, a stored "
                "type's row), and others would replace them under every "
                "URLconf routing the version. Register documents only for "
                "an own-model router's type, or give it a type IRI of its "
                "own."
            )
        key = (label, iri)
        new = key not in _ROUTER_DOCUMENTS
        _ROUTER_DOCUMENTS.add(key)
    try:
        yield
    except BaseException:
        if new:
            with _REPRESENTATIONS_LOCK:
                _ROUTER_DOCUMENTS.discard(key)
        raise


def _refuse_other_kind(
    first: _Representation, iri: str, slug: str, kind: str, label: str | None
) -> None:
    name = _registrant(label, slug)
    registered = " and ".join(
        _registrant(other, other_slug)
        for other, other_slug in first.registrants.items()
    )
    raise ImproperlyConfigured(
        f"{name[:1].upper()}{name[1:]} registers the type {iri!r} as a "
        f"{_KIND_NAMES[kind]} type, which {registered} registered before as "
        f"a {_KIND_NAMES[first.kind]} type: a type IRI has one ResourceType "
        "row, whose schema, context and uses_reversion every registration "
        "writes, so wherever the stored type is served its writes would be "
        "checked against the computed type's schema, and no longer kept in "
        "its revision history. Give the computed type a type IRI of its own."
    )


def _unversioned_alone(entry: _Representation, label: str | None) -> bool:
    """Whether `entry` is registered unversioned alone, and registered
    again unversioned (`label` ``None``)."""
    return label is None and set(entry.registrants) <= {None}


def check_representations(specs, *, label: str | None = None) -> None:
    """``ImproperlyConfigured`` for the first of `specs` (registered for the
    API version `label`, ``None`` unversioned) whose type IRI was
    registered in the process with another kind (a stored type and a
    computed type, by any registrations, unversioned ones included), or,
    a stored type's, with another representation
    (`representation_differences`; `TypeSpec.register`), or, a computed
    type's registered before by `label`, with another spec
    (`_refuse_other_computed`), before any of them is registered:
    ``api()`` asks it of its specs before it builds anything."""
    with _REPRESENTATIONS_LOCK:
        for spec in specs:
            _refuse_other_representation(spec, label)


@dataclass(eq=False)
class _Claim:
    """One registration's claim on the type `iri`, for the API version
    `label` (``None``: unversioned), as `_claiming` records it: what the
    registration leaves pending (`register_or_defer`) is forgotten when
    the claim is withdrawn (`_forget_pending`)."""

    iri: str
    label: str | None


@contextmanager
def _claiming_representation(spec: TypeSpec, label: str | None):
    """Record `spec`'s claim on its type IRI (`_claiming`), registered for
    the API version `label` (``None``: unversioned), for the duration of
    the registration the block runs, yielding it (`_Claim`); none for a
    built-in type's spec (``None``)."""
    if spec._built_in:
        yield None
        return
    with _claiming(spec.resource_type_uri, spec.slug, spec.kind, spec, label) as claim:
        yield claim


@contextmanager
def _claiming(iri: str, slug: str, kind: str, spec: TypeSpec | None, label: str | None):
    """Record a claim on the type `iri`, of `kind` (``"json"`` or
    ``"computed"``, with its `spec`, ``None`` for a computed type
    registered without one), registered under `slug` for the API version
    `label` (``None``: unversioned), for the duration of the registration
    the block runs: ``ImproperlyConfigured`` first, when `iri` or `slug` is
    not a non-empty plain ``str`` or the type was registered with another
    kind or representation (`_refuse_other_representation`,
    `_refuse_other_claim`), and the claim
    withdrawn when the block raises (any exception), but no other: `label`
    stays a registrant while any claim of its stands (registered before,
    or running in another thread). The block gets the claim (`_Claim`),
    with which the registration records what it leaves pending
    (`register_or_defer`); withdrawn, the claim takes that with it
    (`_forget_pending`), and a registration of the type still standing
    stays pending."""
    claim = _Claim(iri, label)
    with _REPRESENTATIONS_LOCK:
        if spec is None:
            _refuse_other_claim(iri, slug, kind, None, label)
        else:
            _refuse_other_representation(spec, label)
        entry = _REPRESENTATIONS.setdefault(iri, _Representation(kind, spec, {}))
        entry.registrants.setdefault(label, slug)
        if kind == "computed" and spec is not None and label is not None:
            entry.computed_specs.setdefault(label, spec)
        entry.claims[label] = entry.claims.get(label, 0) + 1
    try:
        yield claim
    except BaseException:
        with _REPRESENTATIONS_LOCK:
            _withdraw_claim(entry, iri, label)
            _forget_pending(claim)
        raise
    if kind == "json":
        with _REPRESENTATIONS_LOCK:
            if entry.kind == "json" and _unversioned_alone(entry, label):
                # The hooks the unversioned registration replaced its own
                # with (its documents are the same): the ones a version
                # must bring.
                entry.spec = spec


def _withdraw_claim(entry: _Representation, iri: str, label: str | None) -> None:
    """Withdraw one claim of `label` on the type `iri` (`entry`): `label`
    stays a registrant while another claim of its stands, and the type
    is forgotten once none does. Run holding `_REPRESENTATIONS_LOCK`."""
    standing = entry.claims.get(label, 0) - 1
    if standing > 0:
        entry.claims[label] = standing
    else:
        entry.claims.pop(label, None)
        entry.registrants.pop(label, None)
        entry.computed_specs.pop(label, None)
        if not entry.registrants and _REPRESENTATIONS.get(iri) is entry:
            del _REPRESENTATIONS[iri]


def _withdraw_claims(claims) -> None:
    """Withdraw each of `claims` (`_Claim`s, as `TypeSpec._register`
    collects them), and no other: ``api()`` withdraws those of an
    unversioned build that fails after registering its types, so that a
    corrected one may register another schema or context, while the claims
    of an earlier build of the type (or a concurrent one) stand. What a
    claim's registration left pending is forgotten with it
    (`_forget_pending`: its retry would write the failed build's row over
    a corrected one's), a standing registration's staying pending. What
    else the failed build recorded (its hooks, its row when written, and
    its catalog entry) stays until replaced (follow-up
    ``failed-build-leftovers``). A claim that does not stand is a bug of
    the claims' bookkeeping (``AssertionError``, naming the type), never
    skipped."""
    with _REPRESENTATIONS_LOCK:
        for claim in claims:
            iri = claim.iri
            entry = _REPRESENTATIONS.get(iri)
            if entry is None or entry.claims.get(claim.label, 0) < 1:
                raise AssertionError(
                    f"The claim on the type {iri!r} that a failed build "
                    "registered does not stand."
                )
            _withdraw_claim(entry, iri, claim.label)
            _forget_pending(claim)


def _forget_representations(label: str) -> None:
    """Forget that the API version `label` registers the types it
    registers (``scrud_django.ninja.api._forget_version``): a type no other
    API registers may then be registered with another kind or
    representation. What its registrations left pending is forgotten with
    them (as `_forget_pending` does), a standing registration of the type
    being pending in its place."""
    with _REPRESENTATIONS_LOCK:
        for iri, entry in list(_REPRESENTATIONS.items()):
            entry.registrants.pop(label, None)
            entry.claims.pop(label, None)
            entry.computed_specs.pop(label, None)
            if not entry.registrants:
                del _REPRESENTATIONS[iri]
        for key in [key for key in _ROUTER_DOCUMENTS if key[0] == label]:
            _ROUTER_DOCUMENTS.discard(key)
        with _PENDING_LOCK:
            _drop_deferrals(
                lambda deferral: (
                    deferral.claim is not None and deferral.claim.label == label
                )
            )


@dataclass(frozen=True, kw_only=True)
class _BuiltTypeSpec(TypeSpec):
    """A `TypeSpec` built by `TypeSpec._build`. Its private fields are
    arguments of its constructor (not of `TypeSpec`'s), so that
    ``dataclasses.replace``, which builds the derived spec with the
    constructor of the spec's class, carries them over."""

    _storage: Mapping[str, Any] = field(
        repr=False, hash=False, default_factory=_no_arguments
    )
    _built_in: bool = field(repr=False, default=False)


def _register_type(
    resource_type_uri,
    slug,
    options,
    register_row,
    *,
    register_service,
    urls_func,
    label=None,
    claim=None,
):
    """Register the type `resource_type_uri` (`TypeSpec.register`): record
    its hooks `options` (unless ``None``), then store its row with
    `register_row`, ``(force=False) -> ResourceTypeRegistration``
    (`register_or_defer`, which retries it with ``force=True``). With a
    `label`, the hooks and the catalog entry (when `register_service`)
    are that version's, under `slug`, whatever slug the row keeps. What it
    leaves pending is recorded with its `claim` (`_Claim`). Returns
    ``urls_func(slug)``, or ``[]`` without `urls_func`."""
    if options is not None:
        register_type_options(resource_type_uri, options, slug=slug, label=label)
    if label is not None and register_service:
        services.add_service(resource_type_uri, slug, label=label)

    def urls(slug, viewset_class=None):
        return [] if urls_func is None else urls_func(slug)

    def register():
        registered = register_row()
        registered.urls = urls(slug)
        return registered

    return register_or_defer(
        register,
        resource_type_uri,
        slug,
        None,
        register_service=register_service and label is None,
        # A retry registers the type again rather than return a built-in
        # one cached: one registered (as another type's document type) in
        # a transaction that was then rolled back is cached but not
        # stored. It builds no routes: they were returned at the first
        # try.
        retry=functools.partial(register_row, force=True),
        urls_func=urls,
        label=label,
        claim=claim,
    )


def json_resource_type_spec(
    resource_type_uri: str,
    slug: str,
    *,
    revision: str = "1",
    schema_resource: Resource | None = None,
    schema_func=None,
    schema_uri: str | None = None,
    context_resource: Resource | None = None,
    context_func=None,
    context_uri: str | None = None,
    indexing_policy_func=None,
    uses_reversion: bool = True,
    register_service: bool = True,
    checks=(),
    object_checks=(),
    content_filter: bool = False,
    document_media_type: DocumentMediaType | None = None,
    options: TypeOptions | None = None,
) -> TypeSpec:
    """The `TypeSpec` of a stored json resource type, from the arguments of
    `json_resource_type` (see it for the hooks; keyword-only here) but its
    ``viewset_class`` and its ``indexing_policy_resource``, which it never
    stored (``json-resource-type-indexing-policy`` in docs/follow-ups.md),
    and its `document_media_type` (``None``: plain JSON; else one of
    `DOCUMENT_MEDIA_TYPES`, ``ImproperlyConfigured`` for another).

    `options` are the type's hooks beyond `checks`, `object_checks` and
    `content_filter` (`scrud_django.core.types.TypeOptions`: its write and
    read behaviour, its ``methods``, its ``ui_authorization``; not a
    ``compute``, which a computed type alone has), merged with those three:
    one set both there and in `options`, to another value, is a
    ``TypeError``; one ``compute`` is ``ImproperlyConfigured``, as for any
    json type."""
    for name, hook in (
        ("schema_func", schema_func),
        ("context_func", context_func),
        ("indexing_policy_func", indexing_policy_func),
    ):
        if hook is not None and not callable(hook):
            raise TypeError(
                f"json_resource_type_spec({slug!r}): {name} is not callable"
            )
    return TypeSpec._build(
        kind="json",
        resource_type_uri=resource_type_uri,
        slug=slug,
        options=_merged_options(
            slug,
            options,
            checks=tuple(checks),
            object_checks=tuple(object_checks),
            content_filter=content_filter,
        ),
        document_media_type=document_media_type,
        storage={
            "revision": revision,
            "schema_resource": schema_resource,
            "schema_func": schema_func,
            "schema_uri": schema_uri,
            "context_resource": context_resource,
            "context_func": context_func,
            "context_uri": context_uri,
            "indexing_policy_func": indexing_policy_func,
            "uses_reversion": uses_reversion,
            "register_service": register_service,
        },
    )


def _merged_options(slug, options, **hooks) -> TypeOptions:
    """`options` (``None``: none) with `hooks` (``checks``, ``object_checks``
    and ``content_filter``, as `json_resource_type_spec` takes them) set:
    ``TypeError`` for one that `options` sets to another value (each unset
    one is its default)."""
    if options is None:
        return TypeOptions(**hooks)
    if not isinstance(options, TypeOptions):
        raise TypeError(
            f"json_resource_type_spec({slug!r}): options is a TypeOptions, "
            f"not {options!r}."
        )
    unset = TypeOptions()
    merged = {}
    for name, value in hooks.items():
        own = getattr(options, name)
        if value == getattr(unset, name) or value == own:
            continue
        if own != getattr(unset, name):
            raise TypeError(
                f"json_resource_type_spec({slug!r}): {name}= and options."
                f"{name} differ; set it in one of them."
            )
        merged[name] = value
    return replace(options, **merged) if merged else options


def computed_resource_type_spec(
    resource_type_uri: str, slug: str, schema_func, context_func, *, compute
) -> TypeSpec:
    """The `TypeSpec` of a computed, read-only resource type (see
    `computed_resource_type`), whose content is `compute`, ``(request, key)
    -> Mapping`` (``ImproperlyConfigured`` for ``compute=None``,
    ``TypeError`` for one that is not callable; leaving it out is a
    ``TypeError`` too, as it is a required keyword)."""
    if compute is None:
        raise ImproperlyConfigured(
            f"computed_resource_type_spec({slug!r}) needs compute=."
        )
    return TypeSpec._build(
        kind="computed",
        resource_type_uri=resource_type_uri,
        slug=slug,
        options=TypeOptions(compute=compute),
        document_media_type=None,
        storage={"schema_func": schema_func, "context_func": context_func},
    )


def json_resource_type(
    resource_type_uri: str,
    slug: str,
    revision: str = '1',
    schema_resource: Resource = None,
    schema_func=None,
    schema_uri: str = None,
    context_resource: Resource = None,
    context_func=None,
    context_uri: str = None,
    viewset_class: object = None,
    indexing_policy_resource: Resource = None,
    indexing_policy_func=None,
    uses_reversion: bool = True,
    register_service: bool = True,
    checks=(),
    object_checks=(),
    content_filter: bool = False,
    ui_authorization: str | None = None,
):
    """Registration of a single json resource type. Callers **should** provide one and
    only one of `schema_resource, schema_path, schema_uri` as well as one and only  one
    of `context_resource, context_path, context_uri`.

    Its hooks (`scrud_django.core.types.TypeOptions`), honoured by every front
    end, can only refuse what the grants allow, superusers' included (as an
    ``IsAuthorized`` subclass refuses them):

    - `checks`: callables ``(request, resource_type, body, context) -> bool``,
      which govern writes: asked of a write in each context it writes, of
      the stored resource of a PUT, PATCH or DELETE in each of its contexts
      (a resource in a refused context is neither deleted nor moved out of
      it: 403), of a saved resource in each of its contexts and of a
      workflow transition in each context it is authorized in. They never
      hide a read: a type that wants both registers both;
    - `object_checks`: callables ``(request, resource_type, obj) -> bool``,
      which govern reads and objects: asked of a resource's content wherever
      its object is checked (the detail route of every method, each listed
      resource, the saved resource). A refused one is hidden (404), and
      writing a resource they would hide is refused (403, after the save,
      which is rolled back);
    - `content_filter`: the list filters on its query parameters (on DRF,
      ``ResourceContentFilter`` among the type's view's ``filter_backends``,
      `content_filtered_viewset`).

    They replace any registered for the type's IRI before
    (`register_type_options`; a different set logs a warning),
    even when the registration is deferred.

    The UI app reads through the core alone, so it refuses (404) a type
    whose `viewset_class` is a custom one (`drf_only_authorization_of`:
    its ``IsAuthorized`` subclasses, their compositions and its own methods
    are DRF's only), unless the type declares both `checks` and
    `object_checks` (its rules, as the core asks them), or
    `ui_authorization` is ``"core"``: the core's checks (its grants and
    hooks) are complete for it (``TypeOptions.ui_authorization``).

    Returns the type's routes. When the database fails (unreachable, or not
    migrated yet), they are returned all the same and the registration is
    retried when the type is next read (`register_or_defer`).
    """
    from scrud_django.drf import views

    # Not stored, as it never was (``json-resource-type-indexing-policy`` in
    # docs/follow-ups.md).
    del indexing_policy_resource
    spec = json_resource_type_spec(
        resource_type_uri,
        slug,
        revision=revision,
        schema_resource=schema_resource,
        schema_func=schema_func,
        schema_uri=schema_uri,
        context_resource=context_resource,
        context_func=context_func,
        context_uri=context_uri,
        indexing_policy_func=indexing_policy_func,
        uses_reversion=uses_reversion,
        register_service=register_service,
        checks=checks,
        object_checks=object_checks,
        content_filter=content_filter,
    )
    if ui_authorization is not None:
        spec = replace(
            spec, options=replace(spec.options, ui_authorization=ui_authorization)
        )
    viewset_class = viewset_class or views.ResourceViewSet
    if content_filter:
        viewset_class = content_filtered_viewset(viewset_class)
    return spec.register(
        urls_func=functools.partial(resource_type_urls, viewset_class=viewset_class)
    )


def content_filtered_viewset(viewset_class):
    """`viewset_class` with ``ResourceContentFilter`` among its
    ``filter_backends`` (last): itself when it has it, else a subclass of
    it, so that no other type's view gains it."""
    from scrud_django.drf.filters import ResourceContentFilter

    backends = list(viewset_class.filter_backends)
    if ResourceContentFilter in backends:
        return viewset_class
    return type(
        viewset_class.__name__,
        (viewset_class,),
        {
            "__module__": viewset_class.__module__,
            "__qualname__": viewset_class.__qualname__,
            "__doc__": viewset_class.__doc__,
            "filter_backends": [*backends, ResourceContentFilter],
            _CONTENT_FILTERED_FROM: viewset_class,
        },
    )


def computed_resource_type(
    resource_type_uri: str,
    slug: str,
    schema_func,
    context_func,
    viewset_class=None,
    compute=None,
    ui_authorization: str | None = None,
):
    """Registration of a computed, read-only resource type
    (`scrud_django.drf.computed.ComputedResourceViewSet`): its `ResourceType` row
    (so ``get_resource_type_for(slug)`` works, and a published branch's prefix
    claims the slug), but only the route ``<slug>/<key>/`` (named
    ``<slug>-detail``): no list route, and no reversion. The key is the URL
    keyword ``slug``, which the view passes to ``compute``.

    Returns the type's routes; the registration is retried when the type is
    next read after a database error (`register_or_defer`). A
    computed type has no list, so it is left out of the service catalog (the
    URL of each type's list).

    Its content is `compute`, ``(request, key) -> Mapping``, recorded as the
    type's (`register_type_options`, replacing any registered for its IRI
    before), which ``ComputedResourceViewSet.compute`` calls unless
    `viewset_class` overrides it. `viewset_class` defaults to
    ``ComputedResourceViewSet``; one of the two is needed. The UI app
    serves it only with `compute`, and with a custom `viewset_class` only
    when `ui_authorization` is ``"core"`` (see `json_resource_type`)."""
    from scrud_django.drf.computed import ComputedResourceViewSet

    if viewset_class is None and compute is None:
        raise ImproperlyConfigured(
            f"computed_resource_type({slug!r}) needs compute= or viewset_class=."
        )
    viewset_class = viewset_class or ComputedResourceViewSet
    urls_func = functools.partial(computed_urls, viewset_class=viewset_class)
    if compute is not None:
        spec = computed_resource_type_spec(
            resource_type_uri, slug, schema_func, context_func, compute=compute
        )
        if ui_authorization is not None:
            spec = replace(
                spec,
                options=replace(spec.options, ui_authorization=ui_authorization),
            )
        return spec.register(urls_func=urls_func)
    # Its `viewset_class` computes the content: it has no `TypeSpec` (whose
    # computed type has a ``compute``), and records no hooks but empty ones.
    arguments = {
        **_KIND_ARGUMENTS["computed"],
        "resource_type_uri": resource_type_uri,
        "slug": slug,
        "schema_func": schema_func,
        "context_func": context_func,
    }

    def register_row(force=False):
        return ResourceTypeRegistration(**arguments, build_urls=False)

    # It claims its IRI as a computed type all the same.
    with _claiming(resource_type_uri, slug, "computed", None, None) as claim:
        return _register_type(
            resource_type_uri,
            slug,
            TypeOptions(ui_authorization=ui_authorization),
            register_row,
            register_service=False,
            urls_func=urls_func,
            claim=claim,
        )


def computed_urls(slug, viewset_class):
    """The detail route of a computed type: ``<slug>/<str:slug>/``, its view
    marked with what `viewset_class` authorizes beyond the core's checks
    (`scrud_django.core.types.mark_route`, `drf_only_authorization_of`),
    noted outside any URL namespace (`scrud_django.core.urls.note_api_routes`)."""
    note_api_routes([slug], namespace=None)
    note_fixed_slugs(None, [slug])
    detail = mark_route(
        viewset_class.as_view(
            {'get': 'retrieve', 'head': 'retrieve'}, resource_type_name=slug
        ),
        drf_only_authorization_of(viewset_class),
        slug,
    )
    name = ResourceType(slug=slug).route_name_detail()
    return [path(f'{slug}/<str:slug>/', detail, name=name)]


#: The route name prefixes of scoped-rbac's lists, by model: DRF's
#: (``scoped_rbac.urls``), then its ninja router's (``scoped_rbac.ninja.api``).
ROLE_LIST_ROUTES = MappingProxyType(
    {
        "Role": ("role", "scoped-rbac-role"),
        "RoleAssignment": ("roleassignment", "scoped-rbac-roleassignment"),
    }
)


def register_role_services(*, label=None):
    """Add scoped-rbac's roles and role assignments to the service catalog
    (by their collection type URIs), each on the front end serving the
    request (`ROLE_LIST_ROUTES`): ``scrud_django.drf.urls`` and the ninja API
    (``scrud_django.ninja.api``), which mount them, both call it; a
    versioned API to its `label`'s catalog (a `label` no version could have
    is a ``ValueError``, before anything is added)."""
    check_version_label(label, what="register_role_services")
    from scoped_rbac.models import Role, RoleAssignment

    from scrud_django import collection_type_uri_for

    for model in (Role, RoleAssignment):
        services.add_service(
            collection_type_uri_for(model.resource_type.iri),
            ROLE_LIST_ROUTES[model.__name__],
            label=label,
        )


def built_in_type_specs():
    """The `TypeSpec`s of the built-in resource types: JSON Schema and JSON-LD
    context documents, indexing policies and workflow policies. Each
    registers through its module-level cache (`register_json_schema_resource_type`
    and the others), and records no hooks."""
    return [
        TypeSpec._build(
            kind="json",
            resource_type_uri=built_in.arguments["resource_type_uri"],
            slug=slug,
            options=TypeOptions(),
            document_media_type=built_in.document_media_type,
            built_in=True,
        )
        for slug, built_in in _BUILT_INS.items()
    ]


def built_in_resource_type_urls():
    """The routes of the built-in resource types (JSON Schema, JSON-LD
    context, indexing policy and workflow policy documents), each registered
    first, or its registration left pending on a database error
    (`register_or_defer`). ``scrud_django.drf.urls`` serves them."""
    from scrud_django.drf import views

    viewsets = {"json-schema": views.JsonSchemaViewSet, "json-ld": views.JsonLdViewSet}
    urls = []
    for spec in built_in_type_specs():
        viewset_class = viewsets.get(spec.slug, views.ResourceViewSet)
        urls.extend(
            spec.register(
                urls_func=functools.partial(
                    resource_type_urls, viewset_class=viewset_class
                )
            )
        )
    return urls


def resource_types(*args):
    """Convenience function to make the configuration of resource type registrations
    more readable.
    """
    ret = []
    for urls in args:
        ret.extend(urls)
    return ret
