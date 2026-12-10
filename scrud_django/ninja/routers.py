"""The ninja front end's per-type routers: each operation a thin adapter over
the core facade (`scrud_django.core`), answering as the DRF route does."""

import functools
import inspect
from contextlib import contextmanager

from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.paginator import InvalidPage
from django.http import Http404, HttpResponse, HttpResponseNotAllowed
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext
from ninja import Router
from ninja.errors import HttpError
from scoped_rbac import access, problems
from scoped_rbac.ninja import request_json, resolve_user
from scrudful._adapter import expose_headers, set_validator_headers
from scrudful._django import aware, conditional_response, precondition_headers
from scrudful._hsr import is_preflight
from scrudful.conditional import http_timestamp, quote_etag
from scrudful.ninja import Entity, ScrudfulRouter, described, scrudful

from scrud_django.core import documents, lists, resources, writes
from scrud_django.core import urls as core_urls
from scrud_django.core.bodies import check_body
from scrud_django.core.collections import collection_context, collection_schema
from scrud_django.core.errors import precondition_answer
from scrud_django.core.families import collection_type_for_slug
from scrud_django.core.types import (
    SAFE_METHODS,
    mark_route,
    requirement_for,
)
from scrud_django.core.urls import absolute_reverse
from scrud_django.core.versions import serving_label
from scrud_django.ninja import negotiation
from scrud_django.ninja.entry import entry
from scrud_django.ninja.versions import ApiContext
from scrud_django.registration import (
    TypeSpec,
    get_resource_type_for,
    get_resource_type_for_iri,
    type_db,
    write_db,
)

#: The request attribute holding the resource a PUT wrote, which scrudful's
#: second `load` (after a 2xx PUT, for its validators and Links) returns.
WRITTEN_ATTR = "_scrud_ninja_written"

#: The request attribute holding the API serving the request
#: (`_noting_serving_api`).
API_ATTR = "_scrud_ninja_api"

#: The request attribute caching the request's resource type.
TYPE_ATTR = "_scrud_ninja_resource_type"

#: The methods whose answer is the item as its reader gets it (`type_router`).
READ_METHODS = frozenset({"GET", "HEAD"})

#: The methods whose row an item operation reads locked, in the request's
#: write transaction (`scrud_django.ninja.entry`).
LOCKED_METHODS = frozenset({"PUT", "DELETE"})


#: The methods whose answer on a document type's detail route is the
#: document (``DocumentResourceViewSet.serves_document``: its retrieve and
#: update actions), served as the type's media type (`_as_document`).
DOCUMENT_METHODS = frozenset({"GET", "HEAD", "PUT"})  # not negotiation's

#: The media type of HTML, which a ninja route never answers.
HTML = "text/html"

#: The media types of the collection documents (`collections_router`).
SCHEMA_JSON = "application/schema+json"
LD_JSON = "application/ld+json"

#: The collection documents' route names, as the DRF routes name them.
COLLECTION_ROUTES = {
    "collections-json-schema": (collection_schema, SCHEMA_JSON),
    "collections-json-ld": (collection_context, LD_JSON),
}

#: The ``Allow`` of every answer of the collection documents' routes, as the
#: DRF views (``APIView``s serving GET) give it, and of the computed routes,
#: whose ``ComputedResourceViewSet`` has the same.
COLLECTION_ALLOW = "GET, HEAD, OPTIONS"

#: What the DRF views of the collection documents answer an OPTIONS with
#: (DRF's ``SimpleMetadata``, by route name): each view's name and
#: description (its class's, its docstring dedented), and the media types
#: of DRF's default renderers and parsers, which those views use. The parity
#: corpus pins them against the DRF views
#: (``tests/test_front_end_parity.py``, ``options-collections-*``).
COLLECTION_OPTIONS = {
    "collections-json-schema": {
        "name": "Resource Collection Schema",
        "description": """\
The JSON Schema of a resource type's list body (the list's
``describedby``): the page envelope of `StandardResultsSetPagination`,
whose ``content`` is the page's resource envelopes, each with the type's
schema embedded as its ``content`` (`embedded_schema`), a ``$ref`` to the
type's ``schema_uri``, or any value for a type without a schema.""",
    },
    "collections-json-ld": {
        "name": "Resource Collection Context",
        "description": """\
The JSON-LD context of a resource type's list body (served as
``application/ld+json``). Its terms are kept as they were (the
``opententeams:`` prefix of first/previous/next/last included): the
``api.openteams.com`` IRIs are part of the API's semantics.""",
    },
}
#: The media types of DRF's default renderers and parsers (`COLLECTION_OPTIONS`
#: and ``computed.COMPUTED_OPTIONS``).
DRF_RENDERS = ("application/json", "text/html")
DRF_PARSES = (
    "application/json",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
)


