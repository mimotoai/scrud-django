"""An API version (``captured``) mounted under a prefix that captures a
path parameter (``<str:tenant>/``): scrud reverses its links with an
item's key at most, never the tenant, so none of its types' routes
reverses within its namespace (``scrud_django.E019``): a stored type's
list and item, a computed type's item alone."""

from django.urls import include, path

import scrud_django.ninja

from .versioned import folders_spec, word_count_v1

CAPTURED = scrud_django.ninja.api(
    version="captured", types=[folders_spec, word_count_v1], ui_types=False
)

urlpatterns = [
    path("<str:tenant>/captured/", CAPTURED.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
