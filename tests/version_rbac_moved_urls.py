"""Two API versions (``rbac-a``, ``rbac-b``) serving ``tests.Post``, the
second accepting a body that nests ``rbac_context`` under ``meta``
(``scrud_django.E018``: a grant's condition reads the same field in every
version)."""

from django.urls import include, path
from ninja import Schema

import scrud_django.ninja

from .versioned import POST, POST_WORKFLOW, Post, PostOutV2, _read_router, posts_v1


class Meta(Schema):
    rbac_context: str = ""


class PostInNested(Schema):
    """v2's post as written, with ``rbac_context`` moved."""

    headline: str = ""
    status: str = "draft"
    meta: Meta = Meta()


def posts_nested(ctx):
    return _read_router(
        ctx,
        model=Post,
        iri=POST,
        schema=PostOutV2,
        name="post",
        workflow=POST_WORKFLOW(version=ctx.version),
        schema_in=PostInNested,
        fields={"headline": "title", "status": "state"},
    )


RBAC_A = scrud_django.ninja.api(
    version="rbac-a", routers={"posts/": posts_v1}, ui_types=False
)
RBAC_B = scrud_django.ninja.api(
    version="rbac-b", routers={"posts/": posts_nested}, ui_types=False
)

urlpatterns = [
    path("rbac-a/", RBAC_A.urls),
    path("rbac-b/", RBAC_B.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
