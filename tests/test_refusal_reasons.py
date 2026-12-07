"""A refusal's ``reasons`` (scoped-rbac 0.13: the messages of the
requester's conditions that refused it) are told only to a requester who may
read what was refused (spec §4, "Messages on refusal"): a refused write of
an item they cannot read carries none, on either front end, uniform errors on
or off, as the UI tells them none (`tests.test_ui_writes`); a reader's, and a
refused create's, carry them."""

import json

import pytest
from django.db import connection
from django.urls import reverse
from django.utils.http import quote_etag
from safetydance_django.test import *  # noqa: F403, F401

from scrud_django.core.resources import item_refusal_shows_reasons
from scrud_django.registration import ResourceRegistration, get_resource_type_for

from .fixtures import *  # noqa: F401, F403
from .fixtures import DEFAULT_CONTEXT, TYPE_URI_TODO, assign_role
from .front_ends import api_url
from .steps import *  # noqa: F403, F401

TODO = {
    "title": "Buy milk",
    "status": "not started",
    "priority": "medium",
    "assignee": "http://somewhere.example/someone",
}
DONE = {**TODO, "status": "done"}
MESSAGE = "Done is not for you"
NOT_DONE = {"condition": 'status != "done"', "message": MESSAGE}
DENIED = "You do not have permission to perform this action."

#: The 403 of a refusal without reasons, as each setting of uniform errors
#: answers it (the body every 403 had before scoped-rbac 0.13).
FORBIDDEN = {
    True: {
        "type": "about:blank",
        "title": "Forbidden",
        "status": 403,
        "detail": DENIED,
        "code": "permission_denied",
    },
    False: {"detail": DENIED},
}

UNIFORM = pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])


@pytest.fixture
def ninja_carries_no_reasons_yet(request, front_end):
    """The ninja front end answers no refusal with ``reasons`` until #60's
    Task 5 has its access errors carry them (its core raises
    ``AccessDenied()`` without them): a test expecting them fails there,
    strictly, so that it is noticed when it starts passing."""
    if front_end == "ninja":
        request.applymarker(
            pytest.mark.xfail(
                strict=True,
                reason="ninja carries no refusal reasons until #60 Task 5",
            )
        )


def a_todo(front_end):
    api_url(front_end, "todos-list")
    return ResourceRegistration.register(dict(TODO), "todos")


def put_done(front_end, user, todo):
    Given.http.force_login(user)
    When.http.put(
        api_url(front_end, "todos-detail", args=[todo.pk]),
        data=json.dumps(DONE),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(todo.etag),
        HTTP_ACCEPT="application/json",
    )
    Then.http.status_code_is(403)
    return json.loads(Http.response.content)


@pytest.mark.django_db
@UNIFORM
@test_context
def test_a_non_readers_refused_put_carries_no_reasons(front_end, settings, uniform):
    """May PUT (under a condition with a message) but not GET: the 403 is
    the one without reasons, and names no condition."""
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "UNIFORM_ERRORS": uniform}
    todo = a_todo(front_end)
    writer = assign_role({"http.PUT": {TYPE_URI_TODO: NOT_DONE}}, DEFAULT_CONTEXT)
    body = put_done(front_end, writer, todo)
    assert body == FORBIDDEN[uniform]
    assert "reasons" not in body
    assert MESSAGE not in Http.response.content.decode()


@pytest.mark.django_db
@UNIFORM
@test_context
def test_a_readers_refused_put_carries_its_reasons(
    front_end, ninja_carries_no_reasons_yet, settings, uniform
):
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "UNIFORM_ERRORS": uniform}
    todo = a_todo(front_end)
    reader = assign_role(
        {"http.GET": [TYPE_URI_TODO], "http.PUT": {TYPE_URI_TODO: NOT_DONE}},
        DEFAULT_CONTEXT,
    )
    body = put_done(front_end, reader, todo)
    assert body == {**FORBIDDEN[uniform], "reasons": [MESSAGE]}


@pytest.mark.django_db
@test_context
def test_a_refused_create_carries_its_reasons_without_a_read_grant(
    front_end, ninja_carries_no_reasons_yet
):
    """The rule is an item's: a create refuses the body its requester sent,
    and there is no stored resource for the reasons to tell of."""
    api_url(front_end, "todos-list")
    writer = assign_role({"http.POST": {TYPE_URI_TODO: NOT_DONE}}, DEFAULT_CONTEXT)
    Given.http.force_login(writer)
    When.http.post(
        api_url(front_end, "todos-list"),
        data=json.dumps(DONE),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )
    Then.http.status_code_is(403)
    assert json.loads(Http.response.content) == {
        **FORBIDDEN[True],
        "reasons": [MESSAGE],
    }


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("reads", [False, True], ids=["non-reader", "reader"])
@test_context
def test_reasons_are_decided_before_drf_marks_the_request_for_rollback(
    monkeypatch, reads
):
    """Under ``ATOMIC_REQUESTS``, DRF's handler (through scoped-rbac's)
    marks the request's transaction for rollback (``set_rollback``), after
    which no query runs: whether the requester may read the item (a query)
    is asked before it, so a refused PUT is a plain 403, reasons withheld
    from the non-reader and told to the reader, never a
    ``TransactionManagementError``."""
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    todo = a_todo("drf")
    definition = {"http.PUT": {TYPE_URI_TODO: NOT_DONE}}
    if reads:
        definition["http.GET"] = [TYPE_URI_TODO]
    user = assign_role(definition, DEFAULT_CONTEXT)
    body = put_done("drf", user, todo)
    expected = {**FORBIDDEN[True], "reasons": [MESSAGE]} if reads else FORBIDDEN[True]
    assert body == expected


@pytest.mark.django_db
def test_item_refusal_shows_reasons_only_for_an_item_found_readable():
    """`item_refusal_shows_reasons`: none for an item missing, a `pk` that
    is no key, or one the front end's readability refuses; the item found
    is what readability is asked of."""
    reverse("todos-list")
    todo = ResourceRegistration.register(dict(TODO), "todos")
    resource_type = get_resource_type_for("todos")
    asked = []

    def readable(obj):
        asked.append(obj.pk)
        return obj.content["title"] == "Buy milk"

    assert item_refusal_shows_reasons(resource_type, todo.pk, readable)
    assert asked == [todo.pk]
    assert not item_refusal_shows_reasons(resource_type, todo.pk, lambda obj: False)
    asked.clear()
    assert not item_refusal_shows_reasons(resource_type, todo.pk + 1000, readable)
    assert not item_refusal_shows_reasons(resource_type, "not-a-key", readable)
    assert asked == []
