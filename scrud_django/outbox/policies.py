"""Action policies (#63): the stored ``ActionPolicy`` resource type, its write
hook, and the recipient expressions its rules hold. Imports nothing from
``rest_framework``."""

import logging
from collections.abc import Iterable, Mapping
from functools import lru_cache

from django.apps import apps
from scoped_rbac.cel import InvalidExpression, compile_expression

from scrud_django.exceptions import ActionPolicyInvalidError
from scrud_django.outbox.triggers import valid_on

logger = logging.getLogger("scrud_django.workflow_actions")

ACTION_POLICY_TYPE_URI = "http://api.openteams.com/json-ld/ActionPolicy"
ACTION_POLICY_SLUG = "action-policies"

RESERVED_TRANSITIONS = ("__INITIALIZE__", "__SAME_STATE__", "__OVERRIDE__")


@lru_cache(maxsize=512)
def _compile(expression: str):
    from scrud_django.workflow import CEL_ENVIRONMENT

    return compile_expression(expression, CEL_ENVIRONMENT)


def compile_to(expression: str):
    """The compiled recipient expression (cached by text). Raises
    ``ActionPolicyInvalidError`` for one that does not compile."""
    try:
        return _compile(expression)
    except InvalidExpression as exc:
        raise ActionPolicyInvalidError(str(exc)) from exc


def recipients_of(
    expression: str,
    content: Mapping,
    trigger: Mapping,
    *,
    log_context: str | None = None,
) -> list[str]:
    """The recipient IRIs `expression` gives for `content` and `trigger`: a
    string, or a list of strings, in order, without duplicates. Anything
    else (null, another type) and an evaluation error (a missing key, a
    value CEL cannot take) give ``[]`` and a warning, naming `log_context`
    (the sender's ``"action run <pk>"``) when given, as does an expression
    that does not compile (stored past the API).

    cel_expr_python's ``eval`` reports an evaluation error as its result,
    a value of type ``ERROR``, not as an exception (it raises none for one);
    so only that result and `compile_to`'s ``ActionPolicyInvalidError`` are
    taken as no recipient. Any exception (a bug here, a change in
    cel_expr_python's API) propagates: the sender records a failed attempt
    rather than finishing the run ``done`` having sent to nobody."""
    from cel_expr_python import cel

    where = f" ({log_context})" if log_context else ""
    try:
        compiled = compile_to(expression)
    except ActionPolicyInvalidError as exc:
        logger.warning(
            "Recipient expression %r%s does not compile: %s",
            expression,
            where,
            exc.detail,
        )
        return []
    result = compiled.eval(data={"content": content, "trigger": trigger})
    kind = result.type()
    value = result.value()
    if kind == cel.Type.ERROR:
        logger.warning("Recipient expression %r%s failed: %s", expression, where, value)
        return []
    if kind == cel.Type.STRING:
        found = [value]
    elif kind == cel.Type.LIST:
        found = [item.value() if hasattr(item, "value") else item for item in value]
        if not all(isinstance(item, str) for item in found):
            found = None
    else:
        found = None
    if found is None:
        logger.warning(
            "Recipient expression %r%s gave no recipients (a %s result, not a "
            "string or a list of strings).",
            expression,
            where,
            kind.name(),
        )
        return []
    return list(dict.fromkeys(found))


def _refuse(where: str, why: str):
    raise ActionPolicyInvalidError(f"{where}: {why}")


#: The fields a rule may have (``only_if_may_act`` is optional).
RULE_FIELDS = ("on", "to", "only_if_may_act", "kind", "config")

_ON_SHAPE = 'must be exactly one of {"transition": name} or {"enter": state}.'


def _check_on(where, on):
    """Refuse an `on` that is not of `triggers.valid_on`'s shape (any other
    key included), a transition named ``"*"`` (any, for ``enter`` only),
    and a ``__`` name other than the reserved transitions."""
    if not valid_on(on):
        if isinstance(on, Mapping):
            for key in on:
                if key not in ("transition", "enter"):
                    _refuse(
                        f"{where}.{key}", "is not allowed (only transition or enter)."
                    )
        _refuse(where, _ON_SHAPE)
    ((key, name),) = on.items()
    if key != "transition":
        return
    if name == "*":
        _refuse(
            where,
            '"*" (any) is for {"enter": "*"} only; a transition rule names one '
            "transition.",
        )
    if name.startswith("__") and name not in RESERVED_TRANSITIONS:
        _refuse(where, f"{name!r} is not a transition name.")


