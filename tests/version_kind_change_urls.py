"""Two API versions (``kind-stored``, ``kind-computed``) serving one type
IRI, ``folders``'s: ``kind-stored`` as the stored type, ``kind-computed``
replacing it (``based_on=..., replace=...``) with a computed type under
the same IRI. Its import is refused (``ImproperlyConfigured``: one type IRI
is a stored type or a computed type in the process,
`scrud_django.registration`'s ``check_representations``); built with that
check bypassed, it is ``scrud_django.E016`` (each version's registration
writes its documents into the one ``ResourceType`` row, so the stored
writes would be validated against the computed type's schema)."""

from django.urls import include, path

import scrud_django.ninja

from .versioned import computed_folders, folders_spec

STORED = scrud_django.ninja.api(
    label="kind-stored", types=[folders_spec], ui_types=False
)
COMPUTED = scrud_django.ninja.api(
    label="kind-computed",
    based_on=STORED,
    replace={"folders": computed_folders},
)

urlpatterns = [
    path("kind-stored/", STORED.urls),
    path("kind-computed/", COMPUTED.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
