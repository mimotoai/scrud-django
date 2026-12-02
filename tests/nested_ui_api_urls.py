"""The test types' unversioned ninja API (`tests.ninja_api`, namespace
``scrud-ninja``) under the outer namespace ``outer`` at ``/outer/api/``,
and the UI at ``/``: the UI binds to ``outer:scrud-ninja``
(``tests.test_versioned_ui``)."""

from django.urls import include, path

from . import ninja_api

urlpatterns = [
    path("outer/", include(([path("api/", ninja_api.URLS)], "outer"))),
    path("", include("scrud_django.ui.urls")),
]
