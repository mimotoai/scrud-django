"""Action kinds and the email kind (#63)."""

import pytest
from django.conf import settings
from django.core import mail
from django.template import TemplateDoesNotExist
from django.test import override_settings

from scrud_django.outbox.kinds import (
    Action,
    EmailKind,
    NoAddress,
    action_kinds,
    kind_named,
)

from . import action_kinds as recording
from .factories import UserFactory


def make_action(user, config=None, **over):
    fields = dict(
        recipient=user,
        recipient_iri="http://testserver/users/1",
        resource={"title": "Buy milk"},
        href="http://testserver/items/1",
        type_uri="http://example.com/Item",
        resource_pk="1",
        trigger={"to": "done"},
        config=config or {"subject": "x", "body": "y"},
        run=None,
    )
    fields.update(over)
    return Action(**fields)


def test_default_kinds_has_email():
    assert isinstance(kind_named("email"), EmailKind)
    assert kind_named("sms") is None


def test_email_validate_accepts_subject_and_body():
    assert EmailKind().validate({"subject": "s", "body": "b"}) == []


@pytest.mark.parametrize(
    "config, field",
    [
        ({"subject": "s"}, "body"),
        ({"subject": 1, "body": "x"}, "subject"),
        ({"subject": "s", "body": "b", "to": "a@b.c"}, "to"),
        ({"subject": "s", "body": "{% if %}"}, "body"),
        ("nope", "subject"),
    ],
)
def test_email_validate_reasons(config, field):
    reasons = EmailKind().validate(config)
    assert reasons
    assert any(field in r for r in reasons)


@pytest.mark.django_db
def test_email_delivers_rendered_mail():
    user = UserFactory(email="a@example.com", first_name="Ann", last_name="Lee")
    config = {
        "subject": "{{ resource.title }}\n waiting",
        "body": "{{ href }} for {{ recipient.name }}",
    }
    EmailKind().deliver(make_action(user, config))
    assert len(mail.outbox) == 1
    msg = mail.outbox[0]
    assert msg.to == ["a@example.com"]
    assert msg.from_email == settings.DEFAULT_FROM_EMAIL
    assert msg.subject == "Buy milk waiting"
    assert "http://testserver/items/1" in msg.body
    assert "Ann Lee" in msg.body


@pytest.mark.django_db
def test_email_missing_variable_renders_empty():
    user = UserFactory(email="a@example.com")
    config = {"subject": "s", "body": "{{ resource.missing }}!"}
    EmailKind().deliver(make_action(user, config))
    assert mail.outbox[0].body == "!"


@pytest.mark.django_db
def test_email_include_is_refused_at_render():
    user = UserFactory(email="a@example.com")
    config = {"subject": "s", "body": '{% include "x.html" %}'}
    with pytest.raises(TemplateDoesNotExist):
        EmailKind().deliver(make_action(user, config))


@pytest.mark.django_db
def test_email_without_address_raises_no_address():
    user = UserFactory(email="")
    with pytest.raises(NoAddress):
        EmailKind().deliver(make_action(user))
    assert issubclass(NoAddress, ValueError)
    assert mail.outbox == []


@pytest.mark.django_db
def test_action_kinds_follows_override_settings():
    recording.reset()
    with override_settings(SCRUD_OUTBOX={"ACTION_KINDS": {"rec": recording.PATH}}):
        assert set(action_kinds()) == {"rec"}
        assert isinstance(kind_named("rec"), recording.RecordingKind)
        assert kind_named("email") is None
    assert set(action_kinds()) == {"email"}
