"""An API version (``gov-reload``, at ``/gov-reload/``) whose router factory
governs ``tests.Post`` with a ``state_of`` and a ``contexts_for`` defined
at this module's level: reloaded (``importlib.reload``), the module builds
new, equal functions, and the version governs the model again, alike."""

import ninja
from django.urls import path

import scrud_django.ninja
from scrud_django.ninja import workflow_check

from .models import Post
from .versioned import POST


def reload_state(post):
    return {"title": post.title, "state": post.state}


def reload_contexts(post):
    return [post.rbac_context]


def posts(ctx):
    workflow_check(
        POST,
        model=Post,
        state_of=reload_state,
        contexts_for=reload_contexts,
        label=ctx.label,
    )
    return ninja.Router()


GOV_RELOAD = scrud_django.ninja.api(
    label="gov-reload", routers={"posts/": posts}, ui_types=False
)

urlpatterns = [path("gov-reload/", GOV_RELOAD.urls)]
