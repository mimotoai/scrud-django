"""ActionPolicy validation and recipient expressions (#63)."""

import copy
import json
import logging

import pytest
from django.conf import settings
from django.test import override_settings

from scrud_django.exceptions import ActionPolicyInvalidError
from scrud_django.models import Resource
from scrud_django.outbox.policies import (
    ACTION_POLICY_SLUG,
    ACTION_POLICY_TYPE_URI,
    compile_to,
    outbox_type_specs,
    prepare_action_policy_write,
    recipients_of,
    stored_action_policies,
)

from .factories import ResourceFactory, ResourceTypeFactory

SPEC_TO = (
    "trigger.state in content.assignees ? content.assignees[trigger.state] "
    ": content.assignees['*']"
)
ASSIGNEES = {"assignees": {"filling": "u1", "*": "u2"}}
TYPE_URI = "http://example.com/Item"


def test_recipients_of_string():
    assert recipients_of("content.who", {"who": "u1"}, {}) == ["u1"]


def test_recipients_of_list_dedupes():
    assert recipients_of("content.who", {"who": ["a", "b", "a"]}, {}) == ["a", "b"]


@pytest.mark.parametrize("expression", ["null", "content.nope['x']", "1", "[1]", "(("])
def test_recipients_of_null_missing_key_and_non_string_give_none(expression, caplog):
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"):
        assert recipients_of(expression, {}, {}) == []
    assert expression in caplog.text


@pytest.mark.parametrize("expression", ["content.nope['x']", "[1]"])
def test_recipients_of_warning_names_its_log_context(expression, caplog):
    """A caller's `log_context` (the sender's ``action run <pk>``) is in
    the WARNING, for an error and for a result that is no recipient; none
    is named without it."""
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"):
        assert recipients_of(expression, {}, {}, log_context="action run 7") == []
        assert recipients_of(expression, {}, {}) == []
    named, unnamed = [r.getMessage() for r in caplog.records]
    assert "action run 7" in named and expression in named
    assert "action run" not in unnamed and expression in unnamed


def test_recipients_of_an_evaluation_error_is_a_result_not_an_exception():
    """cel_expr_python's ``eval`` answers an evaluation error with a value
    of type ``ERROR`` (raising nothing), which `recipients_of` reads as no
    recipient: the premise of letting exceptions propagate."""
    from cel_expr_python import cel

    result = compile_to("content.nope['x']").eval(data={"content": {}, "trigger": {}})
    assert result.type() == cel.Type.ERROR


@pytest.mark.parametrize("error", [RuntimeError, AttributeError, TypeError])
def test_recipients_of_lets_an_exception_propagate(error, monkeypatch):
    """Anything raised evaluating the expression (a bug, an API change of
    cel_expr_python) propagates: it is not an empty recipient list."""
    from scrud_django.outbox import policies

    class Raising:
        def eval(self, data):
            raise error("boom")

    monkeypatch.setattr(policies, "compile_to", lambda expression: Raising())
    with pytest.raises(error, match="boom"):
        recipients_of("content.who", {"who": "u1"}, {})


@pytest.mark.parametrize(
    "state, expected", [("filling", ["u1"]), ("review", ["u2"]), (None, [])]
)
def test_recipients_of_spec_example(state, expected):
    assert recipients_of(SPEC_TO, ASSIGNEES, {"state": state}) == expected


def test_compile_to_refuses_a_syntax_error():
    with pytest.raises(ActionPolicyInvalidError):
        compile_to("((")


def good_policy(**over):
    body = {
        "rbac_context": "acme",
        "resource_type": TYPE_URI,
        "name": "notify",
        "rules": [
            {
                "on": {"enter": "*"},
                "to": SPEC_TO,
                "only_if_may_act": True,
                "kind": "email",
                "config": {"subject": "s", "body": "b"},
            }
        ],
    }
    body.update(over)
    return body


def with_rule(**over):
    rule = copy.deepcopy(good_policy()["rules"][0])
    rule.update(over)
    return good_policy(rules=[rule])


def prepare(body, instance=None, using="default"):
    return prepare_action_policy_write(None, None, body, instance=instance, using=using)


