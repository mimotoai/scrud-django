"""Errors answered without a front end (`scrud_django.core.errors`): the
status, body and headers `error_answer` gives an exception are those the DRF
routes answer it with (``scrud_exception_handler``, the configured
``EXCEPTION_HANDLER``), uniform errors on and off."""

import json
import logging

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.http import Http404
from django.test import RequestFactory
from django.urls import reverse
from fastjsonschema import JsonSchemaValueException
from rest_framework import exceptions as drf
from rest_framework.authentication import SessionAuthentication
from rest_framework.renderers import JSONRenderer
from rest_framework.request import ForcedAuthentication, Request
from safetydance_django.test import *  # noqa: F403, F401
from scoped_rbac import access

from scrud_django.core.errors import error_answer, parse_error_detail
from scrud_django.drf.exceptions import as_drf, scrud_exception_handler
from scrud_django.exceptions import (
    CheckedBodyMismatch,
    ContentFilterError,
    JsonValidationError,
    MethodNotAllowedError,
    QueryParameterError,
    RequestBodyMalformedError,
    UIComponentNameTakenError,
)

from .fixtures import *  # noqa
from .fixtures import uniform_errors_set
from .steps import *  # noqa: F403, F401

CHALLENGE = 'Basic realm="api"'


def same(exc):
    """A case whose DRF exception is the core's own."""
    return exc, exc


def json_invalid():
    return JsonValidationError(
        JsonSchemaValueException(
            "data.name must be string",
            value=1,
            name="data.name",
            definition={"type": "string"},
            rule="type",
        )
    )


# (core exception, the exception the DRF route answers for it), by id.
CASES = {
    "UIComponentNameTakenError": same(UIComponentNameTakenError("row")),
    "JsonValidationError": same(json_invalid()),
    "QueryParameterError": same(QueryParameterError({"a": ["Not a key."]})),
    "CheckedBodyMismatch": same(CheckedBodyMismatch("The save of tests.Article")),
    # The scrud errors standing for an error DRF answers through
    # scoped-rbac's handler: answered as that one.
    "ContentFilterError": (
        ContentFilterError({"0": ["An integer is not a content key."]}),
        drf.ValidationError({"0": ["An integer is not a content key."]}),
    ),
    "MethodNotAllowedError": (
        MethodNotAllowedError("PUT"),
        drf.MethodNotAllowed("PUT"),
    ),
    "RequestBodyMalformedError": (
        RequestBodyMalformedError("JSON parse error - Expecting value"),
        drf.ParseError("JSON parse error - Expecting value"),
    ),
    "AccessDenied": same(access.AccessDenied()),
    "AccessDenied-message": same(access.AccessDenied("Not in this context.")),
    "ObjectNotFound": same(access.ObjectNotFound()),
    "ReservedContext": same(access.ReservedContext()),
    "PrimaryKeyChanged": same(access.PrimaryKeyChanged()),
    "InvalidContext": same(access.InvalidContext()),
    "ConditionalListTooLarge": same(access.ConditionalListTooLarge()),
    "Http404": same(Http404()),
    "Http404-message": same(Http404("No such branch.")),
    "Http404-empty": same(Http404("")),
    "Http404-list": same(Http404(["a", "b"])),
    "ObjectDoesNotExist": (ObjectDoesNotExist("Resource does not exist."), Http404()),
    "PermissionDenied": same(PermissionDenied()),
    "PermissionDenied-message": same(PermissionDenied("Not yours.")),
}

# The cases answered for the anonymous user: an AccessDenied is DRF's
# NotAuthenticated.
ANONYMOUS_CASES = {
    "AccessDenied": same(access.AccessDenied()),
    "NotAuthenticated": (access.AccessDenied(), drf.NotAuthenticated()),
    "Http404": same(Http404()),
}


class Challenging:
    """A view whose first authenticator challenges (DRF's
    ``get_authenticate_header``)."""

    def get_authenticate_header(self, request):
        return CHALLENGE


def drf_answer(exc, user, *, view=None):
    """``(status, body, headers)`` of DRF's exception handler for `exc`
    raised serving a request by `user` (authenticated by the session for the
    anonymous, as the DRF routes are)."""
    django_request = RequestFactory().get("/")
    if user.is_authenticated:
        request = Request(
            django_request, authenticators=[ForcedAuthentication(user, None)]
        )
    else:
        django_request.user = user
        request = Request(django_request, authenticators=[SessionAuthentication()])
    request.accepted_renderer = JSONRenderer()
    request.accepted_media_type = JSONRenderer.media_type
    response = scrud_exception_handler(exc, {"request": request, "view": view})
    body = json.loads(json.dumps(response.data))
    headers = {"Content-Type": response.content_type or "application/json"}
    for name in ("Link", "WWW-Authenticate"):
        if response.has_header(name):
            headers[name] = response[name]
    return response.status_code, body, headers


