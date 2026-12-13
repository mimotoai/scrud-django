"""Recording action runs (#63): `record_action_runs`, the receiver of
``scrud_post_save`` that writes one `ActionRun` per rule a write's workflow
decision triggers, in the write's transaction."""

import copy
import logging
from collections.abc import Mapping

from scoped_rbac.iris import user_iri

from scrud_django.core.signals import write_alias
from scrud_django.outbox.models import ActionRun
from scrud_django.outbox.policies import stored_action_policies
from scrud_django.outbox.receivers import user_id
from scrud_django.outbox.requests import outbox_request
from scrud_django.outbox.triggers import triggers_for, valid_on

logger = logging.getLogger("scrud_django.workflow_actions")


def actor_of(user) -> str | None:
    """`user`'s IRI, or ``None`` for no user, an unauthenticated one, or
    when the ``USER_IRI`` hook fails (a warning; never the write's failure)."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    try:
        return user_iri(outbox_request(), user)
    except Exception as exc:  # noqa: BLE001
        logger.warning("The actor's IRI of user %r failed: %s", user_id(user), exc)
        return None


def record_action_runs(sender, **kwargs):
    """Store an `ActionRun` for each rule of each stored ``ActionPolicy``
    that the write's decision triggers, on the write's database. Returns
    before any query unless `sender` is ``Resource`` and the signal carries
    a decision with a context (a type with no workflow decides in none). A
    malformed stored policy or rule is skipped with a warning, and a
    failing ``USER_IRI`` hook records no actor; a database error reading
    the policies or writing a run propagates (so the write rolls back)."""
    from scrud_django.models import Resource

    decision = kwargs.get("decision")
    if sender is not Resource or decision is None:
        return
    using = write_alias(sender, kwargs)
    type_uri = kwargs.get("resource_type_uri") or decision.type_iri
    contexts = [e.context for e in decision.contexts if e.context is not None]
    if not contexts:
        # No context a workflow decided in (a type with no workflow): no rule
        # can fire, so no policy is looked up.
        return
    policies = stored_action_policies(type_uri, contexts, using)
    if not policies:
        return
    instance = kwargs.get("instance")
    pk = kwargs.get("pk", getattr(instance, "pk", None))
    if pk is None:
        logger.warning(
            "No action runs recorded for %r: it has no primary key.", type_uri
        )
        return
    user = kwargs.get("user")
    actor = actor_of(user)
    for policy in policies:
        content = policy.content
        context = content.get("rbac_context", "")
        rules = content.get("rules")
        if not isinstance(rules, list):
            logger.warning(
                "Action policy %s is skipped: its rules are not a list.", policy.pk
            )
            continue
        for index, rule in enumerate(rules):
            if not isinstance(rule, Mapping):
                logger.warning(
                    "Action policy %s rule %d is skipped: it is not an object.",
                    policy.pk,
                    index,
                )
                continue
            on = rule.get("on")
            if not valid_on(on):
                logger.warning(
                    "Action policy %s rule %d is skipped: its 'on' is not one of "
                    '{"transition": name} or {"enter": state}.',
                    policy.pk,
                    index,
                )
                continue
            for entry in decision.contexts:
                if entry.context != context:
                    continue
                for trigger in triggers_for(on, entry, actor):
                    ActionRun.objects.using(using).create(
                        type_uri=type_uri,
                        resource_pk=str(pk),
                        context=context,
                        policy_pk=str(policy.pk),
                        rule=copy.deepcopy(rule),
                        trigger=trigger.as_json(),
                        user_id=user_id(user),
                        api_label=decision.api_label,
                    )
