"""The DRF routes of type families: those of the built-in family types
(``TypeFamily``, ``TypeDefinition``), the adapters of their hooks
(`scrud_django.core.type_families`, `scrud_django.core.type_definitions`),
run through the same write path as the UI types'; and the family routes
(`family_urls`), serving every type a family serves on DRF, as ninja's
family router (`scrud_django.ninja.families`) serves them.

Django never tries a later pattern once one matches, even when its view
answers 404, so the family routes' ``type_slug`` is a path converter
matching only the slug of a type a family serves
(`scrud_django.core.families.FamilyTypeConverter`): any other path does not
match, and resolution goes on to what the URLconf mounts after them."""

import functools
import threading

from django.http import Http404
from django.urls import path
from rest_framework import exceptions
from scoped_rbac import access
from scrudful.rest_framework import scrudful_viewset

from scrud_django.core import lists as core_lists
from scrud_django.core import resources as core_resources
from scrud_django.core import urls as core_urls
from scrud_django.core import writes as core_writes
from scrud_django.core.families import register_family_converter
from scrud_django.core.type_definitions import prepare_definition_write
from scrud_django.core.type_families import prepare_family_write
from scrud_django.core.types import mark_route
from scrud_django.core.urls import FAMILY_ROUTES, FAMILY_TYPE_KWARG
from scrud_django.core.writes import write_hooks
from scrud_django.drf.computed import ComputedResourceViewSet
from scrud_django.drf.filters import ResourceContentFilter
from scrud_django.drf.ui import UIContentValidationMixin, drf_access_errors
from scrud_django.drf.views import ResourceViewSet
from scrud_django.exceptions import MethodNotAllowedError
from scrud_django.families import (
    TYPE_DEFINITION_TYPE_URI,
    TYPE_FAMILY_TYPE_URI,
    family_type_specs,
    my_work_type_spec,
)
from scrud_django.registration import (
    computed_urls,
    drf_only_authorization_of,
    resource_type_urls,
    write_db,
)


@scrudful_viewset
class TypeFamilyViewSet(UIContentValidationMixin, ResourceViewSet):
    prepare_write = staticmethod(prepare_family_write)


@scrudful_viewset
class TypeDefinitionViewSet(UIContentValidationMixin, ResourceViewSet):
    prepare_write = staticmethod(prepare_definition_write)


#: The viewset serving each family type, by its IRI.
VIEWSETS = {
    TYPE_FAMILY_TYPE_URI: TypeFamilyViewSet,
    TYPE_DEFINITION_TYPE_URI: TypeDefinitionViewSet,
}


def family_resource_type_urls():
    """The DRF routes of the family types (`family_type_specs`) and of the
    computed ``my-work`` type (`my_work_type_spec`, served by
    ``ComputedResourceViewSet``), each type registered first
    (`TypeSpec.register`)."""
    urls = []
    for spec in family_type_specs():
        urls.extend(
            spec.register(
                urls_func=functools.partial(
                    resource_type_urls,
                    viewset_class=VIEWSETS[spec.resource_type_uri],
                )
            )
        )
    urls.extend(
        my_work_type_spec().register(
            urls_func=functools.partial(
                computed_urls, viewset_class=ComputedResourceViewSet
            )
        )
    )
    return urls


