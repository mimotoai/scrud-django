"""Two API versions and the UI (`tests.test_family_ui`): ``fuo1`` at
``/fuo1/``, built with ``families=False`` (no family router), and ``fuo2``
at ``/fuo2/``, serving type families; the UI at ``/``. Its labels are its
own."""

from django.urls import include, path

import scrud_django.ninja

FUO1 = scrud_django.ninja.api(label="fuo1", ui_types=False, families=False)
FUO2 = scrud_django.ninja.api(label="fuo2", ui_types=False)

urlpatterns = [
    path("fuo1/", FUO1.urls),
    path("fuo2/", FUO2.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
    path("", include("scrud_django.ui.urls")),
]
