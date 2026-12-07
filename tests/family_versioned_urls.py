"""Three API versions (`tests.test_family_router`), two serving type
families: ``fa1`` at ``/fa1/`` (namespace ``scrud-fa1``) and ``fa2`` at
``/fx/fa2/`` under the outer namespace ``fx`` (``fx:scrud-fa2``), each
serving no type of its own but the built-in ones; a version built with
``families=False``, ``fa3`` at ``/fa3/`` (namespace ``scrud-fa3``), which
serves none; and scoped-rbac's semantic documents. The labels are their
own."""

from django.urls import include, path

import scrud_django.ninja

FA1 = scrud_django.ninja.api(label="fa1", ui_types=False)
FA2 = scrud_django.ninja.api(label="fa2", ui_types=False)
FA3 = scrud_django.ninja.api(label="fa3", ui_types=False, families=False)

urlpatterns = [
    path("fa1/", FA1.urls),
    path("fx/", include(([path("fa2/", FA2.urls)], "fx"))),
    path("fa3/", FA3.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
