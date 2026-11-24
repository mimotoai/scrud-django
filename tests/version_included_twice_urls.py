"""One API version (``dup``) included twice in the same namespace,
``scrud-dup`` at ``/one/`` and ``/two/`` (``scrud_django.E010``: Django
reverses its names within the first include only)."""

from django.urls import include, path

import scrud_django.ninja

DUP = scrud_django.ninja.api(version="dup", ui_types=False)
dup = DUP.urls

urlpatterns = [
    path("one/", dup),
    path("two/", dup),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