def type_router(
    spec: TypeSpec,
    *,
    ctx: ApiContext | None = None,
    urls_namespace: str | None = None,
) -> ScrudfulRouter:
    """A router serving the resources of `spec`'s type: its list route
    ``"/"`` (named ``<slug>-list``), GET and HEAD (a page of the list) and
    POST (a create), and its detail route ``"/{slug}/"`` (named
    ``<slug>-detail``), GET and HEAD, PUT and DELETE, as the DRF routes serve
    them (PATCH is not routed: 405). The type is read per request, by its
    slug, so a deferred registration is served as on DRF. Build one per API
    (per version: its link closures are the version's): `ctx` is that
    API's context (`scrud_django.ninja.versions.ApiContext`), whose
    namespace the links its HTTP Schema Resource describes (without a
    request) are reversed in; `urls_namespace` alone stands for the context
    of an unversioned API in it (``None``: no namespace).

    A type whose hooks name the methods it serves (``TypeOptions.methods``:
    a UI branch version's, GET, HEAD and OPTIONS) has routes for those
    alone: any other is scrudful's 405 with the path's ``Allow``, once the
    requester is authenticated and before anything is authorized, as
    DRF's view answers a method its ``http_method_names`` leave out
    (scoped-rbac's request check leaves it to the 405).

    A GET or HEAD of an item answers what its reader gets
    (`scrud_django.core.resources.item_read`: the type's ``read_view``, a
    UI branch version narrowed to the items its reader may read), its ETag
    too, as the DRF view's ``get_object`` gives it.

    OPTIONS of either route is scrud's own operation, not scrudful's
    automatic one (`_options`): its ``Allow`` is the core's
    (``core.resources.allowed_methods_for``), which looks nothing up for a
    requester refused every method; a CORS preflight is a bare 204.

    Every operation passes `entry` first. The API varies the route's
    responses on ``Accept`` (`vary_on_accept`) and answers its errors as
    uniform errors are for each request
    (`scrud_django.ninja.errors.answer_natively_when_off`).

    The family router (`scrud_django.ninja.families.family_router`) serves
    the same operations, from a type it reads from the path
    (`type_operations`)."""
    router = types_router()
    type_operations(
        router,
        SpecTypes(spec),
        api_context(ctx, urls_namespace),
        list_path="/",
        item_path="/{slug}/",
        list_name=f"{spec.slug}-list",
        item_name=f"{spec.slug}-detail",
        operation_prefix=spec.slug,
    )
    return router


def types_router() -> ScrudfulRouter:
    """A ``ScrudfulRouter`` whose operations pass `entry` first and note the
    API serving them (`_noting_serving_api`): `type_router`'s, the family
    router's."""
    router = ScrudfulRouter()
    router.add_decorator(entry, mode="view")
    router.add_decorator(_noting_serving_api, mode="view")
    return router


class SpecTypes:
    """The type of a `type_router`: `spec`'s, read per request by its slug
    (`_read_type`); the methods its hooks name (`_served_methods`) and its
    document media type."""

    def __init__(self, spec: TypeSpec):
        self.spec = spec

    @property
    def methods(self) -> frozenset[str]:
        return _served_methods(self.spec)

    @property
    def document_media_type(self):
        return self.spec.document_media_type

    def read(self, request, using):
        """The type, read on `using` (``None``: the default database)."""
        return _read_type(self.spec, using)

    def slug(self, request) -> str:
        """The slug the API serves the type under."""
        return self.spec.slug


