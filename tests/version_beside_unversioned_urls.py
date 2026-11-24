"""An unversioned scrud API (``plain-beside``, at ``/plain/``, serving
``partner-profiles``) beside an API version (``beside``, at ``/beside/``,
serving ``folders`` and the UI's types) and the UI app: bound to the version
(``SCRUD_UI["API_VERSION"] = "beside"``), the UI serves no type only the
unversioned API routes (``scrud_django_ui.W004``)."""

from django.urls import include, path

import scrud_django.ninja
from scrud_django import registration

from .resource_types import PARTNER_PROFILES_TYPE
from .versioned import folders_spec

partner_profiles_spec = registration.json_resource_type_spec(**PARTNER_PROFILES_TYPE)

PLAIN = scrud_django.ninja.api(
    types=[partner_profiles_spec], urls_namespace="plain-beside", ui_types=False
)
BESIDE = scrud_django.ninja.api(version="beside", types=[folders_spec])

urlpatterns = [
    path("plain/", PLAIN.urls),
    path("beside/", BESIDE.urls),
    path("", include("scrud_django.ui.urls")),
]