@scrudful_viewset
class FamilyResourceViewSet(ResourceViewSet):
    """The view of the family routes (`family_urls`): a `ResourceViewSet`
    whose type is the one its path names (``type_slug``, a
    `scrud_django.core.families.FamilySlug`, which carries the type its
    converter read), honouring its code family's hooks
    (`scrud_django.core.types.TypeOptions`, `write_hooks`) where ninja's
    family router does (`scrud_django.ninja.routers.type_operations`, through
    the core), with the same answers:

    - ``methods``: a method the type does not serve is refused 405 after the
      request check (`check_permissions`): on the item route before the
      lookup (`core.resources.load_for_read`'s point), on the list's GET and
      HEAD before it lists (`core.lists.readable_queryset`'s), on the list's
      POST once its preconditions are evaluated (`core.writes.validate_write`'s);
      DRF's ``MethodNotAllowed``, as the core's ``MethodNotAllowedError`` is
      answered, with the route's ``Allow`` (`core.resources.route_allow`),
      not the view's. OPTIONS leaves it out of
      ``Allow`` (`core.resources.served_methods`);
    - ``read_view``: an item's GET and HEAD answer, and their ETag, what it
      gives (`core.resources.item_read`), as do a list's envelopes and ETag
      (`core.lists.read_view`);
    - ``list_rows`` (`core.lists.shown_rows`) and ``content_filter``
      (``ResourceContentFilter``) narrow a list after its RBAC filter;
    - ``prepare_write`` is given a copy of the body and its answer is the
      body validated and saved (`core.writes.prepared_copy`), and
      ``after_write``'s answer is the write's (`core.writes
      .answered_content`); the core's save and delete run ``around_save``
      and the destroy hooks; ``checks`` and ``object_checks`` are the view's
      type hooks (`ResourceViewMixin.type_hooks`).

    Without a request (scrudful's describe mode) it has no type."""

    # The path's ``type_slug``: a `scrud_django.core.families.FamilySlug`,
    # set by `dispatch`; ``None`` without a request.
    family_slug = None
    # The resource as saved by the write being served (`save_checked`).
    saved = None

    def dispatch(self, request, *args, **kwargs):
        """Take the path's ``type_slug`` (`family_slug`) as the view's type
        (``resource_type_name``, which `ResourceViewSet` reads from its
        route) before anything reads it; the handlers are given the item's
        key alone, as a type's own routes give it."""
        self.family_slug = kwargs.pop(FAMILY_TYPE_KWARG)
        self.resource_type_name = str(self.family_slug)
        return super().dispatch(request, *args, **kwargs)

    def get_resource_type(self):
        """The type the path's ``type_slug`` names, as its converter read it
        (on `type_db`, as a write reads its type): never read again. 404
        without one (a describe-mode view)."""
        resource_type = getattr(self.family_slug, "resource_type", None)
        if resource_type is None:
            raise Http404("No ResourceType matches the given query.")
        return resource_type

    # --- methods -------------------------------------------------------------

    def is_item_route(self):
        """Whether the view serves the item route (``family-detail``)."""
        return self.lookup_url_kwarg in self.kwargs

    def serves(self, method):
        """Whether the type serves `method` on the view's route
        (`core.resources.served_methods`: its ``TypeOptions.methods``)."""
        served = core_resources.served_methods(
            self.get_resource_type(), item=self.is_item_route()
        )
        return method in served

    def check_permissions(self, request):
        """`ResourceViewMixin.check_permissions`, then, as ninja's family
        router refuses it, a method the type does not serve: on scrudful's
        copy of an OPTIONS checking one method for ``Allow``
        (``access.checks_allow``), refused before anything is asked, so that
        ``Allow`` leaves it out; on the item route, refused 405 once the
        request check passed (`refuse_unserved`), before the lookup, as is the
        list's GET or HEAD. A method the view does not route (PATCH) keeps
        DRF's own 405; the list's POST is refused in `write_body`, once its
        preconditions are evaluated;
        OPTIONS itself is always served."""
        if (
            request.method in self.allowed_methods
            and access.checks_allow(request)
            and not self.serves(request.method)
        ):
            self.permission_denied(request)
        super().check_permissions(request)
        if (
            request.method in self.allowed_methods
            and request.method != "OPTIONS"
            and not access.checks_allow(request)
            and (self.is_item_route() or request.method in ("GET", "HEAD"))
        ):
            # A HEAD is served where a GET is.
            self.refuse_unserved("GET" if request.method == "HEAD" else request.method)

    def refuse_unserved(self, method):
        """Refuse `method` (405) when the type does not serve it
        (`core.writes.refuse_unserved`), as ninja answers the core's
        ``MethodNotAllowedError``: DRF's ``MethodNotAllowed``, through
        scoped-rbac's handler, with the core's ``Allow`` (the route's,
        `finalize_response`) instead of the view's."""
        try:
            core_writes.refuse_unserved(
                self.get_resource_type(), method, item=self.is_item_route()
            )
        except MethodNotAllowedError as exc:
            allow = exc.answer_headers.get("Allow")
            if allow is not None:
                self._scrud_unserved_allow = allow
            raise exceptions.MethodNotAllowed(exc.method) from exc

    def finalize_response(self, request, response, *args, **kwargs):
        """DRF's, except that a refusal of a method the type does not serve
        (`refuse_unserved`) answers the core's ``Allow``, as ninja does (the
        view's would list the method refused)."""
        response = super().finalize_response(request, response, *args, **kwargs)
        allow = self.__dict__.get("_scrud_unserved_allow")
        if allow is not None:
            response["Allow"] = allow
        return response

    # --- reads ---------------------------------------------------------------

    def get_object(self):
        """`ResourceViewMixin.get_object`; for a GET or HEAD, the item as
        its reader gets it (`core.resources.item_read`: the type's
        ``read_view``), its content and ETag, which the answer and its
        validators are made of, as ninja's item load gives them."""
        obj = super().get_object()
        if self.request.method in ("GET", "HEAD"):
            obj.content, obj.etag, _ = core_resources.item_read(
                self.request, self.get_resource_type(), obj
            )
        return obj

    def filter_queryset(self, queryset):
        """`ResourceViewMixin`'s (the RBAC filter, the object checks); for a
        list, then the rows the type's ``list_rows`` shows
        (`core.lists.shown_rows`), then, when its ``content_filter`` is set,
        filtered on the query parameters (``ResourceContentFilter``), as
        ninja's `core.lists.list_queryset` lists them."""
        queryset = super().filter_queryset(queryset)
        if self._scrud_in_get_object or getattr(self, "action", None) != "list":
            return queryset
        resource_type = self.get_resource_type()
        queryset = core_lists.shown_rows(
            self.request, resource_type, queryset, html=False
        )
        if write_hooks(resource_type).content_filter:
            queryset = ResourceContentFilter().filter_queryset(
                self.request, queryset, self
            )
        return queryset

    def list_page(self):
        """The page of the list (`ListValidatorsMixin.list_page`), each item
        as its reader gets it (`core.lists.read_view`: the type's
        ``read_view``), once, so that the envelopes and the list's ETag are
        made of what the reader gets."""
        computed = "_scrud_list_page" in self.__dict__
        page = super().list_page()
        if not computed and page is not None:
            resource_type = self.get_resource_type()
            for obj in page:
                obj.content, obj.etag = core_lists.read_view(
                    self.request, resource_type, obj
                )
        return page

    # --- writes --------------------------------------------------------------

    def write_body(self, request, instance=None):
        """The body a create or an update of `instance` validates and saves:
        a create of a type that does not serve POST refused first
        (`refuse_unserved`), then the body the type's ``prepare_write``
        returns, given a copy (`core.writes.prepared_copy`), as ninja's
        `core.writes.validate_write` prepares it. An
        ``access.AccessError`` it raises is answered as DRF's
        (`drf_access_errors`)."""
        if instance is None:
            self.refuse_unserved("POST")
        with drf_access_errors(request):
            return core_writes.prepared_copy(
                request,
                self.get_resource_type(),
                request.data,
                instance=instance,
                using=self.locked_write_db or write_db(),
            )

    def save_checked(self, save, instance=None):
        """`ResourceViewMixin.save_checked`, keeping the saved resource for
        `answered`."""
        self.saved = super().save_checked(save, instance=instance)
        return self.saved

    def create_resource(self, request):
        return self.answered(super().create_resource(request), created=True)

    def update(self, request, slug: str):
        return self.answered(super().update(request, slug), created=False)

    def answered(self, response, *, created):
        """`response` to the write that saved `saved`, its body what the
        type's ``after_write`` answered for it, when it did
        (`core.writes.answered_content`), as ninja answers it."""
        if core_writes.written_answer(self.saved) is not None:
            response.data = core_writes.answered_content(
                self.request,
                self.get_resource_type(),
                self.saved,
                created=created,
                using=self.locked_write_db or write_db(),
            )
        return response


