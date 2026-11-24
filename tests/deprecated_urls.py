"""Two versions of one scrud ninja API, the first deprecated: ``old`` at
``/old/`` (deprecated with a sunset date and both links) and ``new`` at
``/new/`` (not deprecated), each with its docs and OpenAPI document, its
to-do lists and its own-model posts and notes (`tests.versioned`). Its labels are its own (not ``v1`` and ``v2``): a
label is registered process-wide, and importing this URLconf must not
replace the registrations `tests.versioned_urls` made under them."""

from django.urls import path

import scrud_django.ninja

from .versioned import (
    DEPRECATED_AT,
    DEPRECATION_LINK,
    SUNSET_AT,
    SUNSET_LINK,
    notes_v1,
    posts_v1,
    posts_v2,
    todo_lists_spec,
)

V1 = scrud_django.ninja.api(
    version="old",
    types=[todo_lists_spec],
    routers={"posts/": posts_v1, "notes/": notes_v1},
    docs_url="/docs",
    openapi_url="/openapi.json",
    deprecated=DEPRECATED_AT,
    sunset=SUNSET_AT,
    deprecation_link=DEPRECATION_LINK,
    sunset_link=SUNSET_LINK,
)
V2 = scrud_django.ninja.api(
    version="new",
    types=[todo_lists_spec],
    routers={"posts/": posts_v2},
    docs_url="/docs",
    openapi_url="/openapi.json",
)

urlpatterns = [
    path("old/", V1.urls),
    path("new/", V2.urls),
]