def type_operations(
    router,
    source,
    ctx: ApiContext,
    *,
    list_path: str,
    item_path: str,
    list_name: str,
    item_name: str,
    operation_prefix: str,
    type_slug: bool = False,
) -> None:
    """Add `type_router`'s operations to `router`, at `list_path` and
    `item_path` (whose item key is ``slug``), named `list_name` and
    `item_name`, their operation ids ``<operation_prefix>_<operation>``,
    serving the type `source` gives (`SpecTypes`, or the family router's):
    its ``read(request, using)`` (``request`` ``None``: no request, in
    describe mode, where it may answer ``None``), its ``slug(request)``, its
    ``methods`` (those of `ROUTED_METHODS` it serves) and its
    ``document_media_type``. With `type_slug`, each path has a
    ``type_slug`` parameter too (the family router's), which each handler
    takes and leaves to `source`."""
    item = _item_operation_options(source, ctx)
    served = source.methods

    def operation(methods, path, **kwargs):
        """``router.api_operation`` of those of `methods` the type serves,
        or no operation for none."""
        methods = [method for method in methods if method in served]
        if not methods:
            return lambda handler: handler
        return router.api_operation(methods, path, **kwargs)

    def list_operation(handler):
        handler = described(_collection_entity(source, ctx))(handler)
        return operation(
            ["GET", "HEAD"],
            list_path,
            url_name=list_name,
            operation_id=f"{operation_prefix}_list",
        )(handler)

    def create_operation(handler):
        handler = described(_item_entity(source, ctx))(handler)
        return operation(
            ["POST"],
            list_path,
            url_name=list_name,
            operation_id=f"{operation_prefix}_create",
        )(handler)

    def item_operation(methods, name):
        def decorate(handler):
            return operation(
                methods,
                item_path,
                url_name=item_name,
                operation_id=f"{operation_prefix}_{name}",
            )(scrudful(**item)(handler))

        return decorate

    def list_options_operation(handler):
        return router.api_operation(
            ["OPTIONS"], list_path, url_name=list_name, include_in_schema=False
        )(handler)

    def item_options_operation(handler):
        return router.api_operation(
            ["OPTIONS"], item_path, url_name=item_name, include_in_schema=False
        )(handler)

    # ninja reads each handler's signature for its path parameters: the
    # family router's take ``type_slug`` too.
    if type_slug:

        @list_operation
        def family_list(request, type_slug: str, response: HttpResponse):
            return _list_resources(request, response, source)

        @create_operation
        def family_create(request, type_slug: str):
            return _create(request, source)

        @item_operation(["GET", "HEAD"], "retrieve")
        def family_retrieve(
            request, type_slug: str, slug: str, obj, response: HttpResponse
        ):
            return _retrieve(request, response, obj, source)

        @item_operation(["PUT"], "replace")
        def family_replace(
            request, type_slug: str, slug: str, obj, response: HttpResponse
        ):
            return _replace(request, response, obj, source)

        @item_operation(["DELETE"], "destroy")
        def family_destroy(request, type_slug: str, slug: str, obj):
            return _destroy(request, obj, source)

        # scrud's own OPTIONS, replacing scrudful's automatic one on each path.
        @list_options_operation
        def family_list_options(request, type_slug: str):
            return _options(request, source, None)

        @item_options_operation
        def family_item_options(request, type_slug: str, slug: str):
            return _options(request, source, slug)

        return

    @list_operation
    def list_resources(request, response: HttpResponse):
        return _list_resources(request, response, source)

    @create_operation
    def create(request):
        return _create(request, source)

    @item_operation(["GET", "HEAD"], "retrieve")
    def retrieve(request, slug: str, obj, response: HttpResponse):
        return _retrieve(request, response, obj, source)

    @item_operation(["PUT"], "replace")
    def replace(request, slug: str, obj, response: HttpResponse):
        return _replace(request, response, obj, source)

    @item_operation(["DELETE"], "destroy")
    def destroy(request, slug: str, obj):
        return _destroy(request, obj, source)

    # scrud's own OPTIONS, replacing scrudful's automatic one on each path.
    @list_options_operation
    def list_options(request):
        return _options(request, source, None)

    @item_options_operation
    def item_options(request, slug: str):
        return _options(request, source, slug)


def _list_resources(request, response, source):
    """A page of the list of `source`'s type (GET, HEAD)."""
    rtype = _resource_type(request, source)
    requirement = requirement_for(rtype)
    queryset = lists.list_queryset(
        request,
        rtype,
        request.GET,
        requirement=requirement,
        ignored=lists.ignored_list_parameters(),
    )
    page = _requested_page(lambda: lists.requested_page(queryset, request.GET))
    etag, last_modified = lists.list_validators(
        request, rtype, queryset, page, requirement
    )
    failed = lists.evaluate_list_read_preconditions(
        request.method,
        precondition_headers(request),
        etag=etag,
        last_modified=last_modified,
    )
    if failed is not None:
        return _precondition_response(request, failed)
    _set_validators(response, etag, last_modified)
    return lists.list_body(request, rtype, page)


def _create(request, source):
    """A create of a resource of `source`'s type (POST)."""
    rtype = _resource_type(request, source)
    requirement = requirement_for(rtype)
    body = request_json(request)
    # Inside the entry's transaction (`entry`), which holds a
    # conditional create's lock until it ends.
    answer = _requested_page(
        lambda: writes.create_answer(
            request,
            rtype,
            body,
            requirement=requirement,
            using=write_db(),
            present=_body_present(request),
            ignored=lists.ignored_list_parameters(),
            uniform=True,
        )
    )
    if answer.problem is not None:
        return _problem_response(request, answer.problem)
    response = _serving_api(request).create_response(
        request, answer.content, status=answer.status
    )
    response["Location"] = answer.location
    _set_validators(response, answer.etag, answer.last_modified)
    return response