# The name `register_family_converter` gave DRF's family converter: one per
# process, however many URLconfs include `scrud_django.drf.urls`.
_converter: str | None = None
_converter_lock = threading.Lock()


def _converter_name() -> str:
    global _converter
    with _converter_lock:
        if _converter is None:
            _converter = register_family_converter(None)
        return _converter


def family_urls():
    """The family routes of DRF's (unversioned, un-namespaced) API, served by
    `FamilyResourceViewSet`: ``<type_slug>/`` (``family-list``) and
    ``<type_slug>/<slug>/`` (``family-detail``), ``type_slug`` matched by
    the family converter (registered once per process). Mounted last
    (``scrud_django.drf.urls`` ends with them): they match only a type a
    family serves, so every other path reaches the routes after them. The
    API is noted as mounting a family router (`core.urls.note_family_api`),
    where a definition's slug is checked for the routes it would shadow.
    Each view is marked as scrud's own viewsets' routes are
    (`scrud_django.core.types.mark_route`), with no fixed slug: its type is
    the request's."""
    converter = _converter_name()
    core_urls.note_family_api(None, None)
    drf_only = drf_only_authorization_of(FamilyResourceViewSet)
    scrud_list = FamilyResourceViewSet.as_view(
        {"get": "list", "head": "list", "post": "create"}
    )
    scrud_detail = FamilyResourceViewSet.as_view(
        {"get": "retrieve", "head": "retrieve", "put": "update", "delete": "destroy"}
    )
    segment = f"<{converter}:{FAMILY_TYPE_KWARG}>/"
    return [
        path(
            segment,
            mark_route(scrud_list, drf_only),
            name=FAMILY_ROUTES["list"],
        ),
        path(
            f"{segment}<str:slug>/",
            mark_route(scrud_detail, drf_only),
            name=FAMILY_ROUTES["detail"],
        ),
    ]