@pytest.fixture
def typed(db):
    return ResourceTypeFactory(type_uri=TYPE_URI)


@pytest.mark.django_db
def test_prepare_accepts_the_spec_example(typed):
    body = good_policy()
    assert prepare(body) is body


@pytest.mark.django_db
def test_prepare_accepts_a_default_context_policy(typed):
    body = good_policy()
    del body["rbac_context"]
    del body["name"]
    prepare(body)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body, fragment",
    [
        (good_policy(rbac_context=["a"]), "rbac_context"),
        (good_policy(resource_type=5), "resource_type"),
        (good_policy(resource_type="http://example.com/Nope"), "resource_type"),
        (good_policy(name=""), "name"),
        (good_policy(name=3), "name"),
        (good_policy(rules=[]), "rules"),
        (good_policy(rules="x"), "rules"),
        (good_policy(rules=["x"]), "rules[0]"),
        (with_rule(on={"enter": "a", "transition": "b"}), "rules[0].on"),
        (with_rule(on={}), "rules[0].on"),
        (with_rule(on="x"), "rules[0].on"),
        (with_rule(on={"enter": 1}), "rules[0].on"),
        (with_rule(on={"transition": "__NOPE__"}), "rules[0].on"),
        (with_rule(on={"transition": "__INITIALIZE__"}), None),
        (with_rule(on={"transition": "*"}), "rules[0].on"),
        (with_rule(on={"enterr": "x"}), "rules[0].on.enterr"),
        (with_rule(on={"enter": "x", "also": 1}), "rules[0].on.also"),
        (with_rule(only_if_may_acts=True), "rules[0].only_if_may_acts"),
        (with_rule(note="x"), "rules[0].note"),
        (with_rule(to=1), "rules[0].to"),
        (with_rule(to="(("), "rules[0].to"),
        (with_rule(only_if_may_act="yes"), "rules[0].only_if_may_act"),
        (with_rule(kind="sms"), "rules[0].kind"),
        (with_rule(kind=1), "rules[0].kind"),
        (with_rule(config={"subject": "s"}), "rules[0].config"),
        (with_rule(config="x"), "rules[0].config"),
    ],
)
def test_prepare_refuses(typed, body, fragment):
    if fragment is None:
        prepare(body)
        return
    with pytest.raises(ActionPolicyInvalidError) as caught:
        prepare(body)
    assert fragment in str(caught.value.detail)


@pytest.mark.django_db
def test_a_transition_named_star_is_refused_with_its_reason(typed):
    """``"*"`` means any state for ``enter`` only: a transition rule
    naming ``"*"`` would never fire, so it is refused, saying so."""
    with pytest.raises(ActionPolicyInvalidError) as caught:
        prepare(with_rule(on={"transition": "*"}))
    assert "enter" in str(caught.value.detail)
    prepare(with_rule(on={"enter": "*"}))


@pytest.mark.django_db
def test_an_unknown_rule_key_is_refused_whatever_else_is_right(typed):
    """A misspelt key (``only_if_may_acts``) would silently drop the
    restriction it meant: refused, naming it, the rule otherwise valid."""
    rule = good_policy()["rules"][0]
    rule["only_if_may_acts"] = rule.pop("only_if_may_act")
    with pytest.raises(ActionPolicyInvalidError) as caught:
        prepare(good_policy(rules=[rule]))
    assert str(caught.value.detail).startswith("rules[0].only_if_may_acts: ")


@pytest.mark.parametrize(
    "rule, refused",
    [
        ({}, False),
        ({"only_if_may_acts": True}, True),
        ({"on": {"enter": "x", "transition": "y"}}, False),
        ({"on": {"enterr": "x"}}, True),
    ],
)
def test_the_schema_refuses_unknown_rule_and_on_keys(rule, refused):
    """The served JSON Schema (draft-04) refuses a key a rule or its
    ``on`` does not have, as the write hook does (which runs even where
    the schema is not asked)."""
    import fastjsonschema

    from scrud_django.registration import _static_document

    schema = json.loads(_static_document("ActionPolicy-schema.json"))
    assert schema["$schema"] == "http://json-schema.org/draft-04/schema"
    validate = fastjsonschema.compile(schema)
    body = with_rule(**rule)
    if refused:
        with pytest.raises(fastjsonschema.JsonSchemaValueException):
            validate(body)
    else:
        validate(body)