def _retrieve(request, response, obj, source):
    """The item `obj` (GET, HEAD), as its reader gets it (scrudful's item
    decorator loaded it, `_item_operation_options`)."""
    _as_document(request, response, source)
    return obj.content


def _replace(request, response, obj, source):
    """A replace of the item `obj` (PUT)."""
    # scrudful's item decorator looked `obj` up and evaluated its
    # preconditions.
    answer = _item_write(request, source, obj, request_json(request))
    setattr(request, WRITTEN_ATTR, answer.written)
    _as_document(request, response, source)
    return answer.content


def _destroy(request, obj, source):
    """A delete of the item `obj` (DELETE)."""
    _item_write(request, source, obj, None)
    return _no_content()


#: The methods of a type's routes but OPTIONS (`type_router`).
ROUTED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE"})


def _served_methods(spec) -> frozenset[str]:
    """The methods of `ROUTED_METHODS` `spec`'s type serves: those its
    ``TypeOptions.methods`` name, else all."""
    methods = spec.options.methods
    return ROUTED_METHODS if methods is None else ROUTED_METHODS & methods


def _options(request, source, slug):
    """The answer to an OPTIONS of `source`'s item `slug` (``None``: its
    list), as the DRF route answers it: a 204 with no content, whose
    ``Allow`` is the core's (``core.resources.allowed_methods_for``) for the
    requester, resolved first as for every other method (`resolve_user`,
    again: `entry` resolved it already, idempotently); its ``Http404`` (an
    item missing or hidden from a method the requester may use) answered by
    the API. A CORS preflight is a bare 204, before anything else, as
    scrudful's automatic OPTIONS answers it. scrudful's router run gives
    every other answer the HTTP Schema Resource link and exposes ``Link``
    and ``Allow``."""
    if is_preflight(request.method, request.headers.get):
        return _no_content()
    resolve_user(request)
    rtype = _resource_type(request, source)
    response = _no_content()
    response["Allow"] = ", ".join(
        resources.allowed_methods_for(request, rtype, slug, requirement_for(rtype))
    )
    return response


def _no_content():
    """A 204, with no content and no ``Content-Type``."""
    response = HttpResponse(status=204)
    del response["Content-Type"]
    return response


def collections_router() -> Router:
    """A router serving the documents a list's Links name, as the DRF routes
    of those names serve them: ``"/collections-json-schema/{slug}/"`` (the
    JSON Schema of `slug`'s list body, ``application/schema+json``) and
    ``"/collections-json-ld/{slug}/"`` (its JSON-LD context,
    ``application/ld+json``), GET and HEAD, public; served as
    ``application/json`` to a request whose negotiation selects it
    (`_as_media_type`); and OPTIONS, answered
    with the DRF view's metadata (`_document_options`). A plain ninja
    router: the DRF views are no scrudful views (no HTTP Schema Resource).
    Every operation passes `entry` first. The API gives every answer of its
    routes, a 405 included, the DRF views' ``Allow``
    (`as_drf_api_views`)."""
    router = Router()
    router.add_decorator(entry, mode="view")
    router.add_decorator(_noting_serving_api, mode="view")
    for name, (document, media_type) in COLLECTION_ROUTES.items():
        path = f"/{name}/{{slug}}/"
        router.add_api_operation(
            path,
            ["GET", "HEAD"],
            _document_operation(document, media_type),
            url_name=name,
            operation_id=f"{name}_retrieve",
        )
        router.add_api_operation(
            path,
            ["OPTIONS"],
            _document_options(name),
            url_name=name,
            include_in_schema=False,
        )
    return router


#: The routes of an API version's own documents (`type_documents_router`):
#: route name -> (path segment, `documents.TypeDocuments` field, media type).
TYPE_DOCUMENT_ROUTES = {
    documents.ROUTES["schema"]: ("json-schema", "schema", SCHEMA_JSON),
    documents.ROUTES["context"]: ("json-ld", "context", LD_JSON),
}

#: The first path segment of `type_documents_router`'s routes.
TYPE_DOCUMENTS = "type-documents"


