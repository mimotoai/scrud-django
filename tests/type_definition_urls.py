"""The test types' ninja API (`tests.ninja_api`) at the root, beside an API
version (``def-t5``, at ``/def-t5/``) serving a type and an own-model
router's prefix that no other API serves, and with the unversioned
own-model API of `tests.own_model_urls` built: the slugs a fixed route
serves in one API alone, which a ``TypeDefinition`` may not take
(`tests.test_type_definitions`). Its label is its own."""

import ninja
from django.urls import include, path

import scrud_django.ninja
from scrud_django import registration

# own_model_urls builds the unversioned API serving "articles/".
from . import ninja_api, own_model_urls  # noqa: F401

VERSIONED = registration.json_resource_type_spec(
    "tests://DefT5Versioned",
    "def-t5-versioned",
    schema_func=lambda: {"type": "object"},
)

VERSION = scrud_django.ninja.api(
    label="def-t5",
    types=[VERSIONED],
    routers={"def-t5-own": lambda ctx: ninja.Router()},
    ui_types=False,
)

urlpatterns = [
    path("", ninja_api.URLS),
    path("def-t5/", VERSION.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
