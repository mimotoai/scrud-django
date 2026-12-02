"""A grant's condition reads the same fields whichever API version carries
the request (`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/``):
``rbac_context`` is at the same path, with the same type, in every
version's input, while the other fields differ (``title``/``headline``).
One grant conditioned on it answers alike through both. A version whose
input schema moves it is ``scrud_django.E018``."""

import contextlib
import enum

import pytest
from django.core import checks
from django.db.migrations.exceptions import NodeNotFoundError
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import InterfaceError, OperationalError, ProgrammingError
from pydantic import BaseModel, TypeAdapter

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
def _registers(label, **documents_):
    """The version `label` of the post registers `documents_` (its other
    documents kept) for the block."""
    registered = documents.documents_for(label, POST)
    original = {
        "schema": registered.schema,
        "context": registered.context,
        "input_schema": registered.input_schema,
    }
    try:
        documents.register_documents(
            label, POST, slug=registered.slug, **{**original, **documents_}
        )
        yield
    finally:
        documents.register_documents(label, POST, slug=registered.slug, **original)


def _v2_registers(**documents_):
    """v2 of the post registers `documents_` for the block."""
    return _registers("v2", **documents_)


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
    # As a callable querying a database not migrated yet raises (migrate
    # runs the checks first).
    raise OperationalError("no such table: posts_schema")


@pytest.fixture
def unmigrated(monkeypatch):
    """The default database as ``migrate`` finds it before its first run:
    reachable, no migration applied (its migration table read as empty)."""
    monkeypatch.setattr(MigrationRecorder, "applied_migrations", lambda self: {})


@pytest.fixture
def unreachable(monkeypatch):
    """The default database unreachable when the checks read its migration
    table."""

    def refused(self):
        raise OperationalError("could not connect to server: Connection refused")

    monkeypatch.setattr(MigrationRecorder, "applied_migrations", refused)


@pytest.mark.django_db
@VERSIONED
def test_a_raising_document_callable_is_a_warning_not_an_error(served, unmigrated):  # noqa: F811
    with _v2_registers(input_schema=_raises):
        messages = check_rbac_context_versions(None)
        ran = checks.run_checks(tags=[checks.Tags.urls])
    assert [m.id for m in messages] == ["scrud_django.W011"], messages
    (warning,) = messages
    assert warning.level == checks.WARNING and not warning.is_serious(), warning
    assert POST in warning.msg and "'v2'" in warning.msg, warning.msg
    assert "OperationalError" in warning.msg, warning.msg
    assert "no such table: posts_schema" in warning.msg, warning.msg
    assert "E018" in warning.hint, warning.hint
    assert warning.obj == POST, warning
    assert "'default'" in warning.msg and "migrations not applied" in warning.msg, (
        warning.msg
    )
    ids = {m.id for m in ran}
    assert "scrud_django.W011" in ids and "scrud_django.E018" not in ids, ran


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("database", ["unmigrated", "unreachable"])
@pytest.mark.parametrize(
    "error",
    [
        ProgrammingError('relation "posts_schema" does not exist'),
        # Beside DatabaseError under django.db.Error, not beneath it: a
        # closed or unusable connection.
        InterfaceError("connection already closed"),
    ],
    ids=["ProgrammingError", "InterfaceError"],
)
def test_any_database_error_from_a_document_callable_is_w011(  # noqa: F811
    served, request, database, error
):
    request.getfixturevalue(database)

    def failing():
        raise error

    with _v2_registers(input_schema=failing):
        messages = check_rbac_context_versions(None)
    assert [m.id for m in messages] == ["scrud_django.W011"], messages
    assert f"{type(error).__name__}: {error}" in messages[0].msg, messages[0].msg
    reason = "cannot be reached" if database == "unreachable" else "not applied"
    assert reason in messages[0].msg, messages[0].msg


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "failing",
    [
        # A lasting SQL bug: the table is there, the column never will be.
        lambda: _query("SELECT nosuchcolumn FROM scrud_django_resourcetype"),
        lambda: _raise(InterfaceError("connection already closed")),
    ],
    ids=["missing-column", "InterfaceError"],
)
def test_a_database_error_on_a_reachable_migrated_database_is_e018(  # noqa: F811
    served, failing
):
    """On a database that is reachable and has every migration applied, a
    document callable's database error is no table ``migrate`` has yet to
    create: an Error, so the version is not left out of E018's comparison
    unnoticed."""
    with _v2_registers(input_schema=failing):
        messages = check_rbac_context_versions(None)
        ran = checks.run_checks(tags=[checks.Tags.urls])
    assert [m.id for m in messages] == ["scrud_django.E018"], messages
    (error,) = messages
    assert error.is_serious(), error
    assert POST in error.msg and "'v2'" in error.msg, error.msg
    assert "database error" in error.msg, error.msg
    assert "reachable and has every migration applied" in error.msg, error.msg
    assert "Fix the callable's query" in error.hint, error.hint
    ids = {m.id for m in ran}
    assert "scrud_django.E018" in ids and "scrud_django.W011" not in ids, ran