def _check_rule(index, rule):
    from scrud_django.outbox.kinds import kind_named

    at = f"rules[{index}]"
    if not isinstance(rule, Mapping):
        _refuse(at, "must be an object.")
    for key in rule:
        if key not in RULE_FIELDS:
            _refuse(
                f"{at}.{key}",
                f"is not a rule field (a rule has {', '.join(RULE_FIELDS)}).",
            )
    _check_on(f"{at}.on", rule.get("on"))
    to = rule.get("to")
    if not isinstance(to, str) or not to:
        _refuse(f"{at}.to", "must be a CEL expression string.")
    try:
        compile_to(to)
    except ActionPolicyInvalidError as exc:
        _refuse(f"{at}.to", str(exc.detail))
    if not isinstance(rule.get("only_if_may_act", False), bool):
        _refuse(f"{at}.only_if_may_act", "must be true or false.")
    name = rule.get("kind")
    kind = kind_named(name) if isinstance(name, str) else None
    if kind is None:
        _refuse(f"{at}.kind", f"{name!r} is not a configured action kind.")
    reasons = kind.validate(rule.get("config"))
    if reasons:
        _refuse(f"{at}.config", "; ".join(reasons))


def prepare_action_policy_write(request, resource_type, body, *, instance, using):
    """The ``TypeOptions.prepare_write`` hook of ``ActionPolicy``: refuse
    (``ActionPolicyInvalidError``, naming the field) a malformed policy.
    Returns `body`."""
    from scrud_django.core.transitions import governed_type_iris
    from scrud_django.models import ResourceType
    from scrud_django.registration import type_db

    context = body.get("rbac_context", "")
    if not isinstance(context, str):
        _refuse("rbac_context", "must be one context, a string.")
    iri = body.get("resource_type")
    if not isinstance(iri, str) or not iri:
        _refuse("resource_type", "must be a type IRI.")
    if (
        iri in governed_type_iris()
        or not ResourceType.objects.using(using or type_db())
        .filter(type_uri=iri)
        .exists()
    ):
        _refuse("resource_type", f"{iri!r} is not a registered resource type.")
    if instance is not None and isinstance(instance.content, Mapping):
        stored = instance.content.get("resource_type")
        if stored != iri:
            _refuse("resource_type", f"cannot change from {stored!r}.")
    name = body.get("name")
    if name is not None and (not isinstance(name, str) or not name):
        _refuse("name", "must be a non-empty string.")
    rules = body.get("rules")
    if not isinstance(rules, list) or not rules:
        _refuse("rules", "must be a non-empty list.")
    for index, rule in enumerate(rules):
        _check_rule(index, rule)
    return body


def stored_action_policies(type_uri: str, contexts: Iterable[str], using: str) -> list:
    """The stored ``ActionPolicy`` resources for `type_uri` whose context is
    among `contexts`, in pk order. The content is filtered in Python (every
    database's JSON querying differs)."""
    from scrud_django.models import Resource, ResourceType

    policy_type = (
        ResourceType.objects.using(using)
        .filter(type_uri=ACTION_POLICY_TYPE_URI)
        .first()
    )
    if policy_type is None:
        return []
    wanted = set(contexts)
    found = []
    for resource in (
        Resource.objects.using(using).filter(resource_type=policy_type).order_by("pk")
    ):
        content = resource.content
        if not isinstance(content, Mapping) or content.get("resource_type") != type_uri:
            continue
        context = content.get("rbac_context", "")
        if not isinstance(context, str):
            logger.warning(
                "Action policy %s is skipped: its rbac_context is not a string.",
                resource.pk,
            )
            continue
        if context in wanted:
            found.append(resource)
    return found


def outbox_type_specs() -> list:
    """The `TypeSpec` of the ``ActionPolicy`` type, ``[]`` while the outbox
    app is not installed. Built afresh on each call."""
    if not apps.is_installed("scrud_django.outbox"):
        return []
    from scrud_django.core.types import TypeOptions
    from scrud_django.registration import _static_document, json_resource_type_spec

    return [
        json_resource_type_spec(
            ACTION_POLICY_TYPE_URI,
            ACTION_POLICY_SLUG,
            revision="1",
            options=TypeOptions(
                prepare_write=prepare_action_policy_write,
                # The core's checks (the type's grants and its hooks) are
                # complete for the type: no extra UI authorization.
                ui_authorization="core",
            ),
            schema_func=lambda: _static_document("ActionPolicy-schema.json"),
            context_func=lambda: _static_document("ActionPolicy-ld.json"),
        )
    ]
