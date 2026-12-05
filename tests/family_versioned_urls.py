"""Two API versions serving type families (`tests.test_family_router`):
``fa1`` at ``/fa1/`` (namespace ``scrud-fa1``) and ``fa2`` at
``/fx/fa2/`` under the outer namespace ``fx`` (``fx:scrud-fa2``), each
serving no type of its own but the built-in ones; and scoped-rbac's
semantic documents. The labels are their own."""

from django.urls import include, path

import scrud_django.ninja

FA1 = scrud_django.ninja.api(label="fa1", ui_types=False)
FA2 = scrud_django.ninja.api(label="fa2", ui_types=False)

urlpatterns = [
    path("fa1/", FA1.urls),
    path("fx/", include(([path("fa2/", FA2.urls)], "fx"))),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
