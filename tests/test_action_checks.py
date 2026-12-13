"""The checks of the action settings and of the stored action policies (#63,
spec ``2026-12-12-action-policies-design`` §6): E022, E023, W016 to W019."""

from uuid import uuid4

import pytest
from django.core import checks
from django.test import override_settings
from django.utils.timezone import now

from scrud_django.models import Resource, ResourceType
from scrud_django.outbox.checks import (
    check_action_api_version,
    check_action_settings,
    check_stored_action_policies,
)
from scrud_django.outbox.policies import ACTION_POLICY_TYPE_URI
from scrud_django.registration import store_type, type_db

from .fixtures import CHECKLIST, flow_type, serving_action_family

BASE_URL = "https://outbox.example"


@pytest.mark.parametrize(
    "key, value",
    [
        ("ACTION_KINDS", "email"),
        ("ACTION_KINDS", {"email": 1}),
        ("ACTION_MAX_ATTEMPTS", 0),
        ("ACTION_MAX_ATTEMPTS", "5"),
        ("ACTION_LEASE", -1),
        ("ACTION_LEASE", True),
        ("BASE_URL", "outbox.example"),
        ("BASE_URL", 5),
    ],
)
def test_e022_for_malformed_action_settings(key, value):
    with override_settings(SCRUD_OUTBOX={key: value}):
        (found,) = check_action_settings(None)
    assert found.id == "scrud_django.E022"
    assert key in found.msg


def test_e022_is_one_error_per_malformed_key():
    with override_settings(SCRUD_OUTBOX={"ACTION_LEASE": 0, "BASE_URL": "x"}):
        found = check_action_settings(None)
    assert [f.id for f in found] == ["scrud_django.E022"] * 2


def test_no_e022_for_good_or_absent_settings():
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL, "ACTION_LEASE": 60}):
        assert check_action_settings(None) == []
    with override_settings(SCRUD_OUTBOX={}):
        assert check_action_settings(None) == []


def test_e023_for_an_unrouted_api_version():
    with override_settings(SCRUD_OUTBOX={"API_VERSION": "no-such-version"}):
        (found,) = check_action_api_version(None)
    assert found.id == "scrud_django.E023"
    with override_settings(SCRUD_OUTBOX={}):
        assert check_action_api_version(None) == []


def policy(*, type_uri=CHECKLIST, context="org", kind="email", using=None, **content):
    """A stored ActionPolicy resource (its write hook not run)."""
    if using:  # a second alias holds a bare type row (store_type refuses it)
        row = ResourceType.objects.using(using).create(
            type_uri=ACTION_POLICY_TYPE_URI,
            slug="action-policies",
            schema_uri="https://x.test/s",
            context_uri="https://x.test/c",
            modified_at=now(),
        )
    else:
        row = store_type(
            ACTION_POLICY_TYPE_URI,
            "action-policies",
            1,
            {"type": "object"},
            {"@context": {}},
            using=type_db(),
        )
    return Resource.objects.using(using or type_db()).create(
        resource_type=row,
        content={
            "resource_type": type_uri,
            "rbac_context": context,
            "rules": [
                {
                    "on": {"enter": "awaiting"},
                    "to": "content.assignees[trigger.state]",
                    "kind": kind,
                    "config": {"subject": "s", "body": "b"},
                }
            ],
            **content,
        },
        etag=uuid4().hex,
        modified_at=now(),
    )


def run_check():
    return check_stored_action_policies(None, databases=["default"])


def ids(found):
    return [f.id for f in found]


@pytest.fixture
def family(monkeypatch, db):
    with serving_action_family(monkeypatch):
        flow_type()
        yield


@pytest.mark.django_db
def test_no_warnings_for_a_good_policy(family):
    policy()
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        assert run_check() == []


@pytest.mark.django_db
def test_nothing_without_policies():
    with override_settings(SCRUD_OUTBOX={}):
        assert run_check() == []


@pytest.mark.django_db
def test_w016_unknown_kind(family):
    stored = policy(kind="sms")
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        (found,) = run_check()
    assert found.id == "scrud_django.W016"
    assert isinstance(found, checks.Warning)
    assert str(stored.pk) in found.msg
    assert "'sms'" in found.msg


@pytest.mark.django_db
def test_w017_unregistered_type(family):
    stored = policy(type_uri="https://elsewhere.test/Gone")
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        (found,) = run_check()
    assert found.id == "scrud_django.W017"
    assert str(stored.pk) in found.msg


@pytest.mark.django_db
def test_w018_no_workflow_in_context(family):
    stored = policy(context="elsewhere")
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        (found,) = run_check()
    assert found.id == "scrud_django.W018"
    assert str(stored.pk) in found.msg


@pytest.mark.django_db
def test_w019_no_base_url_once(family):
    policy()
    policy()
    with override_settings(SCRUD_OUTBOX={}):
        found = run_check()
    assert ids(found) == ["scrud_django.W019"]


@pytest.mark.django_db
def test_w016_for_a_non_string_kind(family):
    policy(kind=["x"])
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        (found,) = run_check()
    assert found.id == "scrud_django.W016"


@pytest.mark.django_db(databases=["default", "other"])
def test_w018_is_asked_of_the_write_database_only(family):
    first = policy(context="elsewhere")
    policy(context="elsewhere", using="other")
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        found = check_stored_action_policies(None, databases=["default", "other"])
    w018 = [f for f in found if f.id == "scrud_django.W018"]
    assert len(w018) == 1
    assert str(first.pk) in w018[0].msg


@pytest.mark.django_db
def test_a_database_error_in_the_lookup_is_w007(family, monkeypatch):
    from django.db.utils import OperationalError

    policy()

    def broken(resource_type, contexts):
        raise OperationalError("no such table")

    monkeypatch.setattr("scrud_django.workflow.workflow_policies_for", broken)
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        (found,) = run_check()
    assert found.id == "scrud_django.W007"
