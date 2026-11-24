"""An API version declared (``unrouted``) but not routed
(``scrud_django.E014``), beside ``routed``, which is."""

from django.urls import include, path

import scrud_django.ninja

UNROUTED = scrud_django.ninja.api(version="unrouted", ui_types=False)
ROUTED = scrud_django.ninja.api(version="routed", ui_types=False)

urlpatterns = [
    path("routed/", ROUTED.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