@pytest.mark.django_db
@VERSIONED
def test_a_database_error_whose_database_state_cannot_be_told_is_e018(  # noqa: F811
    served, monkeypatch
):
    """Whether the database is migrated cannot be told (a broken migration
    graph, which ``migrate`` cannot run with either): fail closed, an E018
    naming why."""

    def broken(self, *args, **kwargs):
        raise NodeNotFoundError("Migration x dependencies reference y", ("x", "y"))

    monkeypatch.setattr(MigrationLoader, "build_graph", broken)
    with _v2_registers(input_schema=_raises):
        messages = check_rbac_context_versions(None)
    assert [m.id for m in messages] == ["scrud_django.E018"], messages
    assert "could not be told" in messages[0].msg, messages[0].msg
    assert "NodeNotFoundError" in messages[0].msg, messages[0].msg


def _query(sql):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(sql)
    return {}


def _raise(error):
    raise error


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "error",
    [TypeError("bad arguments"), KeyError("title"), AttributeError("no attr")],
    ids=["TypeError", "KeyError", "AttributeError"],
)
def test_a_document_callable_raising_another_error_is_e018(served, error):  # noqa: F811
    # A broken callable, not a database not migrated yet: E018 must not
    # leave the version out of its comparison silently.
    def broken():
        raise error

    with _v2_registers(input_schema=broken):
        messages = check_rbac_context_versions(None)
    assert [m.id for m in messages] == ["scrud_django.E018"], messages
    (message,) = messages
    assert message.is_serious(), message
    assert POST in message.msg and "'v2'" in message.msg, message.msg
    assert f"calling it raised {type(error).__name__}: {error}" in message.msg, (
        message.msg
    )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "produced, reason",
    [(lambda: ["a"], "it is a list"), (lambda: "{", "parsing it raised")],
    ids=["not-an-object", "not-json"],
)
def test_a_malformed_schema_a_callable_produced_stays_e018(served, produced, reason):  # noqa: F811
    with _v2_registers(input_schema=produced):
        errors = check_rbac_context_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E018"], errors
    assert reason in errors[0].msg, errors[0].msg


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
        {"type": "object", "properties": {"rbac_context": True}},
    ],
)
def test_a_malformed_schema_never_crashes_the_check(served, malformed):  # noqa: F811
    with _v2_registers(input_schema=malformed):
        errors = check_rbac_context_versions(None)
    assert all(e.id == "scrud_django.E018" for e in errors), errors
    # Read by the guards, not by the backstop: nothing raised.
    for error in errors:
        assert "raised" not in error.msg, error.msg
        assert "cannot be read" not in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
