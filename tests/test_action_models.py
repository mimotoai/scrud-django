"""Action policies' foundation (#63): the ``SCRUD_OUTBOX`` action settings,
`ActionRun` and `ActionDelivery`, and the sender's request."""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.test import override_settings
from safetydance_django.test import *  # noqa: F403, F401

from scrud_django.exceptions import ActionPolicyInvalidError
from scrud_django.outbox import conf
from scrud_django.outbox.models import ActionDelivery, ActionRun
from scrud_django.outbox.requests import outbox_request

from .steps import *  # noqa: F403, F401


def test_settings_defaults():
    with override_settings(SCRUD_OUTBOX={}):
        assert conf.action_kind_paths() == {
            "email": "scrud_django.outbox.kinds.EmailKind"
        }
        assert conf.max_attempts() == 5
        assert conf.lease_seconds() == 300
        assert conf.base_url() is None
        assert conf.api_version() is None
        assert conf.records_events() is False


def test_records_events():
    with override_settings(SCRUD_OUTBOX={"TYPES": ["a"]}):
        assert conf.records_events() is True
    with override_settings(SCRUD_OUTBOX={"TYPES": "__all__"}):
        assert conf.records_events() is True
    with override_settings(SCRUD_OUTBOX={"TYPES": 5}):
        assert conf.records_events() is False


@pytest.mark.parametrize(
    "bad",
    [
        {"ACTION_MAX_ATTEMPTS": 0},
        {"ACTION_LEASE": "5"},
        {"ACTION_KINDS": ["email"]},
        {"BASE_URL": "localhost"},
        {"API_VERSION": 1},
    ],
)
def test_malformed_settings_raise(bad):
    with override_settings(SCRUD_OUTBOX=bad):
        with pytest.raises(ImproperlyConfigured):
            conf.action_kind_paths()
            conf.max_attempts()
            conf.lease_seconds()
            conf.base_url()
            conf.api_version()


def test_action_policy_invalid_error():
    error = ActionPolicyInvalidError("no")
    assert error.status_code == 400
    assert error.default_code == "action_policy_invalid"
    assert error.title == "Invalid action policy"
    assert error.type == "https://api.openteams.com/http-problem/action-policy-invalid"


@pytest.mark.django_db
def test_a_delivery_is_unique_per_run_and_user():
    run = ActionRun.objects.create(
        type_uri="t://x",
        resource_pk="1",
        context="c",
        policy_pk="2",
        rule={},
        trigger={},
    )
    assert run.status == ActionRun.Status.PENDING
    ActionDelivery.objects.create(run=run, user_id="7")
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            ActionDelivery.objects.create(run=run, user_id="7")
    assert run.deliveries.count() == 1


def test_outbox_request_takes_base_url():
    with override_settings(
        SCRUD_OUTBOX={"BASE_URL": "https://checklists.example:8443"},
        ALLOWED_HOSTS=["other.example"],
    ):
        request = outbox_request()
        assert request.get_host() == "checklists.example:8443"
        assert request.scheme == "https"
        assert request.method == "GET"
        assert isinstance(request.user, AnonymousUser)
        user = object()
        assert outbox_request(user).user is user


def test_outbox_request_without_base_url_has_no_host():
    with override_settings(SCRUD_OUTBOX={}):
        with pytest.raises(ImproperlyConfigured, match="BASE_URL"):
            outbox_request().get_host()