@pytest.mark.django_db
def test_prepare_refuses_a_second_rule_by_index(typed):
    rules = [good_policy()["rules"][0], good_policy()["rules"][0]]
    rules[1]["to"] = "(("
    with pytest.raises(ActionPolicyInvalidError) as caught:
        prepare(good_policy(rules=rules))
    assert "rules[1].to" in str(caught.value.detail)


@pytest.mark.django_db
def test_prepare_refuses_an_own_model_iri(typed, monkeypatch):
    from scrud_django.core import transitions

    monkeypatch.setattr(
        transitions, "governed_type_iris", lambda: frozenset({TYPE_URI})
    )
    with pytest.raises(ActionPolicyInvalidError) as caught:
        prepare(good_policy())
    assert "resource_type" in str(caught.value.detail)


@pytest.mark.django_db
def test_prepare_refuses_resource_type_change_on_update(typed):
    ResourceTypeFactory(type_uri="http://example.com/Other")
    instance = Resource(content=good_policy())
    with pytest.raises(ActionPolicyInvalidError) as caught:
        prepare(good_policy(resource_type="http://example.com/Other"), instance)
    assert "resource_type" in str(caught.value.detail)
    prepare(good_policy(name="renamed"), instance)


def test_outbox_type_specs_lists_the_policy_type():
    (spec,) = outbox_type_specs()
    assert spec.resource_type_uri == ACTION_POLICY_TYPE_URI
    assert spec.slug == ACTION_POLICY_SLUG


def test_outbox_type_specs_empty_without_the_app():
    apps = [a for a in settings.INSTALLED_APPS if a != "scrud_django.outbox"]
    with override_settings(INSTALLED_APPS=apps):
        assert outbox_type_specs() == []


def action_policy_type():
    """The ``ActionPolicy`` type's row: the one the session registered
    (`tests.conftest._register_types`), else a new one. A second row for the
    IRI would not be the one `stored_action_policies` reads."""
    from scrud_django.models import ResourceType

    found = ResourceType.objects.filter(type_uri=ACTION_POLICY_TYPE_URI).first()
    return found or ResourceTypeFactory(type_uri=ACTION_POLICY_TYPE_URI)


@pytest.mark.django_db
def test_stored_action_policies_filters_by_type_and_context(typed):
    assert stored_action_policies(TYPE_URI, [""], "default") == []
    policy_type = action_policy_type()
    made = [
        ResourceFactory(resource_type=policy_type, content=content)
        for content in (
            good_policy(),
            good_policy(rbac_context=""),
            good_policy(resource_type="http://example.com/Other"),
            {k: v for k, v in good_policy().items() if k != "rbac_context"},
            good_policy(rbac_context="elsewhere"),
        )
    ]
    found = stored_action_policies(TYPE_URI, ["acme", ""], "default")
    assert [r.pk for r in found] == [made[0].pk, made[1].pk, made[3].pk]


@pytest.mark.django_db
def test_stored_action_policies_skips_a_non_string_context(typed, caplog):
    policy_type = action_policy_type()
    bad = ResourceFactory(
        resource_type=policy_type, content=good_policy(rbac_context=["a", "b"])
    )
    good = ResourceFactory(resource_type=policy_type, content=good_policy())
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"):
        found = stored_action_policies(TYPE_URI, ["acme", ""], "default")
    assert [r.pk for r in found] == [good.pk]
    assert str(bad.pk) in caplog.text


@pytest.mark.django_db
def test_the_action_policy_type_is_registered_for_the_session():
    """``django_db_setup`` (`tests.conftest._register_types`) stores the
    ``ActionPolicy`` type and its documents for the session, so the first
    request of a test stores none (no ``scrud_post_save`` it did not send)."""
    from scrud_django.models import ResourceType

    row = ResourceType.objects.get(type_uri=ACTION_POLICY_TYPE_URI)
    assert row.schema is not None
    assert row.context is not None
