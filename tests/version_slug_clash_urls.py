"""An API version (``clash``) serving one slug twice: the stored type
``folders`` and an own-model router at ``folders/``
(``scrud_django.E015``)."""

from django.urls import include, path
from ninja import Router

import scrud_django.ninja

from .versioned import folders_spec


def folder_names(ctx):
    router = Router()

    @router.get("/names/", url_name="folder-names")
    def names(request):
        return []

    return router


CLASH = scrud_django.ninja.api(
    version="clash",
    types=[folders_spec],
    routers={"folders/": folder_names},
    ui_types=False,
)

urlpatterns = [
    path("clash/", CLASH.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
