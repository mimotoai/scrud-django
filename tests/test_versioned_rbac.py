"""A grant's condition reads the same fields whichever API version carries
the request (`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/``):
``rbac_context`` is at the same path, with the same type, in every
version's input, while the other fields differ (``title``/``headline``).
One grant conditioned on it answers alike through both. A version whose
input schema moves it is ``scrud_django.E018``."""

import pytest
from django.core import checks

from scrud_django.checks import (
    check_rbac_context_versions,
    rbac_context_placements,
)
from scrud_django.core import documents

from .fixtures import assign_role
from .test_versioned_workflow import BASES, FIELDS, VERSIONED, _body, served  # noqa: F401
from .versioned import POST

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
