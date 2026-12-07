"""An un-namespaced family API (as DRF's `family_urls` mounts one): routes
named ``family-list`` / ``family-detail`` at the root, their ``type_slug`` a
`FamilyTypeConverter`, then a plain view at ``x/`` that a slug no family
serves falls through to (`tests.test_type_definitions`)."""

from django.http import JsonResponse
from django.urls import path

from scrud_django.core.families import register_family_converter

CONVERTER = register_family_converter(None)


def view(request, **kwargs):
    return JsonResponse({})


urlpatterns = [
    path(f"<{CONVERTER}:type_slug>/", view, name="family-list"),
    path(f"<{CONVERTER}:type_slug>/<str:slug>/", view, name="family-detail"),
    path("x/", view, name="bare-plain"),
]
