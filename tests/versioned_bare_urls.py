"""`tests.versioned_urls` and two more plain ``NinjaAPI``s writing posts
through its legacy workflow (``V0_POST_WORKFLOW``) with nothing before
``ModelWorkflow.write`` and ``.delete``: unlike the legacy API's routes
(`tests.versioned.legacy_posts`), no scrud `entry` resolves the user (and
checks a session's CSRF token) first (`bare_posts`). So the user these
write as, and the CSRF check of a session's write, are ``write``'s and
``delete``'s own (`tests.test_model_workflow_write`).

``/bare/`` (namespace ``bare-posts``) has no ninja authentication: the
session's user, or the ``SCOPED_RBAC["NINJA_USER"]`` hook's. ``/token/``
(namespace ``token-posts``) authenticates a bearer token naming a user,
active or not (`UserToken`, so ``request.auth`` is that user). Neither
declares an API version."""

from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.urls import path
from ninja import NinjaAPI, Router
from ninja.security import HttpBearer

from .models import Post
from .versioned import PostInV1, _legacy_answer, updater
from .versioned_urls import V0_POST_WORKFLOW
from .versioned_urls import urlpatterns as versioned_urlpatterns


class UserToken(HttpBearer):
    """A bearer token that is a username: that user, active or not, as
    ``request.auth`` (none, a 401, for no such user)."""

    def authenticate(self, request, token):
        return get_user_model().objects.filter(username=token).first()


def bare_posts(workflow):
    """`tests.versioned.legacy_posts`' create (a POST to the list), update
    (a POST to an item) and delete, through `workflow`'s ``write`` and
    ``delete``, answered as the legacy API answers them
    (`tests.versioned._legacy_answer`), with no decorator."""
    router = Router()

    def missing():
        return JsonResponse({"error": "not_found", "message": "Not found."}, status=404)

    @router.post("/", url_name="post-list", operation_id="bare_post_create")
    def create_post(request, payload: PostInV1):
        values = payload.model_dump(exclude_unset=True)
        return _legacy_answer(
            201,
            lambda: workflow.write(
                request,
                instance=None,
                values=values,
                save=lambda: Post.objects.create(**values),
            ),
        )

    @router.post("/{pk}/", url_name="post-detail", operation_id="bare_post_update")
    def update_post(request, pk: int, payload: PostInV1):
        post = Post.objects.filter(pk=pk).first()
        if post is None:
            return missing()
        values = payload.model_dump(exclude_unset=True)
        return _legacy_answer(
            200,
            lambda: workflow.write(
                request, instance=post, values=values, save=updater(post, values)
            ),
        )

    @router.delete("/{pk}/", url_name="post-detail", operation_id="bare_post_delete")
    def delete_post(request, pk: int):
        post = Post.objects.filter(pk=pk).first()
        if post is None:
            return missing()
        return _legacy_answer(204, lambda: workflow.delete(request, instance=post))

    return router


BARE = NinjaAPI(urls_namespace="bare-posts")
BARE.add_router("posts/", bare_posts(V0_POST_WORKFLOW))
TOKEN = NinjaAPI(urls_namespace="token-posts", auth=UserToken())
TOKEN.add_router("posts/", bare_posts(V0_POST_WORKFLOW))

urlpatterns = [
    path("bare/", BARE.urls),
    path("token/", TOKEN.urls),
    *versioned_urlpatterns,
]
