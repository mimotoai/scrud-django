"""The API version ``declared`` of `tests.version_declared_urls` (imported
first) declared again in a second URLconf without its guarded type: its
import is ``ImproperlyConfigured``, as the first URLconf still routes the
guarded type, whose hooks must stay."""

from django.urls import path

import scrud_django.ninja

from . import version_declared_urls  # noqa: F401 (declared first)
from .versioned import folders_spec, word_count_v1

SMALLER = scrud_django.ninja.api(
    label="declared", types=[folders_spec, word_count_v1], ui_types=False
)

urlpatterns = [path("smaller/", SMALLER.urls)]
