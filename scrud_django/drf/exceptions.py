"""scrud's errors on DRF: the exception handler (``REST_FRAMEWORK =
{"EXCEPTION_HANDLER": "scrud_django.drf.exceptions.scrud_exception_handler"}``)
and the wrapping of a `ScrudException` as the ``APIException`` DRF's views
and handlers know (`as_drf`, `drf_errors`)."""

import functools

from django.core.exceptions import ImproperlyConfigured
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from rest_framework.exceptions import APIException
from rest_framework.views import exception_handler as drf_exception_handler
from scoped_rbac import access
from scoped_rbac.rest import exception_handler as scoped_rbac_exception_handler

from scrud_django import exceptions
from scrud_django.drf.renderers import DOCUMENT_RENDERERS
from scrud_django.exceptions import ScrudAPIException, ScrudException

__all__ = ["ScrudAPIException", "as_drf", "drf_errors", "scrud_exception_handler"]


def scrud_exception_handler(exc, context):
    """Scrud errors keep their own body; everything else gets scoped-rbac's
    RFC 9457 problem details, except that a refusal's ``reasons`` are
    withheld from a requester the view says may not be told them
    (`reasons_withheld`)."""
    if isinstance(exc, ScrudAPIException):
        exc = exc.scrud
    if not isinstance(exc, ScrudException):
        # Decided before scoped-rbac's handler, which marks the request's
        # transaction for rollback (ATOMIC_REQUESTS): no query runs after.
        withheld = reasons_withheld(exc, context)
        response = scoped_rbac_exception_handler(exc, context)
        if withheld and response is not None and isinstance(response.data, dict):
            response.data.pop("reasons", None)
        return response
    response = drf_exception_handler(as_drf(exc), context)
    response.data = exc.response_data(context)
    response.data["status"] = response.status_code
    for name, value in exc.answer_headers.items():
        response[name] = value
    try:
        request = context["request"]
        renderer = request.accepted_renderer
        # The "json" format, or a schema or JSON-LD document's renderer
        # (formats schema-json and ld-json). Another renderer (e.g. an
        # adopter's application/vnd.api+json) keeps its media type.
        if renderer.format == "json" or isinstance(renderer, DOCUMENT_RENDERERS):
            response.content_type = "application/problem+json"
            response["Content-Type"] = "application/problem+json"
    except AttributeError:
        pass
    return response


def reasons_withheld(exc, context) -> bool:
    """Whether the ``reasons`` scoped-rbac's handler would give the refusal
    `exc` (a 401 or 403) are to be withheld: it has some (its own, else
    those an ``IsAuthorized`` check recorded on the request) and the view
    says its requester may not be told them (a scrud resource view's
    ``refusal_shows_reasons``: on an item's route, an item they cannot
    read, `scrud_django.core.resources.item_refusal_shows_reasons`). A view
    without that method keeps them."""
    view = context.get("view")
    shows = getattr(view, "refusal_shows_reasons", None)
    request = context.get("request")
    if shows is None or request is None or not _refusal(exc):
        return False
    reasons = getattr(exc, "reasons", None)
    if reasons is None:
        reasons = access.recorded_reasons(request)
    return bool(reasons) and not shows(request)


def _refusal(exc) -> bool:
    """Whether `exc` is answered as a refusal, a 401 or 403 (scoped-rbac's
    ``AccessDenied``, Django's ``PermissionDenied``, or an API error of one
    of those statuses), which may carry reasons."""
    return isinstance(exc, access.AccessDenied | DjangoPermissionDenied) or (
        isinstance(exc, APIException) and exc.status_code in (401, 403)
    )


def as_drf(exc):
    """`exc` (a `ScrudException`) as the ``APIException`` DRF's views and
    handlers know: its status code, its detail (an ``ErrorDetail`` of the
    message and the error's ``default_code``), and `exc` itself as ``.scrud``
    (`scrud_django.exceptions.ScrudAPIException`, defined there once, at
    import). Without DRF installed there is none: ``ImproperlyConfigured``."""
    wrapper = exceptions.ScrudAPIException
    if wrapper is None:
        raise ImproperlyConfigured(
            "scrud_django.drf.exceptions.as_drf needs Django REST framework, "
            "which is not installed: a scrud error is a ScrudException without it."
        )
    return wrapper(exc)


def drf_errors(func):
    """Decorate a DRF function view (``@api_view``) so that a `ScrudException`
    it raises reaches DRF's handlers as `as_drf` of it. Apply it below
    ``@api_view``."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ScrudException as exc:
            raise as_drf(exc) from exc

    return wrapper