def test_a_boolean_rbac_context_is_a_type_of_its_own(served):  # noqa: F811
    with _v2_registers(input_schema=_plain(True)):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'v2': rbac_context ([])" in error.msg, error.msg
    assert "raised" not in error.msg, error.msg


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


# Real pydantic models, as an own-model router's input schema is
# generated: a self-referencing model is a $ref to its $defs entry, an
# Enum field a $ref to the Enum's, an optional one (X | None) an anyOf.


class Team(enum.StrEnum):
    a = "team-a"
    b = "team-b"


class Level(enum.IntEnum):
    one = 1
    two = 2


class PlainIn(BaseModel):
    rbac_context: str


class NodeIn(BaseModel):
    rbac_context: str
    children: list["NodeIn"] = []


class MetaIn(BaseModel):
    rbac_context: str


class MovedNodeIn(BaseModel):
    meta: MetaIn
    children: list["MovedNodeIn"] = []


class TeamIn(BaseModel):
    rbac_context: Team


class LevelIn(BaseModel):
    rbac_context: Level


class OptionalTeamIn(BaseModel):
    rbac_context: Team | None = None


class OptionalStrIn(BaseModel):
    rbac_context: str | None = None


@contextlib.contextmanager
def _input_schemas(v1, v2):
    """v1 and v2 of the post take the input schemas `v1` and `v2`."""
    with _registers("v1", input_schema=v1), _registers("v2", input_schema=v2):
        yield


def _schema(model):
    return model.model_json_schema()


@pytest.mark.django_db
@VERSIONED
def test_a_recursive_model_beside_a_plain_one_is_not_reported(served):  # noqa: F811
    assert "$ref" in _schema(NodeIn) and "properties" not in _schema(NodeIn)
    with _input_schemas(_schema(PlainIn), _schema(NodeIn)):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements == {
            "v1": {"rbac_context": "string"},
            "v2": {"rbac_context": "string"},
        }, placements
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_two_recursive_models_are_compared(served):  # noqa: F811
    with _input_schemas(_schema(NodeIn), _schema(NodeIn)):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements["v1"] == placements["v2"] == {"rbac_context": "string"}
        assert check_rbac_context_versions(None) == []
    with _input_schemas(_schema(NodeIn), _schema(MovedNodeIn)):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'v1': rbac_context (string)" in error.msg, error.msg
    assert "'v2': meta.rbac_context (string)" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "v1, v2",
    [(PlainIn, TeamIn), (OptionalStrIn, OptionalTeamIn)],
    ids=["str-enum", "optional-enum"],
)
def test_an_enum_reads_as_its_json_type(served, v1, v2):  # noqa: F811
    with _input_schemas(_schema(v1), _schema(v2)):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements["v1"] == placements["v2"], placements
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_an_int_enum_beside_a_str_enum_is_e018(served):  # noqa: F811
    with _input_schemas(_schema(TeamIn), _schema(LevelIn)):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'v1': rbac_context (string)" in error.msg, error.msg
    assert "'v2': rbac_context (integer)" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
def test_an_optional_enum_beside_a_plain_enum_is_e018(served):  # noqa: F811
    with _input_schemas(_schema(TeamIn), _schema(OptionalTeamIn)):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'v2': rbac_context (['null', 'string'])" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "rbac_context, reported",
    [
        ({"enum": ["team-a", "team-b"]}, None),
        ({"const": "team-a"}, None),
        ({"enum": [1, 2]}, "integer"),
        ({"enum": ["team-a", None]}, "['null', 'string']"),
    ],
    ids=["str-values", "str-const", "int-values", "nullable-values"],
)
def test_an_enum_without_a_type_reads_its_values(served, rbac_context, reported):  # noqa: F811
    with _v2_registers(input_schema=_plain(rbac_context)):
        errors = check_rbac_context_versions(None)
    if reported is None:
        assert errors == [], errors
    else:
        (error,) = errors
        assert error.id == "scrud_django.E018", error
        assert f"'v2': rbac_context ({reported})" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
