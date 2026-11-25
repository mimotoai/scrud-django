"""A grant's condition reads the same fields whichever API version carries
the request (`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/``):
``rbac_context`` is at the same path, with the same type, in every
version's input, while the other fields differ (``title``/``headline``).
One grant conditioned on it answers alike through both. A version whose
input schema moves it is ``scrud_django.E018``."""

import contextlib

import pytest
from django.core import checks

from scrud_django.checks import (
    check_rbac_context_versions,
    rbac_context_placements,
)
from scrud_django.core import documents

from .fixtures import assign_role
from .versioned import POST
from .versioned_fixtures import BASES, FIELDS, VERSIONED, _body, served  # noqa: F401

MOVED_URLS = "tests.version_rbac_moved_urls"
OPTIONAL_URLS = "tests.version_rbac_optional_urls"
#: The status of a write the condition refuses.
STATUS_B = 403

#: Reads posts in both contexts, writes only those of team-a.
CONDITIONAL = {
    "http.GET": [POST, f"{POST}/list"],
    "http.POST": {POST: {"condition": 'rbac_context == "team-a"'}},
    "http.PUT": {POST: {"condition": 'rbac_context == "team-a"'}},
}


def _in(version, title, context, state="draft"):
    body = _body(version, title, state)
    return {**body, "rbac_context": context}


def _answers(client, version):
    """The statuses of one version's writes: creates in each context, then
    a team-a post updated in place, and moved to team-b."""
    base = BASES[version]
    answers = {}
    for context in ("team-a", "team-b"):
        response = client.post(
            f"{base}posts/",
            _in(version, "t", context),
            content_type="application/json",
        )
        answers[f"create {context}"] = response.status_code
    created = client.post(
        f"{base}posts/", _in(version, "u", "team-a"), content_type="application/json"
    )
    path = created["Location"].removeprefix("http://testserver")
    etag = created["ETag"]
    kept = client.put(
        path,
        _in(version, "v", "team-a"),
        content_type="application/json",
        HTTP_IF_MATCH=etag,
    )
    answers["update in team-a"] = kept.status_code
    moved = client.put(
        path,
        _in(version, "v", "team-b"),
        content_type="application/json",
        HTTP_IF_MATCH=kept["ETag"],
    )
    answers["move to team-b"] = moved.status_code
    return answers


@pytest.mark.django_db
@VERSIONED
def test_a_conditional_grant_answers_alike_in_every_version(served, client):  # noqa: F811
    client.force_login(assign_role(CONDITIONAL, "team-a", "team-b"))
    answers = {version: _answers(client, version) for version in BASES}
    assert answers["v1"] == answers["v2"], answers
    # The condition decides: team-a is allowed, team-b is not.
    assert answers["v1"]["create team-a"] == 201, answers
    assert answers["v1"]["create team-b"] == STATUS_B, answers
    assert answers["v1"]["update in team-a"] == 200, answers
    assert answers["v1"]["move to team-b"] == STATUS_B, answers
    # Other fields differ, so the answer is not the versions' shared shape.
    assert FIELDS["v1"] != FIELDS["v2"]


@pytest.mark.django_db
@VERSIONED
def test_the_shipped_versions_pass_e018(served):  # noqa: F811
    placements = rbac_context_placements({"v1", "v2"})[POST]
    assert placements == {
        "v1": {"rbac_context": "string"},
        "v2": {"rbac_context": "string"},
    }, placements
    assert check_rbac_context_versions(None) == []
    assert "scrud_django.E018" not in {
        m.id for m in checks.run_checks(tags=[checks.Tags.urls])
    }


@pytest.mark.django_db
@pytest.mark.urls(MOVED_URLS)
def test_a_moved_rbac_context_is_e018():
    errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert POST in error.msg, error.msg
    assert "'rbac-a' and 'rbac-b'" in error.msg, error.msg
    assert "meta.rbac_context" in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E018" in {m.id for m in ran}, ran


