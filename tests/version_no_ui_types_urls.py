"""One API version that does not serve the UI's types
(``api(version="no-ui", ui_types=False)``) beside the UI app: the UI binds
to it (the one scrud API), which cannot serve the UI's own items
(``scrud_django_ui.E003``)."""

from django.urls import include, path

import scrud_django.ninja

from .versioned import folders_spec

NO_UI = scrud_django.ninja.api(version="no-ui", types=[folders_spec], ui_types=False)

urlpatterns = [
    path("no-ui/", NO_UI.urls),
    path("", include("scrud_django.ui.urls")),
]
