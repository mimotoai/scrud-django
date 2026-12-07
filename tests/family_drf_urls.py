"""DRF's routes serving type families (`tests.test_family_router_drf`):
``scrud_django.drf.urls`` at ``/api/`` (its family routes last), a
code-declared DRF type (``family-drf-parity``) that a family type defined
alike is compared with, scrudful's HTTP Schema Resources; then, under
``/api/`` too and mounted after the family routes, a plain Django view
(``family-drf-plain/``: a slug of its own, as a slug any API in the
process serves in code is refused to every definition) and a route named
as the items of the family type ``family-drf-thing`` would be
(``foreign/<slug>/``), which is never that type's. Imports DRF: only DRF
test modules may use it."""

import functools

from django.http import JsonResponse
from django.urls import include, path
from scrudful.rest_framework import hsr_urls

from scrud_django import registration
from scrud_django.drf.views import ResourceViewSet

PARITY_URI = "tests://FamilyDrfParity"
PARITY_SLUG = "family-drf-parity"
SCHEMA = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
    },
}
CONTEXT = {"@context": {"name": "https://family-drf.test/terms/name"}}

#: The family type's slug, which the foreign route below is named after.
SLUG = "family-drf-thing"

PARITY = registration.json_resource_type_spec(
    PARITY_URI,
    PARITY_SLUG,
    schema_func=lambda: SCHEMA,
    context_func=lambda: CONTEXT,
)


def plain(request, key="list"):
    return JsonResponse({"plain": key})


urlpatterns = [
    path("api/", include("scrud_django.drf.urls")),
    path(
        "api/",
        include(
            PARITY.register(
                urls_func=functools.partial(
                    registration.resource_type_urls, viewset_class=ResourceViewSet
                )
            )
        ),
    ),
    path("api/", include(hsr_urls())),
    path("api/family-drf-plain/", plain),
    path("api/foreign/<str:key>/", plain, name=f"{SLUG}-detail"),
]
