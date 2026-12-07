"""An unversioned ninja API (namespace ``inner``, not the UI's types)
nested two includes deep, ``a:b:inner`` (``tests.test_core_versions``)."""

from django.urls import include, path

import scrud_django.ninja
from scrud_django import registration

from .resource_types import TODOS_TYPE

API = scrud_django.ninja.api(
    types=[registration.json_resource_type_spec(**TODOS_TYPE)],
    urls_namespace="inner",
    ui_types=False,
)

urlpatterns = [
    path("a/", include(([path("b/", include(([path("api/", API.urls)], "b")))], "a"))),
]
