"""Two API versions of one computed type: ``removed-1`` serves the word
count (`tests.versioned.word_count_v1`) and ``removed-2``, based on it,
removes it. Inside ``removed-2`` no lookup answers with ``removed-1``'s
registration of it (its ``compute``, its slug)."""

from django.urls import include, path

import scrud_django.ninja

from .versioned import word_count_v1

REMOVED_1 = scrud_django.ninja.api(
    label="removed-1", types=[word_count_v1], ui_types=False
)
REMOVED_2 = scrud_django.ninja.api(
    label="removed-2", based_on=REMOVED_1, remove=["word-count"], ui_types=False
)

urlpatterns = [
    path("removed-1/", REMOVED_1.urls),
    path("removed-2/", REMOVED_2.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