@pytest.mark.django_db
@pytest.mark.urls(OPTIONAL_URLS)
def test_rbac_context_under_an_optional_model_is_e018():
    errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    assert "meta.rbac_context" in errors[0].msg, errors[0].msg
    assert "'rbac-d': meta.rbac_context (string)" in errors[0].msg, errors[0].msg


@pytest.mark.django_db
@VERSIONED
def test_a_type_that_registers_no_input_schema_falls_back_to_its_schema(served):  # noqa: F811
    registered = documents.documents_for("v2", POST)
    assert registered.input_schema is not None
    nested = {
        "type": "object",
        "properties": {
            "meta": {
                "type": "object",
                "properties": {"rbac_context": {"type": "string"}},
            }
        },
    }
    try:
        # v2 registers only a schema (no input_schema), rbac_context moved.
        documents.register_documents("v2", POST, slug=registered.slug, schema=nested)
        errors = check_rbac_context_versions(None)
        assert [e.id for e in errors] == ["scrud_django.E018"], errors
        assert "'v2': meta.rbac_context (string)" in errors[0].msg, errors[0].msg
    finally:
        documents.register_documents(
            "v2",
            POST,
            slug=registered.slug,
            schema=registered.schema,
            context=registered.context,
            input_schema=registered.input_schema,
        )


@contextlib.contextmanager
def _v2_registers(**documents_):
    """v2 of the post registers `documents_` (its other documents kept)
    for the block."""
    registered = documents.documents_for("v2", POST)
    original = {
        "schema": registered.schema,
        "context": registered.context,
        "input_schema": registered.input_schema,
    }
    try:
        documents.register_documents(
            "v2", POST, slug=registered.slug, **{**original, **documents_}
        )
        yield
    finally:
        documents.register_documents("v2", POST, slug=registered.slug, **original)


def _plain(rbac_context):
    return {
        "type": "object",
        "properties": {"rbac_context": rbac_context, "extra": True, "no": False},
    }


@pytest.mark.django_db
@VERSIONED
def test_a_boolean_subschema_does_not_crash_the_check(served):  # noqa: F811
    with _v2_registers(input_schema=_plain({"type": "string"})):
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_a_boolean_subschema_under_a_nested_property_does_not_crash(served):  # noqa: F811
    nested = {
        "type": "object",
        "properties": {
            "rbac_context": {"type": "string"},
            "meta": {"allOf": [True, {"properties": {"x": False}}]},
        },
    }
    with _v2_registers(input_schema=nested):
        assert check_rbac_context_versions(None) == []


def _raises():
    raise RuntimeError("no table yet")


@pytest.mark.django_db
@VERSIONED
def test_a_raising_document_callable_is_an_error_not_an_exception(served):  # noqa: F811
    with _v2_registers(input_schema=_raises):
        errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    assert POST in errors[0].msg and "'v2'" in errors[0].msg, errors[0].msg
    assert "no table yet" in errors[0].msg, errors[0].msg


@pytest.mark.django_db
@VERSIONED
def test_a_model_class_as_input_schema_is_an_error(served):  # noqa: F811
    from .versioned import PostInV2

    with _v2_registers(input_schema=PostInV2):
        errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    assert "'v2'" in errors[0].msg and "PostInV2" in errors[0].msg, errors[0].msg


@pytest.mark.django_db
@VERSIONED
def test_an_unresolvable_ref_is_reported(served):  # noqa: F811
    broken = {
        "type": "object",
        "properties": {"meta": {"$ref": "#/$defs/Missing"}},
    }
    with _v2_registers(input_schema=broken):
        errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    assert "#/$defs/Missing" in errors[0].msg, errors[0].msg


@pytest.mark.django_db
@VERSIONED
def test_only_the_type_differing_at_the_same_path_is_e018(served):  # noqa: F811
    with _v2_registers(input_schema=_plain({"type": "integer"})):
        errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    assert "rbac_context (integer)" in errors[0].msg, errors[0].msg


