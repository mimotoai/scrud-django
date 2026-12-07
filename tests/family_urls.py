"""A scrud ninja API serving type families (`tests.test_family_router`):
unversioned, at ``/api/`` (namespace ``family-t6``), serving a
code-declared type (``family-t6-parity``) that a family type defined
alike is compared with, and its OpenAPI document; then, under ``/api/``
too and mounted after it, an app's own ninja API (``family-t6-own/``,
namespace ``family-t6-own``) and a plain Django view
(``family-t6-plain/<key>/``), which every path that is no served family
type falls through to; un-namespaced routes at ``/legacy/`` named as the
routes of a type ``family-t6-legacy`` would be; scoped-rbac's semantic
documents; and the UI at ``/``. Its namespaces are its own."""

import ninja
from django.http import JsonResponse
from django.urls import include, path

import scrud_django.ninja
from scrud_django import registration

PARITY_URI = "tests://FamilyT6Parity"
PARITY_SLUG = "family-t6-parity"
SCHEMA = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
    },
}
CONTEXT = {"@context": {"name": "https://family-t6.test/terms/name"}}

PARITY = registration.json_resource_type_spec(
    PARITY_URI,
    PARITY_SLUG,
    schema_func=lambda: SCHEMA,
    context_func=lambda: CONTEXT,
)

API = scrud_django.ninja.api(
    types=[PARITY], urls_namespace="family-t6", openapi_url="/openapi.json"
)

OWN = ninja.NinjaAPI(urls_namespace="family-t6-own")
own = ninja.Router()


@own.get("/family-t6-own/")
def own_list(request):
    return {"own": "list"}


@own.get("/family-t6-own/{key}/")
def own_item(request, key: str):
    return {"own": key}


OWN.add_router("", own)


def plain(request, key):
    return JsonResponse({"plain": key})


urlpatterns = [
    path("api/", API.urls),
    path("api/", OWN.urls),
    path("api/family-t6-plain/<str:key>/", plain),
    # Un-namespaced routes named as a type's would be (as a DRF router's
    # basename names them), elsewhere: never a family type's links.
    path(
        "legacy/family-t6-legacy/", plain, {"key": "list"}, name="family-t6-legacy-list"
    ),
    path("legacy/family-t6-legacy/<str:key>/", plain, name="family-t6-legacy-detail"),
    path("semantic/", include("scoped_rbac.semantic_urls")),
    path("", include("scrud_django.ui.urls")),
]
