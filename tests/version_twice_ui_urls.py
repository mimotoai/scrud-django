"""One API version (``ui-twice``) routed under two outer namespaces,
``a:scrud-ui-twice`` and ``b:scrud-ui-twice`` (``scrud_django.E014``), and
the UI app: the UI cannot bind to the version, with ``API_VERSION`` or
without (``scrud_django_ui.E003``, which points at E014)."""

from django.urls import include, path

import scrud_django.ninja

from .versioned import folders_spec

TWICE = scrud_django.ninja.api(label="ui-twice", types=[folders_spec])
twice = TWICE.urls

urlpatterns = [
    path("a/", include(([path("twice/", twice)], "a"))),
    path("b/", include(([path("twice/", twice)], "b"))),
    path("", include("scrud_django.ui.urls")),
]