def type_documents_router(ctx: ApiContext) -> Router:
    """A router serving the documents the API version of `ctx` generates
    from its own code (`scrud_django.core.documents`: its computed types'
    and its own-model routers', `ApiContext.register_documents`), which
    their Links name: ``"/type-documents/{slug}/json-schema/"`` (named
    ``type-json-schema``, ``application/schema+json``) and
    ``"/type-documents/{slug}/json-ld/"`` (``type-json-ld``,
    ``application/ld+json``), GET and HEAD, public, each served as
    ``application/json`` to a request preferring it (`_as_media_type`); a
    404 for a slug the version registered no such document under (a stored
    type's documents are its row's, at the ``json-schema-detail`` and
    ``json-ld-detail`` routes). Built per version, mounted by ``api()``
    for a versioned API only. Every operation passes `entry` first."""
    router = Router()
    router.add_decorator(entry, mode="view")
    router.add_decorator(_noting_serving_api, mode="view")
    for name, (segment, kind, media_type) in TYPE_DOCUMENT_ROUTES.items():
        router.add_api_operation(
            f"/{TYPE_DOCUMENTS}/{{slug}}/{segment}/",
            ["GET", "HEAD"],
            _type_document_operation(ctx.label, kind, media_type),
            url_name=name,
            operation_id=f"{name.replace('-', '_')}_retrieve",
        )
    return router


def _type_document_operation(label, kind, media_type):
    def type_document(request, slug: str, response: HttpResponse):
        registered = documents.documents_for_slug(label, slug)
        document = None if registered is None else getattr(registered, kind)
        if document is None:
            raise HttpError(404, "Not found.")
        _as_media_type(request, response, media_type)
        return documents.resolved(document)

    return type_document


def _document_operation(document, media_type):
    def collection_document(request, slug: str, response: HttpResponse):
        try:
            resource_type = _resource_type_of_slug(slug, request)
        except Http404 as exc:
            # DRF answers a Http404 with its message.
            raise HttpError(404, str(exc)) from exc
        _as_media_type(request, response, media_type)
        return document(resource_type)

    return collection_document


def _document_options(name):
    """The OPTIONS operation of the collection document `name`: DRF's
    ``SimpleMetadata`` of its view (`COLLECTION_OPTIONS`, with DRF's
    default renderers and parsers), a 200 written as DRF writes it (the
    serving API's renderer, ``application/json``), whatever the slug, a
    CORS preflight's too, as the DRF view answers them, once the requester
    is resolved (`resolve_user`: `entry` passes a preflight straight
    through, and DRF authenticates every request)."""
    metadata = {
        **COLLECTION_OPTIONS[name],
        "renders": list(DRF_RENDERS),
        "parses": list(DRF_PARSES),
    }

    def collection_document_options(request, slug: str):
        # `entry` resolves a real OPTIONS's user but passes a CORS preflight
        # straight through; the DRF view authenticates a preflight as any
        # other request, so the operation resolves it here.
        resolve_user(request)
        return _serving_api(request).create_response(request, metadata, status=200)

    return collection_document_options


def as_drf_api_views(api, url_names) -> None:
    """Have `api`'s URL patterns named in `url_names` (the collection
    documents' routes, and the computed routes, whose DRF view is a
    ``ViewSet`` with the same ``Allow``) answer as a DRF ``APIView`` serving
    ``GET`` does (their DRF views are no scrudful views): every response, ninja's 405
    included, with the view's ``Allow`` (`COLLECTION_ALLOW`), and without
    the ``Access-Control-Expose-Headers`` scrudful and scoped-rbac give the
    API's errors. Call it before ``api.urls`` is read."""
    _wrap_patterns(api, url_names, _as_drf_api_view)


