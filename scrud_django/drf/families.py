"""The DRF route of the built-in ``TypeFamily`` type: the adapter of its
hooks (`scrud_django.core.type_families`), run through the same write path as
the UI types'."""

import functools

from scrudful.rest_framework import scrudful_viewset

from scrud_django.core.type_families import prepare_family_write
from scrud_django.drf.ui import UIContentValidationMixin
from scrud_django.drf.views import ResourceViewSet
from scrud_django.families import family_type_specs
from scrud_django.registration import resource_type_urls


@scrudful_viewset
class TypeFamilyViewSet(UIContentValidationMixin, ResourceViewSet):
    prepare_write = staticmethod(prepare_family_write)


def family_resource_type_urls():
    """The DRF routes of the family types (`family_type_specs`), each type
    registered first (`TypeSpec.register`)."""
    urls = []
    for spec in family_type_specs():
        urls.extend(
            spec.register(
                urls_func=functools.partial(
                    resource_type_urls, viewset_class=TypeFamilyViewSet
                )
            )
        )
    return urls
