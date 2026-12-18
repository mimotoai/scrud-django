"""The request the outbox sender builds links and asks questions on (#63):
no live request exists when it runs, so its scheme and host come from
``SCRUD_OUTBOX["BASE_URL"]``."""

from urllib.parse import urlsplit

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest

from scrud_django.outbox import conf


class _OutboxRequest(HttpRequest):
    """A request answering ``BASE_URL``'s scheme and host, never consulting
    ``ALLOWED_HOSTS``."""

    def _base(self):
        url = conf.base_url()
        if url is None:
            raise ImproperlyConfigured("SCRUD_OUTBOX['BASE_URL'] is not set")
        return urlsplit(url)

    def get_host(self):
        return self._base().netloc

    def _get_scheme(self):
        url = conf.base_url()
        return urlsplit(url).scheme if url else "http"


def outbox_request(user=None) -> HttpRequest:
    """A GET request for `user` (anonymous when ``None``) at ``BASE_URL``;
    callers may set its method. ``get_host()`` raises
    ``ImproperlyConfigured`` when ``BASE_URL`` is unset."""
    request = _OutboxRequest()
    request.method = "GET"
    request.user = user if user is not None else AnonymousUser()
    return request
