"""``api(openapi_version=...)``, the OpenAPI document's ``info.version``,
apart from ``api(version=...)``, the API version: an unversioned API
(namespace ``scrud``) at ``/api/`` documenting ``2.3.0``, one without it
at ``/plain/`` (namespace ``oav-plain``) documenting ninja's default, and
two versions
of their own labels (``oav-label``, which documents its label, and
``oav-override``, which documents ``4.5.6``)."""

from django.urls import path

import scrud_django.ninja

UNVERSIONED = scrud_django.ninja.api(
    types=[], ui_types=False, openapi_version="2.3.0", openapi_url="/openapi.json"
)
PLAIN = scrud_django.ninja.api(
    types=[], ui_types=False, urls_namespace="oav-plain", openapi_url="/openapi.json"
)
LABELLED = scrud_django.ninja.api(
    version="oav-label", types=[], ui_types=False, openapi_url="/openapi.json"
)
OVERRIDDEN = scrud_django.ninja.api(
    version="oav-override",
    types=[],
    ui_types=False,
    openapi_version="4.5.6",
    openapi_url="/openapi.json",
)

urlpatterns = [
    path("api/", UNVERSIONED.urls),
    path("plain/", PLAIN.urls),
    path("oav-label/", LABELLED.urls),
    path("oav-override/", OVERRIDDEN.urls),
]