def test_a_percent_encoded_ref_resolves(served):  # noqa: F811
    # RFC 6901 section 6: a pointer in a URI fragment is percent-encoded.
    encoded = {
        "$ref": "#/$defs/Post%20In",
        "$defs": {
            "Post In": {"properties": {"rbac_context": {"$ref": "#/$defs/T%25m"}}},
            "T%m": {"type": "string", "enum": ["team-a"]},
        },
    }
    with _v2_registers(input_schema=encoded):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements["v2"] == {"rbac_context": "string"}, placements
        assert check_rbac_context_versions(None) == []


class EitherMetaIn(BaseModel):
    meta: TeamIn | LevelIn


class LevelMetaIn(BaseModel):
    meta: LevelIn


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "v1, v2, path",
    [
        (TypeAdapter(TeamIn | LevelIn).json_schema(), _schema(LevelIn), "rbac_context"),
        (_schema(EitherMetaIn), _schema(LevelMetaIn), "meta.rbac_context"),
    ],
    ids=["root", "nested"],
)
def test_one_path_reached_with_two_types_keeps_both(served, v1, v2, path):  # noqa: F811
    # A union of two models (a body either can be) reaches rbac_context
    # twice, a string and an integer: v2's integer alone is another input.
    with _input_schemas(v1, v2):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements == {
            "v1": {path: "['integer', 'string']"},
            "v2": {path: "integer"},
        }, placements
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert f"'v1': {path} (['integer', 'string'])" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "nothing",
    [
        {"enum": []},
        {"type": []},
        {"allOf": [{"type": "string"}, {"type": "integer"}]},
    ],
    ids=["empty-enum", "empty-type", "contradictory-allOf"],
)
def test_admitting_anything_and_admitting_nothing_differ(served, nothing):  # noqa: F811
    with _input_schemas(_plain({}), _plain(nothing)):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'v1': rbac_context ([])" in error.msg, error.msg
    assert "'v2': rbac_context (nothing)" in error.msg, error.msg


class SelfNodeIn(BaseModel):
    rbac_context: str
    child: "SelfNodeIn | None" = None


@pytest.mark.django_db
@VERSIONED
def test_a_directly_self_referencing_model_is_walked_once(served):  # noqa: F811
    # child is an anyOf of a $ref to the model itself: the walk follows it
    # once and stops (without the cycle guard it recurses without end).
    with _input_schemas(_schema(SelfNodeIn), _schema(SelfNodeIn)):
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_a_cyclic_ref_in_rbac_context_is_not_an_error(served):  # noqa: F811
    cyclic = {
        "$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}},
        "type": "object",
        "properties": {"rbac_context": {"$ref": "#/$defs/A"}},
    }
    with _input_schemas(cyclic, cyclic):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements["v1"] == placements["v2"] == {"rbac_context": "[]"}
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "nothing",
    [
        False,
        {"anyOf": [False, False]},
        {"oneOf": [False]},
        {"allOf": [False, {"type": "string"}]},
        {"$ref": "#/$defs/Never"},
    ],
    ids=["false", "anyOf-false", "oneOf-false", "allOf-false-string", "ref-false"],
)
def test_a_false_schema_admits_nothing(served, nothing):  # noqa: F811
    schema = {**_plain(nothing), "$defs": {"Never": False}}
    with _input_schemas(_plain({"type": "string"}), schema):
        placements = rbac_context_placements({"v1", "v2"})[POST]
        assert placements["v2"] == {"rbac_context": "nothing"}, placements
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'v2': rbac_context (nothing)" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
def test_a_false_option_beside_a_true_one_admits_what_the_other_does(served):  # noqa: F811
    with _input_schemas(
        _plain({"type": "string"}), _plain({"anyOf": [False, {"type": "string"}]})
    ):
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_a_pointer_decodes_tilde_one_to_a_tilde_and_a_slash_separately(served):  # noqa: F811
    # "~01" is "~1" (the tilde unescaped last), not "/".
    defs = {"a~1b": {"type": "string"}, "a/b": {"type": "integer"}}
    schema = {"$defs": defs, **_plain({"$ref": "#/$defs/a~01b"})}
    with _input_schemas(_plain({"type": "string"}), schema):
        assert check_rbac_context_versions(None) == []
    schema = {"$defs": defs, **_plain({"$ref": "#/$defs/a~1b"})}
    with _input_schemas(_plain({"type": "string"}), schema):
        (error,) = check_rbac_context_versions(None)
    assert "'v2': rbac_context (integer)" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
