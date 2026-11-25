"""The API version ``declared`` of `tests.version_declared_urls` (imported
first), declared again alike in a second URLconf, at ``/again/``: the same
types under the same slugs, so the same version."""

from django.urls import include, path

import scrud_django.ninja

from .version_declared_urls import guarded_spec
from .versioned import folders_spec, word_count_v1

AGAIN = scrud_django.ninja.api(
    label="declared",
    types=[guarded_spec, folders_spec, word_count_v1],
    ui_types=False,
)

urlpatterns = [
    path("again/", AGAIN.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