def core_answer(exc, user, **kwargs):
    request = RequestFactory().get("/")
    request.user = user
    status, body, headers = error_answer(exc, request, **kwargs)
    return status, json.loads(json.dumps(body)), headers


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
@pytest.mark.parametrize("case", CASES)
def test_error_answer_matches_the_drf_answer(admin_login, case, uniform):
    core_exc, drf_exc = CASES[case]
    with uniform_errors_set(uniform):
        assert core_answer(core_exc, admin_login) == drf_answer(drf_exc, admin_login)


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
@pytest.mark.parametrize("case", ANONYMOUS_CASES)
def test_error_answer_matches_the_drf_answer_to_the_anonymous(case, uniform):
    core_exc, drf_exc = ANONYMOUS_CASES[case]
    anonymous = AnonymousUser()
    with uniform_errors_set(uniform):
        assert core_answer(core_exc, anonymous) == drf_answer(drf_exc, anonymous)
        if drf_exc is core_exc and isinstance(core_exc, access.AccessDenied):
            # The route's first authenticator challenges.
            status, _body, headers = core_answer(
                core_exc, anonymous, challenge=CHALLENGE
            )
            assert status == 401
            assert headers["WWW-Authenticate"] == CHALLENGE
            assert (status, _body, headers) == drf_answer(
                drf_exc, anonymous, view=Challenging()
            )


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
def test_a_checked_body_mismatch_answers_its_generic_detail_and_logs_the_message(
    admin_login, uniform, caplog
):
    # Its diagnosis names the model, the key, the type IRI and the fields:
    # the route's bug report, for the server's log, where it is raised
    # (ModelWorkflow.save_checked; tests/test_versioned_v0.py's
    # test_a_raised_mismatch_answered_by_scruds_handlers_logs_once). The
    # client (ninja, DRF, the UI's notice, all through response_data) gets
    # the generic detail, and answering logs it no more.
    message = "The save of tests.Article pk 7 (tests://Article) differs in state"
    for answer in (core_answer, drf_answer):
        caplog.clear()
        with uniform_errors_set(uniform), caplog.at_level(logging.ERROR):
            status, body, _headers = answer(CheckedBodyMismatch(message), admin_login)
        assert status == 500
        assert body["detail"] == CheckedBodyMismatch.default_detail, body
        assert body["status"] == 500
        assert body["title"] == "Checked body mismatch"
        for internal in ("tests.Article", "tests://Article", "pk 7", "state"):
            assert internal not in json.dumps(body), (internal, body)
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_checked_body_mismatch_carries_its_diagnosis_apart():
    # Its diagnosis is the route's bug report: on `diagnosis` only. Its
    # detail, str() and DRF's view of it (as_drf, a handler answering
    # {"detail": str(e)}) are the generic default_detail.
    message = "The save of tests.Article pk 7 (tests://Article) differs in state"
    error = CheckedBodyMismatch(message, checked={"state": "a"}, saved={"state": "b"})
    assert error.diagnosis == message
    assert str(error) == error.detail == CheckedBodyMismatch.default_detail
    assert error.detail.code == "checked_body_mismatch"
    assert error.get_full_details() == {
        "message": CheckedBodyMismatch.default_detail,
        "code": "checked_body_mismatch",
    }
    assert (error.checked, error.saved) == ({"state": "a"}, {"state": "b"})
    wrapped = as_drf(error)
    assert str(wrapped.detail) == CheckedBodyMismatch.default_detail
    assert wrapped.status_code == 500
    for internal in ("tests.Article", "tests://Article", "pk 7"):
        assert internal not in str(error)
        assert internal not in str(wrapped.detail)
    # Without a diagnosis, the generic detail is it.
    assert CheckedBodyMismatch().diagnosis == CheckedBodyMismatch.default_detail


def test_drfs_default_handler_answers_no_diagnosis():
    # A DRF project whose EXCEPTION_HANDLER is DRF's own (not scrud's)
    # answers the wrapped error's detail.
    from rest_framework.views import exception_handler

    message = "The save of tests.Article pk 7 (tests://Article) differs in state"
    response = exception_handler(as_drf(CheckedBodyMismatch(message)), {})
    assert response.status_code == 500
    assert response.data == {"detail": CheckedBodyMismatch.default_detail}


