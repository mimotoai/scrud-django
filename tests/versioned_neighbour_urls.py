"""`tests.versioned_urls` beside an app's own route named as one of v1's
routes is, ``todo-lists-detail``, outside any namespace: a global name a
version must never fall back to."""

from django.http import HttpResponse
from django.urls import path

from .versioned_urls import urlpatterns as versioned_patterns


def _bare(request, pk):
    return HttpResponse(pk)


urlpatterns = [
    path("bare/todo-lists/<pk>/", _bare, name="todo-lists-detail"),
    *versioned_patterns,
]