def _as_drf_api_view(view):
    @functools.wraps(view)
    def answered(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        response["Allow"] = COLLECTION_ALLOW
        if response.has_header("Access-Control-Expose-Headers"):
            del response["Access-Control-Expose-Headers"]
        return response

    return answered


def method_not_allowed_as_drf(api, url_names) -> None:
    """Have `api`'s URL patterns named in `url_names` (those of plain ninja
    routers: the collection documents', the computed types') answer ninja's
    own 405 (a method no operation of the path serves) through `api`'s
    handlers, as an ``HttpError(405)``, when scoped-rbac's handlers left it
    as ninja's (they do while uniform errors are off): problem details,
    which `scrud_django.ninja.errors.answer_natively_when_off` answers as
    DRF's native 405 then. Call it before ``answer_natively_when_off``,
    before ``api.urls`` is read."""
    _wrap_patterns(api, url_names, functools.partial(_method_not_allowed, api))


def _method_not_allowed(api, view):
    @functools.wraps(view)
    def answered(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if isinstance(response, HttpResponseNotAllowed):
            return api.on_exception(request, HttpError(405, "Method not allowed"))
        return response

    return answered


def api_context(ctx, urls_namespace):
    """`ctx`, else the context of an unversioned API named in
    `urls_namespace` (``None``: none); ``TypeError`` for both."""
    if ctx is not None:
        if urls_namespace is not None:
            raise TypeError("Pass ctx or urls_namespace, not both.")
        return ctx
    return ApiContext(label=None, urls_namespace=urls_namespace)


def _link_namespace(ctx, request):
    """The namespace the links of `ctx`'s API are reversed within when
    `request` was resolved under none (scrudful's HTTP Schema Resource,
    built in its describe mode, calls them as ``func(None, None)``): the
    API's full namespace, outer ones included (``x:scrud-v2``), found when a
    link is built, not while the URLconf imports (``None`` when the
    request's namespace decides). A version's is
    `ApiContext.full_namespace`; an unversioned API's is
    `scrud_django.core.urls.full_namespace` of its ``urls_namespace``, else
    that short name, as before, when the URLconf routes it in none or
    several namespaces (the request's namespace deciding there too)."""
    resolved = getattr(getattr(request, "resolver_match", None), "namespace", "")
    if ctx.label is None:
        short = ctx.urls_namespace
        if resolved or not short:
            return short
        try:
            return core_urls.full_namespace(short)
        except ImproperlyConfigured:
            return short
    if resolved:
        return None
    return ctx.full_namespace()


def _collection_entity(source, ctx):
    """The entity of the list body of `source`'s type (`type_operations`):
    the collection documents' Links (`collections_router`), within the
    serving API's namespace (`ctx`'s without a request); none for a type
    `source` names no slug of without a request (the family router's)."""

    def link(name):
        def target(request, obj):
            slug = source.slug(request)
            if slug is None:
                return None
            return absolute_reverse(
                name,
                args=[slug],
                request=request,
                namespace=_link_namespace(ctx, request),
            )

        return target

    return Entity(
        schema_link_or_func=link("collections-json-schema"),
        context_link_or_func=link("collections-json-ld"),
    )


def _item_entity(source, ctx):
    """The entity of a resource of `source`'s type (a create's answer): its
    type's schema and JSON-LD context Links (`_item_link_targets`)."""

    def targets(request):
        return _item_link_targets(request, source, ctx)

    return Entity(
        schema_link_or_func=lambda request, obj: targets(request)[0],
        context_link_or_func=lambda request, obj: targets(request)[1],
    )


def _requested_page(read):
    """``read()`` (which reads a page of a list), a page that is not one of
    the list's answered 404 ``"Invalid page."``, as DRF's paginator answers
    it."""
    try:
        return read()
    except InvalidPage as exc:
        raise HttpError(404, gettext("Invalid page.")) from exc


def _set_validators(response, etag, last_modified):
    """Set `response`'s ``ETag`` (of the unquoted `etag`) and
    ``Last-Modified``, as scrudful sets them."""
    set_validator_headers(
        response, quote_etag(etag), http_timestamp(aware(last_modified))
    )


def _noting_serving_api(run):
    """Decorate a ninja operation's ``run`` (``mode="view"``) to note on the
    request the API serving it (`_serving_api`), whose renderer writes the
    answers the operation builds itself."""
    api = None

    @functools.wraps(run)
    def noting(request, *args, **kwargs):
        nonlocal api
        if api is None:
            api = inspect.unwrap(run).__self__.api
        setattr(request, API_ATTR, api)
        return run(request, *args, **kwargs)

    return noting


def _serving_api(request):
    """The API serving `request` (`_noting_serving_api`)."""
    return getattr(request, API_ATTR)


def _precondition_response(request, result):
    """scrudful's answer to the failed precondition `result`, as the DRF
    routes answer it (`scrud_django.core.errors.precondition_answer`): a bare
    304, else its problem (`_problem_response`)."""
    if result.body is None:
        return conditional_response(result)
    return _problem_response(
        request, precondition_answer(request, result, uniform=True)
    )


def _problem_response(request, problem):
    """The answer of a failed precondition other than a 304, `problem`
    (``(status, body, headers)`` of `scrud_django.core.errors
    .precondition_answer` with uniform errors): problem details with their
    Links, written by the serving API's renderer (answered natively while
    uniform errors are off, `scrud_django.ninja.errors
    .answer_natively_when_off`)."""
    status, body, headers = problem
    response = _serving_api(request).create_response(request, body, status=status)
    for name, value in headers.items():
        response[name] = value
    expose_headers(response)
    return response


def _item_write(request, source, obj, body):
    """The write of the item `obj` of `source`'s type by `request`'s method
    (`scrud_django.core.writes.write_item`), on the write database."""
    rtype = _resource_type(request, source)
    requirement = requirement_for(rtype)
    with resources.item_refusal(request, rtype, obj.pk, requirement):
        return writes.write_item(
            request,
            rtype,
            obj,
            request.method,
            body,
            requirement=requirement,
            using=write_db(),
        )


def _item_operation_options(source, ctx):
    """The ``@scrudful`` arguments of the item operations of `source`'s
    type (`type_operations`)."""

    def before(request, **path_params):
        rtype = _resource_type(request, source)
        body = None
        if request.method == "PUT" and not access.checks_allow(request):
            body = request_json(request)
            check_body(body, present=_body_present(request))
        requirement = requirement_for(rtype)
        # scrudful's load (`load_for_read`, below) asks the object check
        # next: what this check cannot decide yet, it defers to it.
        with (
            _options_denials(request),
            resources.item_refusal(request, rtype, path_params["slug"], requirement),
            resources.checking_item_request(),
        ):
            resources.check_request(
                request,
                rtype,
                requirement,
                list_route=False,
                body=body,
            )

    def load(request, slug, **params):
        written = getattr(request, WRITTEN_ATTR, None)
        if written is not None:
            return written
        rtype = _resource_type(request, source)
        allow_copy = access.checks_allow(request)
        body = None
        if request.method == "PUT" and not allow_copy:
            body = request_json(request)
        lock = request.method in LOCKED_METHODS and not allow_copy
        requirement = requirement_for(rtype)
        with (
            _options_denials(request),
            resources.item_refusal(request, rtype, slug, requirement),
        ):
            obj = resources.load_for_read(
                request,
                rtype,
                slug,
                requirement=requirement,
                method=request.method,
                body=body,
                lock_using=write_db() if lock else None,
            )
        if request.method in READ_METHODS:
            # What its reader gets (the type's read_view), which the answer
            # and its validators are made of, as DRF's get_object gives it.
            obj.content, obj.etag, _ = resources.item_read(request, rtype, obj)
        return obj

    def targets(request):
        return _item_link_targets(request, source, ctx)

    def schema_link(request, obj):
        return targets(request)[0]

    def context_link(request, obj):
        return targets(request)[1]

    return {
        "load": load,
        "before": before,
        "etag_func": lambda obj: resources.item_validators(obj)[0],
        "last_modified_func": lambda obj: resources.item_validators(obj)[1],
        "schema_link_or_func": schema_link,
        "context_link_or_func": context_link,
        # scrudful's own 400, 412 and 428 are problem details; while uniform
        # errors are off for a request, the API answers them as scrudful's
        # native {"detail": ...} (errors.answer_natively_when_off), as the
        # DRF views do.
        "error": problems.problem_entity(),
        "error_body_func": problems.conditional_problem,
    }


def _resource_type(request, source):
    """The resource type `source` (a `SpecTypes`, or the family router's)
    reads for `request` (read once per request): on `type_db` for an
    unsafe method, as DRF reads it for a write. `request` is ``None`` when
    scrudful builds its HTTP Schema Resource: the type is then read on the
    default database (the family router's: none, ``None``)."""
    if request is None:
        return source.read(None, None)
    rtype = getattr(request, TYPE_ATTR, None)
    if rtype is None:
        using = None if request.method in SAFE_METHODS else type_db()
        rtype = source.read(request, using)
        setattr(request, TYPE_ATTR, rtype)
    return rtype


def _read_type(spec, using):
    """The type of `spec`, read on `using`. Serving an API version, by its
    IRI (a version may serve it under a slug of its own, not its row's);
    otherwise by its slug, as before versions."""
    if serving_label() is None:
        return get_resource_type_for(spec.slug, using=using)
    return _type_or_404(get_resource_type_for_iri(spec.resource_type_uri, using))


def _resource_type_of_slug(slug, request):
    """The resource type of the slug `slug` (a collection document's) in the
    API serving `request` (`core.families.collection_type_for_slug`):
    `get_resource_type_for`'s, which reads a slug the serving API version
    registered by its type's IRI (`get_resource_type_for_iri`), and any
    other only when an unversioned registration names it (a built-in
    type's, say), unless it is a type only a family serves; else the type
    a family serves under `slug` in that API (`core.families
    .serving_family_type`: none in an API that mounts no family router).
    ``Http404`` when none is: never the type another version serves under
    the slug, or stores with it, nor a family type the API does not
    serve."""
    return _type_or_404(collection_type_for_slug(slug, request=request))


def _type_or_404(resource_type):
    """`resource_type`, else ``Http404`` with the message
    `get_resource_type_for` gives (``get_list_or_404``'s)."""
    if resource_type is None:
        raise Http404("No ResourceType matches the given query.")
    return resource_type


def _body_present(request) -> bool:
    """Whether `request` carries a body, as DRF reads one (``request.stream``):
    a ``Content-Length`` above 0."""
    meta = request.META
    try:
        length = int(meta.get("CONTENT_LENGTH", meta.get("HTTP_CONTENT_LENGTH", 0)))
    except (TypeError, ValueError):
        length = 0
    return length > 0


def vary_on_accept(api, url_names, *, described=frozenset()) -> None:
    """Have `api`'s URL patterns named in `url_names` (scrud's routes: those
    of DRF views negotiating among several renderers) vary every response on ``Accept``, errors, 405s and OPTIONS
    included, as the DRF views' do (DRF's ``APIView``, which negotiates
    among several renderers, sends ``Vary: Accept`` on each; a document
    type's representation does depend on it, `_as_document`), but a CORS
    preflight of a path named in `described` (a scrudful router's, which
    scrudful answers before the DRF view, with no ``Vary``). Call it before
    ``api.urls`` is read."""
    described = frozenset(described)
    _wrap_patterns(
        api,
        [name for name in url_names if name not in described],
        functools.partial(_varying_on_accept, preflights=True),
    )
    _wrap_patterns(
        api,
        [name for name in url_names if name in described],
        functools.partial(_varying_on_accept, preflights=False),
    )


def mark_core_routes(api, slugs) -> None:
    """Mark `api`'s URL patterns named in `slugs` (a mapping of route name to
    the slug of its type: the types' and the computed types' routes) as the
    core's (`scrud_django.core.types.mark_route`): their handlers call only
    the core, so they authorize nothing beyond its checks. Call it last,
    after every other wrapping of them, before ``api.urls`` is read: the
    mark names the view it is set on, and the type's slug."""
    for name, slug in slugs.items():
        _wrap_patterns(api, [name], functools.partial(mark_route, slug=slug))


def _wrap_patterns(api, url_names, wrap):
    """Have `api`'s URL patterns named in `url_names` answer through
    ``wrap(view)``, once its ``urls`` are read."""
    get_urls = api._get_urls
    names = frozenset(url_names)

    @functools.wraps(get_urls)
    def _get_urls():
        patterns = get_urls()
        for pattern in patterns:
            if pattern.name in names:
                pattern.callback = wrap(pattern.callback)
        return patterns

    api._get_urls = _get_urls


def _varying_on_accept(view, *, preflights):
    @functools.wraps(view)
    def varied(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if preflights or not is_preflight(request.method, request.headers.get):
            patch_vary_headers(response, ["Accept"])
        return response

    return varied


def _as_document(request, response, source):
    """Serve `response` as the document media type of `source`'s type (a
    `SpecTypes`'s, or none), as DRF's content negotiation selects it
    (`_as_media_type`, ``DocumentMediaTypeMixin``)."""
    if source.document_media_type is not None:
        _as_media_type(request, response, source.document_media_type)


def _as_media_type(request, response, media_type):
    """Serve `response` as `media_type` when DRF's content negotiation
    selected that type's renderer for the request
    (``negotiation.negotiated``, ``DocumentMediaTypeMixin``); a request
    that negotiated another, ``application/json`` for one, gets
    ``application/json``. One that negotiated ``text/html``, which DRF
    answers as HTML, or none, is served `media_type` unless it prefers
    ``application/json``."""
    chosen = negotiation.negotiated(request)
    if chosen is None or chosen == HTML:
        if request.get_preferred_type([media_type, "application/json"]) != media_type:
            return
    elif chosen != media_type:
        return
    response["Content-Type"] = media_type


@contextmanager
def _options_denials(request):
    """On the copy of an OPTIONS on which scrudful checks one method for
    ``Allow`` (``access.checks_allow``), a refusal as scrudful reads one there
    (``PermissionDenied``: the method is left out); elsewhere transparent."""
    try:
        yield
    except access.AccessDenied as exc:
        if not access.checks_allow(request):
            raise
        raise PermissionDenied(exc.message) from exc


def _item_link_targets(request, source, ctx):
    """The schema and JSON-LD context Links of a resource of `source`'s
    type (``core.resources.item_link_targets``), within the serving API's
    namespace (`ctx`'s without a request); ``(None, None)`` for a type
    `source` reads none of without a request (the family router's, in
    scrudful's describe mode)."""
    rtype = _resource_type(request, source)
    if rtype is None:
        return None, None
    return resources.item_link_targets(
        request, rtype, namespace=_link_namespace(ctx, request)
    )
