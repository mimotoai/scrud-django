"""The problem types of runtime type definitions and type families (#59)."""

import json

import ninja
import pytest
from django.test import RequestFactory

from scrud_django.exceptions import (
    ScrudException,
    TypeDefinitionInvalidError,
    TypeFamilyInUseError,
    TypeFamilyInvalidError,
    TypeInUseError,
)
from scrud_django.ninja import errors

BASE = "https://api.openteams.com/http-problem/"

CASES = [
    (TypeDefinitionInvalidError, 400, "type-definition-invalid"),
    (TypeFamilyInvalidError, 400, "type-family-invalid"),
    (TypeInUseError, 409, "type-in-use"),
    (TypeFamilyInUseError, 409, "type-family-in-use"),
]


@pytest.mark.parametrize("cls,status,slug", CASES, ids=lambda v: str(v))
def test_each_problem_type_answers_through_ninja(cls, status, slug):
    api = ninja.NinjaAPI(urls_namespace=f"scrud-family-errors-{slug}")
    errors.install(api)

    response = api.on_exception(RequestFactory().get("/"), cls("the reason"))

    assert response.status_code == status
    body = json.loads(response.content)
    assert body["type"] == BASE + slug
    assert body["status"] == status
    assert "the reason" in json.dumps(body)


@pytest.mark.parametrize("cls,status,slug", CASES, ids=lambda v: str(v))
def test_each_problem_type_is_a_scrud_exception_with_a_title(cls, status, slug):
    exc = cls("the reason")
    assert isinstance(exc, ScrudException)
    assert exc.status_code == status
    assert exc.type == BASE + slug
    assert exc.title
    assert str(exc.detail) == "the reason"
