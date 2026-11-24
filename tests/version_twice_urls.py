"""One API version (``twice``) routed under two outer namespaces,
``a:scrud-twice`` and ``b:scrud-twice`` (``scrud_django.E014``), beside
``once``, routed once."""

from django.urls import include, path

import scrud_django.ninja

TWICE = scrud_django.ninja.api(version="twice", ui_types=False)
ONCE = scrud_django.ninja.api(version="once", ui_types=False)
twice = TWICE.urls

urlpatterns = [
    path("a/", include(([path("twice/", twice)], "a"))),
    path("b/", include(([path("twice/", twice)], "b"))),
    path("once/", ONCE.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
