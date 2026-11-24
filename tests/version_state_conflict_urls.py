"""Two API versions (``state-a``, ``state-b``) serving ``tests.Post``
through own-model routers whose workflows read each version's
representation (``schema_out=PostOutV1`` and ``schema_out=PostOutV2``)
instead of one explicit ``state_of``: one model, two states
(``scrud_django.E017``; ``state-a``, the first, keeps governing it)."""

from django.urls import include, path

import scrud_django.ninja
from scrud_django.ninja import workflow_check

from .models import Post
from .versioned import (
    POST,
    V2_FIELDS,
    PostInV1,
    PostInV2,
    PostOutV1,
    PostOutV2,
    _read_router,
)


def posts_a(ctx):
    workflow = workflow_check(
        POST, model=Post, schema_out=PostOutV1, version=ctx.version
    )
    return _read_router(
        ctx,
        model=Post,
        iri=POST,
        schema=PostOutV1,
        name="post",
        workflow=workflow,
        schema_in=PostInV1,
    )


def posts_b(ctx):
    workflow = workflow_check(
        POST, model=Post, schema_out=PostOutV2, version=ctx.version
    )
    return _read_router(
        ctx,
        model=Post,
        iri=POST,
        schema=PostOutV2,
        name="post",
        workflow=workflow,
        schema_in=PostInV2,
        fields=V2_FIELDS,
    )


STATE_A = scrud_django.ninja.api(
    version="state-a", routers={"posts/": posts_a}, ui_types=False
)
STATE_B = scrud_django.ninja.api(
    version="state-b", routers={"posts/": posts_b}, ui_types=False
)

urlpatterns = [
    path("state-a/", STATE_A.urls),
    path("state-b/", STATE_B.urls),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]
