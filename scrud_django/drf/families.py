"""The DRF routes of the built-in family types (``TypeFamily``,
``TypeDefinition``): the adapters of their hooks
(`scrud_django.core.type_families`, `scrud_django.core.type_definitions`),
run through the same write path as the UI types'."""

import functools

from scrudful.rest_framework import scrudful_viewset

from scrud_django.core.type_definitions import prepare_definition_write
from scrud_django.core.type_families import prepare_family_write
from scrud_django.drf.ui import UIContentValidationMixin
from scrud_django.drf.views import ResourceViewSet
from scrud_django.families import (
    TYPE_DEFINITION_TYPE_URI,
    TYPE_FAMILY_TYPE_URI,
    family_type_specs,
)
from scrud_django.registration import resource_type_urls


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
