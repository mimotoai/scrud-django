"""One API version (``twice-captured``) routed under two outer
namespaces, ``a:scrud-twice-captured`` and ``b:scrud-twice-captured``,
each under a prefix that captures a path parameter: its location is
undecided (``scrud_django.E014``), so whether its type routes reverse
there is not asked (no ``scrud_django.E019``), though they would not
reverse in either."""

from django.urls import include, path

import scrud_django.ninja

from .versioned import folders_spec

TWICE_CAPTURED = scrud_django.ninja.api(
    label="twice-captured", types=[folders_spec], ui_types=False
)
twice = TWICE_CAPTURED.urls

urlpatterns = [
    path("<str:tenant>/a/", include(([path("v/", twice)], "a"))),
    path("<str:tenant>/b/", include(([path("v/", twice)], "b"))),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
