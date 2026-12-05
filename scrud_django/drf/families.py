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
from scrudful.rest_framework import scrudful_viewset

from scrud_django.core import urls as core_urls
from scrud_django.core.families import register_family_converter
from scrud_django.core.type_definitions import prepare_definition_write
from scrud_django.core.type_families import prepare_family_write
from scrud_django.core.types import mark_route
from scrud_django.core.urls import FAMILY_ROUTES, FAMILY_TYPE_KWARG
from scrud_django.core.writes import write_hooks
from scrud_django.drf.ui import UIContentValidationMixin
from scrud_django.drf.views import ResourceViewSet
from scrud_django.families import (
    TYPE_DEFINITION_TYPE_URI,
    TYPE_FAMILY_TYPE_URI,
    family_type_specs,
)
from scrud_django.registration import drf_only_authorization_of, resource_type_urls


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
    """The DRF routes of the family types (`family_type_specs`), each type
    registered first (`TypeSpec.register`)."""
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
    return urls


@scrudful_viewset
class FamilyResourceViewSet(UIContentValidationMixin, ResourceViewSet):
    """The view of the family routes (`family_urls`): a `ResourceViewSet`
    whose type is the one its path names (``type_slug``, a
    `scrud_django.core.families.FamilySlug`, which carries the type its
    converter read), with the write hooks of the type's code family
    (`scrud_django.core.writes.write_hooks`): its ``prepare_write`` runs
    as a UI type's does on DRF (`UIContentValidationMixin`), the core's
    save and delete run the others. Without a request (scrudful's describe
    mode) it has no type."""

    # The path's ``type_slug``: a `scrud_django.core.families.FamilySlug`,
    # set by `dispatch`; ``None`` without a request.
    family_slug = None

    @property
    def prepare_write(self):
        """The type's ``prepare_write`` (its code family's), ``None`` for
        none."""
        return write_hooks(self.get_resource_type()).prepare_write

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
