"""Two API versions (``rbac-a``, ``rbac-d``) serving ``tests.Post``, the
second accepting a body that holds ``rbac_context`` under an optional
``meta`` (``Meta | None``: ``anyOf`` a ``$ref`` or null), which
``scrud_django.E018`` finds."""

from django.urls import include, path
from ninja import Schema

import scrud_django.ninja

from .versioned import POST, POST_WORKFLOW, Post, PostOutV2, _read_router, posts_v1


class Meta(Schema):
    rbac_context: str = ""


class PostInOptional(Schema):
    headline: str = ""
    status: str = "draft"
    meta: Meta | None = None


def posts_optional(ctx):
    return _read_router(
        ctx,
        model=Post,
        iri=POST,
        schema=PostOutV2,
        name="post",
        workflow=POST_WORKFLOW(version=ctx.version),
        schema_in=PostInOptional,
        fields={"headline": "title", "status": "state"},
    )


RBAC_A = scrud_django.ninja.api(
    version="rbac-a", routers={"posts/": posts_v1}, ui_types=False
)
RBAC_D = scrud_django.ninja.api(
    version="rbac-d", routers={"posts/": posts_optional}, ui_types=False
)

urlpatterns = [
    path("rbac-a/", RBAC_A.urls),
    path("rbac-d/", RBAC_D.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
