"""Action kinds and the email kind (#63)."""

import pytest
from django.conf import settings
from django.core import mail
from django.template import TemplateDoesNotExist, TemplateSyntaxError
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


@pytest.mark.parametrize(
    "template, tag",
    [
        ('{% include "x.html" %}', "include"),
        ('{% if resource %}{% include "x.html" %}{% endif %}', "include"),
        ('{% extends "base.html" %}{% block b %}x{% endblock %}', "extends"),
        ("{% debug %}", "debug"),
        ("{% for x in resource %}{% debug %}{% endfor %}", "debug"),
    ],
)
@pytest.mark.parametrize("field", ["subject", "body"])
def test_email_refuses_debug_include_and_extends_at_validate(template, tag, field):
    """``{% include %}`` and ``{% extends %}`` always fail to render with
    the email engine (it has no loaders), and ``{% debug %}`` prints the
    whole context: each is refused when the policy is written, wherever it
    is nested."""
    config = {"subject": "s", "body": "b", field: template}
    (reason,) = EmailKind().validate(config)
    assert reason.startswith(f"{field}: ")
    assert f"{{% {tag} %}}" in reason


@pytest.mark.django_db
def test_email_include_and_extends_still_fail_at_render():
    """A config stored before validation refused them still fails to
    render (the engine has no loaders): no file is reached."""
    user = UserFactory(email="a@example.com")
    for body in ('{% include "x.html" %}', '{% extends "base.html" %}'):
        config = {"subject": "s", "body": body}
        with pytest.raises(TemplateDoesNotExist):
            EmailKind().deliver(make_action(user, config))
    assert mail.outbox == []


@pytest.mark.django_db
def test_email_renders_copies_of_resource_and_trigger():
    """Django calls a callable a template looks up, so ``resource.clear``
    would empty the mapping: the kind renders copies, and the action's
    mappings (shared with nothing else) are left as they were."""
    first = UserFactory(email="a@example.com")
    second = UserFactory(email="b@example.com")
    config = {
        "subject": "{{ trigger.to }}{{ trigger.clear }}",
        "body": "{{ resource.title }}{{ resource.clear }}",
    }
    action = make_action(first, config)
    EmailKind().deliver(action)
    EmailKind().deliver(make_action(second, config, resource=action.resource))
    assert [m.body for m in mail.outbox] == ["Buy milkNone", "Buy milkNone"]
    assert [m.subject for m in mail.outbox] == ["doneNone", "doneNone"]
    assert action.resource == {"title": "Buy milk"}
    assert action.trigger == {"to": "done"}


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


class ContactUser:
    """A user model of an app's own: its address in ``contact`` (its
    ``EMAIL_FIELD``), no ``email`` and no ``get_full_name``."""

    EMAIL_FIELD = "contact"

    def __init__(self, username, contact):
        self.username = username
        self.contact = contact

    @classmethod
    def get_email_field_name(cls):
        return cls.EMAIL_FIELD

    def get_username(self):
        return self.username


@pytest.mark.django_db
def test_email_reads_the_models_email_field_and_falls_back_to_the_username():
    """The address is the field the user model's ``EMAIL_FIELD`` names,
    and the name the username where the model has no ``get_full_name``:
    not Django's stock ``User`` alone."""
    assert not hasattr(ContactUser, "email")
    assert not hasattr(ContactUser, "get_full_name")
    user = ContactUser("kim", "kim@example.com")
    config = {"subject": "s", "body": "for {{ recipient.name }}"}
    EmailKind().deliver(make_action(user, config))
    (msg,) = mail.outbox
    assert msg.to == ["kim@example.com"]
    assert msg.body == "for kim"


@pytest.mark.django_db
def test_email_to_an_own_model_without_an_address_raises_no_address():
    with pytest.raises(NoAddress, match="kim"):
        EmailKind().deliver(make_action(ContactUser("kim", "")))
    with pytest.raises(NoAddress):
        EmailKind().deliver(make_action(ContactUser("kim", None)))
    assert mail.outbox == []


@pytest.mark.django_db
def test_email_name_falls_back_to_the_username_when_the_full_name_is_empty():
    user = UserFactory(email="a@example.com", first_name="", last_name="")
    config = {"subject": "s", "body": "{{ recipient.name }}"}
    EmailKind().deliver(make_action(user, config))
    assert mail.outbox[0].body == user.get_username()


@pytest.mark.parametrize(
    "template, name",
    [
        ("{% lorem 9 w %}", "lorem"),
        ("{% lorem %}", "lorem"),
        ("{% if resource %}{% lorem 9999 p %}{% endif %}", "lorem"),
        ('{{ x|ljust:"9" }}', "ljust"),
        ('{{ x|rjust:"9" }}', "rjust"),
        ('{{ x|center:"9" }}', "center"),
        ('{{ x|stringformat:"9s" }}', "stringformat"),
        ('{{ x|floatformat:"9" }}', "floatformat"),
        ('{% for y in resource %}{{ y|upper|ljust:"9" }}{% endfor %}', "ljust"),
        ('{% filter ljust:"9" %}x{% endfilter %}', "ljust"),
        ('{% with z=x|center:"9" %}{{ z }}{% endwith %}', "center"),
        ('{% if x|ljust:"9" %}y{% endif %}', "ljust"),
    ],
)
@pytest.mark.parametrize("field", ["subject", "body"])
def test_email_refuses_unbounded_tags_and_filters_at_validate(template, name, field):
    """``{% lorem %}`` and the width filters render megabytes from a few
    characters: the email engine has none of them, so each is refused
    when the policy is written, in either field, wherever it is nested."""
    config = {"subject": "s", "body": "b", field: template}
    (reason,) = EmailKind().validate(config)
    assert reason.startswith(f"{field}: ")
    assert name in reason


@pytest.mark.parametrize(
    "template",
    ["{% load humanize %}{{ 1|intcomma }}", "{% load cache %}", "{% load static %}"],
)
def test_email_loads_no_library(template):
    """The engine has no ``{% load %}`` libraries: no installed app's tag
    or filter is reachable."""
    (reason,) = EmailKind().validate({"subject": "s", "body": template})
    assert reason.startswith("body: ")


@pytest.mark.django_db
def test_email_keeps_the_bounded_builtins_and_djangos_engine_keeps_its_own():
    """Removing the unbounded ones leaves the other built-ins working, and
    Django's own template engine still has them all."""
    from django.template import engines

    user = UserFactory(email="a@example.com")
    config = {
        "subject": "{{ resource.title|upper|truncatechars:20 }}",
        "body": "{% for w in resource.title.split %}{{ w|lower }} {% endfor %}",
    }
    assert EmailKind().validate(config) == []
    EmailKind().deliver(make_action(user, config))
    assert (mail.outbox[0].subject, mail.outbox[0].body) == ("BUY MILK", "buy milk ")
    stock = engines["django"].from_string('{{ x|ljust:"3" }}|{% lorem 1 w %}')
    assert stock.render({"x": "a"}) == "a  |lorem"


@pytest.mark.django_db
def test_an_unbounded_tag_stored_before_fails_to_render():
    user = UserFactory(email="a@example.com")
    for body in ("{% lorem 99999 p %}", '{{ resource.title|ljust:"99999999" }}'):
        with pytest.raises(TemplateSyntaxError):
            EmailKind().deliver(make_action(user, {"subject": "s", "body": body}))
    assert mail.outbox == []
