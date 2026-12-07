"""Two API versions serving type families, and the UI (`tests.test_family_ui`):
``fui1`` at ``/fui1/`` and ``fui2`` at ``/fui2/``, the UI at ``/``. Its labels
are its own."""

from django.urls import include, path

import scrud_django.ninja

FUI1 = scrud_django.ninja.api(label="fui1", ui_types=False)
FUI2 = scrud_django.ninja.api(label="fui2", ui_types=False)

urlpatterns = [
    path("fui1/", FUI1.urls),
    path("fui2/", FUI2.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
    path("", include("scrud_django.ui.urls")),
]