@pytest.mark.django_db
def test_answering_a_checked_body_mismatch_logs_nothing(admin_login, caplog):
    # Its diagnosis is logged once where it is raised; answering it, once or
    # twice, on either front end, logs nothing more.
    message = "The save of tests.Article pk 7 (tests://Article) differs in state"
    error = CheckedBodyMismatch(message)
    with caplog.at_level(logging.ERROR):
        for _ in range(2):
            core_answer(error, admin_login)
            drf_answer(error, admin_login)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.parametrize("exc", [ValueError("x"), KeyError("k"), RuntimeError()])
def test_error_answer_leaves_other_errors_to_the_caller(exc):
    assert error_answer(exc) is None


def test_error_answer_without_a_request_denies_with_a_403():
    status, body, _headers = error_answer(access.AccessDenied())
    assert status == 403
    assert body["status"] == 403


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
@test_context
def test_a_malformed_body_is_answered_as_the_route_answers_it(
    admin_login, todo_list, uniform
):
    body = '{"name": '
    request = RequestFactory().put("/", body, content_type="application/json")
    request.user = admin_login
    with uniform_errors_set(uniform):
        status, answered, headers = error_answer(
            RequestBodyMalformedError(parse_error_detail(request)), request
        )
        Given.http.force_authenticate(admin_login)
        When.http.put(
            reverse("todo-lists-detail", args=[todo_list.pk]),
            data=body,
            content_type="application/json",
            HTTP_IF_MATCH=f'"{todo_list.etag}"',
        )
    assert status == Http.response.status_code == 400
    assert answered == Http.response.json()
    assert headers["Content-Type"] == Http.response["Content-Type"]
    if uniform:
        assert Http.response["Link"].startswith(headers["Link"])
    else:
        assert answered["detail"].startswith("JSON parse error - ")


def precondition_exchange(todo_list, user, method, headers, uniform):
    """``(core, api)``: the core's answer to the failed precondition of a
    `method` request with `headers` on `todo_list`, and the DRF route's
    response to it."""
    from scrud_django.core.resources import item_precondition_answer

    request = getattr(RequestFactory(), method.lower())(
        "/", **{f"HTTP_{k.upper().replace('-', '_')}": v for k, v in headers.items()}
    )
    request.user = user
    with uniform_errors_set(uniform):
        core = item_precondition_answer(
            request,
            etag=todo_list.etag,
            last_modified=todo_list.modified_at,
            method=method,
        )
        Given.http.force_authenticate(user)
        sent = {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in headers.items()}
        url = reverse("todo-lists-detail", args=[todo_list.pk])
        if method == "GET":
            When.http.get(url, **sent)
        else:
            When.http.put(url, data=todo_list.content, format="json", **sent)
    return core, Http.response


@pytest.mark.django_db
@pytest.mark.parametrize("uniform", [True, False])
@pytest.mark.parametrize(
    "method, headers, status",
    [
        ("PUT", {}, 428),
        ("PUT", {"If-Match": '"stale"'}, 412),
        ("PUT", {"If-Match": "not an etag"}, 400),
    ],
)
@test_context
def test_item_precondition_answer_matches_the_drf_route(
    admin_login, todo_list, method, headers, status, uniform
):
    core, api = precondition_exchange(todo_list, admin_login, method, headers, uniform)
    answered, body, answered_headers = core
    assert answered == api.status_code == status
    assert body == api.json()
    assert answered_headers["Content-Type"] == api["Content-Type"]
    if uniform:
        assert api["Link"].startswith(answered_headers["Link"])
    else:
        assert "Link" not in answered_headers


@pytest.mark.django_db
@test_context
def test_item_precondition_answer_of_a_not_modified_get(admin_login, todo_list):
    from scrud_django.core.resources import item_preconditions

    core, api = precondition_exchange(
        todo_list, admin_login, "GET", {"If-None-Match": f'"{todo_list.etag}"'}, True
    )
    status, body, headers = core
    assert status == api.status_code == 304
    assert body == {}
    assert headers["ETag"] == api["ETag"]
    assert "Content-Type" not in headers
    request = RequestFactory().get("/", HTTP_IF_NONE_MATCH=f'"{todo_list.etag}"')
    assert (
        item_preconditions(
            request,
            etag=todo_list.etag,
            last_modified=todo_list.modified_at,
            method="GET",
        )
        == 304
    )


@pytest.mark.django_db
@test_context
def test_item_precondition_answer_proceeds_when_nothing_fails(todo_list):
    from scrud_django.core.resources import item_precondition_answer

    request = RequestFactory().put("/", HTTP_IF_MATCH=f'"{todo_list.etag}"')
    assert (
        item_precondition_answer(
            request,
            etag=todo_list.etag,
            last_modified=todo_list.modified_at,
            method="PUT",
        )
        is None
    )
