"""An API version (``declared``, at ``/declared/``) serving a guarded type,
whose check allows a POST alone, the folders and the v1 word count. Its
label is declared once per process: `tests.version_declared_again_urls`
declares it again alike (allowed), `tests.version_declared_smaller_urls`
without the guarded type (``ImproperlyConfigured`` at its import)."""

from django.urls import include, path

import scrud_django.ninja
from scrud_django import registration

from .versioned import folders_spec, word_count_v1

GUARDED = "tests://DeclaredGuarded"


def post_only(request, resource_type, body, context):
    """Allows a POST alone: a PUT or a DELETE of a guarded resource is
    refused, whatever its grants."""
    return request.method == "POST"


guarded_spec = registration.json_resource_type_spec(
    GUARDED, "declared-guarded", checks=(post_only,)
)

DECLARED = scrud_django.ninja.api(
    label="declared",
    types=[guarded_spec, folders_spec, word_count_v1],
    ui_types=False,
)

urlpatterns = [
    path("declared/", DECLARED.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
