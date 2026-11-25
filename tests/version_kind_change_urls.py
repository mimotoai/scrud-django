"""Two API versions (``kind-stored``, ``kind-computed``) serving one type
IRI, ``folders``'s: ``kind-stored`` as the stored type, ``kind-computed``
replacing it (``based_on=..., replace=...``) with a computed type under
the same IRI (``scrud_django.E016``: each version's registration writes its
documents into the one ``ResourceType`` row, so the stored writes would be
validated against the computed type's schema)."""

from django.urls import include, path

import scrud_django.ninja
from scrud_django import registration

from .versioned import FOLDER, folders_spec


def _folder_name(request, key):
    return {"key": key, "name": key}


computed_folders = registration.computed_resource_type_spec(
    FOLDER,
    "folders",
    schema_func=lambda: {
        "$id": FOLDER,
        "$schema": "http://json-schema.org/draft-04/schema",
        "title": "Folder",
        "type": "object",
        "properties": {"key": {"type": "string"}, "name": {"type": "string"}},
    },
    context_func=lambda: {"ex": "http://example.org/folder#"},
    compute=_folder_name,
)

STORED = scrud_django.ninja.api(
    version="kind-stored", types=[folders_spec], ui_types=False
)
COMPUTED = scrud_django.ninja.api(
    version="kind-computed",
    based_on=STORED,
    replace={"folders": computed_folders},
)

urlpatterns = [
    path("kind-stored/", STORED.urls),
    path("kind-computed/", COMPUTED.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
