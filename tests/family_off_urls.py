"""A scrud ninja API built with ``families=False`` (`tests.test_family_router`),
at ``/off/`` (namespace ``family-t6-off``): no family router, and neither
``TypeFamily`` nor ``TypeDefinition``; and scoped-rbac's semantic
documents. Its namespace is its own."""

from django.urls import include, path

import scrud_django.ninja

API = scrud_django.ninja.api(
    urls_namespace="family-t6-off", families=False, ui_types=False
)

urlpatterns = [
    path("off/", API.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
