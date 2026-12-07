"""``scrud_django.W012``: a code-claimed type IRI under a stored family."""

import pytest

import scrud_django.ninja
from scrud_django import checks as scrud_checks
from scrud_django import families as public
from scrud_django import registration

from .factories import user_with
from .fixtures import isolate_code_families, isolate_representations  # noqa: F401
from .front_ends import api_url
from .steps import PlainClient

PREFIX = "https://fam-w12.test/types/"
CLAIMED = PREFIX + "claimed"
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)
    isolate_representations(monkeypatch)


def stored_family(front_end, prefix=PREFIX):
    grants = {
        method: [public.TYPE_FAMILY_TYPE_URI]
        for method in ("http.GET", "http.POST", "http.PUT", "http.DELETE")
    }
    client = PlainClient()
    client.force_login(user_with((grants, "")))
    response = client.post(
        api_url(front_end, "type-families-list"), dict(prefix=prefix), format="json"
    )
    assert response.status_code == 201, response.content


def claim(type_uri, label):
    spec = registration.json_resource_type_spec(
        type_uri, label, schema_func=lambda: SCHEMA
    )
    scrud_django.ninja.api(types=[spec], urls_namespace=f"w12-{label}", ui_types=False)


def w012():
    found = scrud_checks.check_code_claims_under_families(None, databases=["default"])
    assert {warning.id for warning in found} <= {"scrud_django.W012"}, found
    return found


@pytest.mark.django_db
def test_a_code_claimed_iri_under_a_stored_family_warns_naming_both(front_end):
    stored_family(front_end)
    claim(CLAIMED, "claimed")
    (warning,) = w012()
    assert warning.id == "scrud_django.W012"
    assert CLAIMED in warning.msg
    assert PREFIX in warning.msg


@pytest.mark.django_db
def test_no_warning_without_a_stored_family_over_the_claim(front_end):
    claim(CLAIMED, "claimed")
    assert w012() == []
    stored_family(front_end, "https://fam-w12-other.test/")
    assert w012() == []


@pytest.mark.django_db
def test_no_warning_for_a_family_with_no_code_claim_under_it(front_end):
    stored_family(front_end)
    assert w012() == []


@pytest.mark.django_db
def test_a_database_not_asked_about_is_not_checked(front_end):
    stored_family(front_end)
    claim(CLAIMED, "claimed")
    assert scrud_checks.check_code_claims_under_families(None) == []
