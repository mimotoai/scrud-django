"""Two API versions (``drift-a``, ``drift-b``) serving one stored type,
``folders``, with different hooks: ``drift-b`` filters its list on its
content. Its import is refused (``ImproperlyConfigured``: a stored type has
one representation in the process, `scrud_django.registration`'s
``check_representations``); built with that check bypassed, it is
``scrud_django.E016`` (a stored type's representation is its stored
document, the same in every version)."""

import dataclasses

from django.urls import include, path

import scrud_django.ninja

from .versioned import folders_spec

DRIFT_A = scrud_django.ninja.api(label="drift-a", types=[folders_spec], ui_types=False)
DRIFT_B = scrud_django.ninja.api(
    label="drift-b",
    types=[
        dataclasses.replace(
            folders_spec,
            options=dataclasses.replace(folders_spec.options, content_filter=True),
        )
    ],
    ui_types=False,
)

urlpatterns = [
    path("drift-a/", DRIFT_A.urls),
    path("drift-b/", DRIFT_B.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
