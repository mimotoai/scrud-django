"""Versions of one scrud ninja API side by side (`tests.versioned`):
``v1`` at ``/v1/`` (namespace ``scrud-v1``) and ``v2``, declared as v1
with its posts and word count replaced, its to-do lists served under the
slug ``todo-items`` (one type, one IRI, one row: the row keeps v1's slug),
``tags`` and ``comments/`` added and ``notes/`` removed, at ``/x/v2/``
under the outer namespace ``x``
(``x:scrud-v2``); a plain ``NinjaAPI`` at ``/v0/`` (namespace ``legacy``,
not scrud's), whose hand-written ``posts/`` write through
``ModelWorkflow.write`` and ``.delete`` (`tests.versioned.legacy_posts`);
scoped-rbac's semantic documents; and the UI at ``/``."""

import ninja
from django.urls import include, path

import scrud_django.ninja

from .versioned import (
    POST_WORKFLOW,
    comments_v2,
    folders_spec,
    legacy_posts,
    notes_v1,
    posts_v1,
    posts_v2,
    tags_spec,
    todo_lists_spec,
    word_count_v1,
    word_count_v2,
)

V0 = ninja.NinjaAPI(urls_namespace="legacy")
V1 = scrud_django.ninja.api(
    version="v1",
    types=[todo_lists_spec, folders_spec, word_count_v1],
    routers={"posts/": posts_v1, "notes/": notes_v1},
    docs_url="/docs",
    openapi_url="/openapi.json",
)
V2 = scrud_django.ninja.api(
    version="v2",
    based_on=V1,
    replace={
        "posts/": posts_v2,
        "word-count": word_count_v2,
        "todo-lists": todo_lists_spec.with_slug("todo-items"),
    },
    add=[tags_spec],
    add_routers={"comments/": comments_v2},
    remove=["notes/"],
    docs_url="/docs",
    openapi_url="/openapi.json",
)

#: The legacy API's workflow of posts: unversioned (the legacy API is no
#: scrud version). It registers the versions' one state (`post_state`), and
#: as Post is governed by versions, its writes are checked with the
#: governing registration's state, as v1's and v2's are.
V0_POST_WORKFLOW = POST_WORKFLOW()
V0.add_router("posts/", legacy_posts(V0_POST_WORKFLOW))

urlpatterns = [
    path("v0/", V0.urls),
    path("v1/", V1.urls),
    path("x/", include(([path("v2/", V2.urls)], "x"))),
    path("semantic/", include("scoped_rbac.semantic_urls")),
    path("", include("scrud_django.ui.urls")),
]