@pytest.mark.django_db
@VERSIONED
def test_the_two_nullable_forms_are_not_reported(served):  # noqa: F811
    listed = _plain({"type": ["string", "null"]})
    reordered = _plain({"type": ["null", "string"]})
    anyof = _plain({"anyOf": [{"type": "string"}, {"type": "null"}]})
    with _v2_registers(input_schema=listed):
        v1 = documents.documents_for("v1", POST)
        documents.register_documents(
            "v1",
            POST,
            slug=v1.slug,
            schema=v1.schema,
            context=v1.context,
            input_schema=anyof,
        )
        try:
            assert check_rbac_context_versions(None) == []
            with _v2_registers(input_schema=reordered):
                assert check_rbac_context_versions(None) == []
        finally:
            documents.register_documents(
                "v1",
                POST,
                slug=v1.slug,
                schema=v1.schema,
                context=v1.context,
                input_schema=v1.input_schema,
            )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "malformed",
    [
        {"type": "object", "properties": ["rbac_context"]},
        {"type": "object", "properties": {"a": {"anyOf": True}}},
        {"type": "object", "properties": {"a": {"allOf": 3, "oneOf": None}}},
        {"type": "object", "properties": {"a": {"anyOf": [1, "x", True]}}},
        {"type": "object", "properties": {"rbac_context": {"anyOf": True}}},
    ],
)
def test_a_malformed_schema_never_crashes_the_check(served, malformed):  # noqa: F811
    with _v2_registers(input_schema=malformed):
        errors = check_rbac_context_versions(None)
    assert all(e.id == "scrud_django.E018" for e in errors), errors


@pytest.mark.django_db
@VERSIONED
def test_the_backstop_turns_an_unexpected_exception_into_e018(served, monkeypatch):  # noqa: F811
    from scrud_django import checks as module

    def boom(schema, *args, **kwargs):
        raise KeyError("odd")

    monkeypatch.setattr(module, "_property_types", boom)
    errors = check_rbac_context_versions(None)
    assert {e.id for e in errors} == {"scrud_django.E018"}, errors
    assert "KeyError" in errors[0].msg, errors[0].msg


@pytest.mark.django_db
@VERSIONED
def test_a_broken_ref_has_a_hint_of_its_own(served):  # noqa: F811
    broken = {"type": "object", "properties": {"m": {"$ref": "#/$defs/Missing"}}}
    with _v2_registers(input_schema=broken):
        (error,) = check_rbac_context_versions(None)
    assert "$ref" in error.hint and "database" not in error.hint, error.hint


#: An item of a list the pointer indexes, holding no rbac_context.
LISTED = {"type": "object", "properties": {"note": {"type": "string"}}}


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "ref, root",
    [
        ("#/allOf/0", {"allOf": [LISTED]}),
        ("#/prefixItems/0", {"prefixItems": [LISTED]}),
        ("#/$defs/Meta/anyOf/1", {"$defs": {"Meta": {"anyOf": [True, LISTED]}}}),
    ],
    ids=["allOf", "prefixItems", "nested"],
)
def test_a_ref_into_a_list_is_followed(served, ref, root):  # noqa: F811
    schema = {**_plain({"type": "string"}), **root}
    schema["properties"]["meta"] = {"$ref": ref}
    with _v2_registers(input_schema=schema):
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_an_rbac_context_behind_a_ref_into_a_list_is_found(served):  # noqa: F811
    # v2's rbac_context is only behind the $ref into the list: read there,
    # at meta.rbac_context, not where v1 has it.
    moved = {
        "type": "object",
        "properties": {"meta": {"$ref": "#/allOf/1"}},
        "allOf": [True, {"properties": {"rbac_context": {"type": "string"}}}],
    }
    with _v2_registers(input_schema=moved):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "meta.rbac_context (string)" in error.msg, error.msg
    assert "resolves to nothing" not in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "ref", ["#/allOf/1", "#/allOf/-1", "#/allOf/01", "#/allOf/x", "#/allOf/-"]
)
def test_a_ref_past_or_beside_a_lists_items_is_reported(served, ref):  # noqa: F811
    broken = {
        "type": "object",
        "properties": {"rbac_context": {"type": "string"}, "meta": {"$ref": ref}},
        "allOf": [LISTED],
    }
    with _v2_registers(input_schema=broken):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert repr(ref) in error.msg and "resolves to nothing" in error.msg, error.msg