def test_an_enum_of_both_booleans_reads_as_boolean(served):  # noqa: F811
    with _input_schemas(_plain({"type": "boolean"}), _plain({"enum": [True, False]})):
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_an_allof_that_is_not_a_list_is_ignored(served):  # noqa: F811
    with _input_schemas(
        _plain({"type": "string"}), _plain({"type": "string", "allOf": 3})
    ):
        assert check_rbac_context_versions(None) == []
    with _input_schemas(_plain({}), _plain({"allOf": 3})):
        assert check_rbac_context_versions(None) == []


@pytest.mark.django_db
@VERSIONED
def test_a_ref_to_a_zero_padded_index_is_unreadable(served):  # noqa: F811
    schema = {
        "allOf": [{"type": "string"}],
        **_plain({"$ref": "#/allOf/00"}),
    }
    with _input_schemas(_plain({"type": "string"}), schema):
        (error,) = check_rbac_context_versions(None)
    assert error.id == "scrud_django.E018", error
    assert "'#/allOf/00'" in error.msg and "resolves to nothing" in error.msg, error.msg


@pytest.mark.django_db
@VERSIONED
def test_a_database_error_in_a_document_callable_leaves_the_connection_usable(  # noqa: F811
    served, unmigrated
):
    # On PostgreSQL a failed statement aborts the surrounding transaction
    # (this test's) unless the call is under a savepoint.
    from django.db import connection

    def broken_query():
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM no_such_table")

    with _v2_registers(input_schema=broken_query):
        messages = check_rbac_context_versions(None)
        assert [m.id for m in messages] == ["scrud_django.W011"], messages
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)


@pytest.mark.django_db
@VERSIONED
def test_another_error_inside_an_atomic_block_is_still_e018(served):  # noqa: F811
    from django.db import connection

    seen = []
    before = []

    def broken():
        seen.append(connection.in_atomic_block)
        # The savepoint is taken: one more than before the check began.
        before.append(len(connection.savepoint_ids))
        raise TypeError("bad arguments")

    outside = len(connection.savepoint_ids)
    with _v2_registers(input_schema=broken):
        messages = check_rbac_context_versions(None)
    assert seen and all(seen), seen
    assert before and all(count > outside for count in before), (before, outside)
    assert [m.id for m in messages] == ["scrud_django.E018"], messages


@pytest.mark.django_db(transaction=True)
@VERSIONED
def test_a_callable_outside_an_atomic_block_is_not_wrapped(served, monkeypatch):  # noqa: F811
    # A transactional test runs in autocommit: in_atomic_block is False.
    from django.db import connection

    from scrud_django import checks as scrud_checks

    assert not connection.in_atomic_block

    def refuse(*args, **kwargs):
        raise AssertionError("atomic() called outside an atomic block")

    monkeypatch.setattr(scrud_checks.transaction, "atomic", refuse)
    seen = []

    def plain():
        seen.append(connection.in_atomic_block)
        return {"type": "object", "properties": {"rbac_context": {"type": "string"}}}

    with _v2_registers(input_schema=plain):
        assert check_rbac_context_versions(None) == []
    assert seen and not any(seen), seen
