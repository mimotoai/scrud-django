"""``api(label=...)``, an API version, beside django-ninja's own
``version=``, the OpenAPI document's ``info.version``: an unversioned API
given ``version="1.0.0"`` as in 0.18 (namespace ``scrud``, at ``/api/``), and
two versions of their own labels (``oav-label``, which documents its label,
and ``oav-override``, whose ``version="4.5.6"`` overrides it)."""

from django.urls import path

import scrud_django.ninja

UNVERSIONED = scrud_django.ninja.api(
    types=[], ui_types=False, version="1.0.0", openapi_url="/openapi.json"
)
LABELLED = scrud_django.ninja.api(
    label="oav-label", types=[], ui_types=False, openapi_url="/openapi.json"
)
OVERRIDDEN = scrud_django.ninja.api(
    label="oav-override",
    types=[],
    ui_types=False,
    version="4.5.6",
    openapi_url="/openapi.json",
)

urlpatterns = [
    path("api/", UNVERSIONED.urls),
    path("oav-label/", LABELLED.urls),
    path("oav-override/", OVERRIDDEN.urls),
]
