"""Both front ends serving type families in one project
(`tests.test_family_router_drf`, Review Focus 3): DRF's routes
(``scrud_django.drf.urls``, outside any namespace, its family routes last)
under ``/drf/``, and a scrud ninja API with a namespace of its own
(``family-mixed``) under ``/ninja/``, each serving the family types; a
family type's links stay in the front end serving the request. The DRF
views' HTTP Schema Resources are under ``/drf/`` too, so that every link a
DRF route answers is. Imports DRF: only DRF test modules may use it."""

from django.urls import include, path
from scrudful.rest_framework import hsr_urls

import scrud_django.ninja

API = scrud_django.ninja.api(urls_namespace="family-mixed", ui_types=False)

urlpatterns = [
    path("drf/", include("scrud_django.drf.urls")),
    path("drf/", include(hsr_urls())),
    path("ninja/", API.urls),
]
