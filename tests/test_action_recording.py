"""Recording action runs in a write's transaction (#63)."""

import copy
import logging
from http import HTTPStatus

import pytest
from django.db import transaction
from safetydance_django.test import *  # noqa: F403, F401
from scoped_rbac.iris import user_iri

from scrud_django.core.decisions import ContextDecision, WorkflowDecision
from scrud_django.core.signals import acting_as
from scrud_django.exceptions import DefaultPolicyReference
from scrud_django.models import Resource
from scrud_django.outbox.models import ActionRun
from scrud_django.outbox.policies import ACTION_POLICY_SLUG
from scrud_django.outbox.recording import record_action_runs
from scrud_django.outbox.requests import outbox_request
from scrud_django.registration import ResourceRegistration
from scrud_django.workflow import INITIALIZE, TransitionData

from .fixtures import *  # noqa: F401, F403
from .front_ends import serve_ninja
from .steps import *  # noqa: F403, F401
from .test_outbox import IN_PROGRESS, TODO, put_todo, todo, writer

RULE = {
    "on": {"enter": "*"},
    "to": "content.assignee",
    "kind": "email",
    "config": {"subject": "s", "body": "b"},
}


def policy(context="org", rules=None, **extra):
    serve_ninja()
    content = {
        "rbac_context": context,
        "resource_type": TODO,
        "rules": [copy.deepcopy(RULE)] if rules is None else rules,
    }
    content.update(extra)
    return ResourceRegistration.register(content, ACTION_POLICY_SLUG)


@pytest.mark.django_db
def test_a_create_records_one_run_for_enter_star():
    policy()
    resource = todo(rbac_context="org")
    (run,) = ActionRun.objects.all()
    assert run.type_uri == TODO
    assert run.resource_pk == str(resource.pk)
    assert run.context == "org"
    assert run.trigger["state"] == "not started"
    assert run.trigger["transition"] == "__INITIALIZE__"
    assert run.rule == RULE
    assert run.status == "pending"


@pytest.mark.django_db
@test_context
def test_an_api_put_records_the_transition_and_the_actor(front_end):
    user = writer("org")
    policy(rules=[{**RULE, "on": {"transition": "start"}}])
    resource = todo(rbac_context="org")
    assert not ActionRun.objects.exists()
    Given.http.force_login(user)
    put_todo(front_end, resource, dict(IN_PROGRESS, rbac_context="org"))
    Then.http.status_code_is(HTTPStatus.OK)
    (run,) = ActionRun.objects.all()
    assert run.trigger["transition"] == "start"
    assert run.trigger["state"] == "in progress"
    assert run.trigger["prior_state"] == "not started"
    assert run.trigger["actor"] == user_iri(outbox_request(), user)
    assert run.user_id == str(user.pk)


@pytest.mark.django_db
def test_a_rolled_back_write_records_none():
    policy()
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            todo(rbac_context="org")
            assert ActionRun.objects.count() == 1
            raise RuntimeError("roll back")
    assert not ActionRun.objects.exists()


@pytest.mark.django_db
def test_a_policy_in_another_context_records_none():
    policy("legal")
    todo(rbac_context="org")
    assert not ActionRun.objects.exists()


@pytest.mark.django_db
def test_only_the_policys_context_records():
    policy("legal")
    todo(rbac_context=["org", "legal"])
    (run,) = ActionRun.objects.all()
    assert run.context == "legal"


@pytest.mark.django_db
def test_several_policies_record_each():
    first = policy()
    second = policy(rules=[RULE, {**RULE, "on": {"enter": "not started"}}])
    todo(rbac_context="org")
    runs = ActionRun.objects.order_by("pk")
    assert [r.policy_pk for r in runs] == [
        str(first.pk),
        str(second.pk),
        str(second.pk),
    ]


@pytest.mark.django_db
def test_the_rule_is_a_snapshot():
    stored = policy()
    todo(rbac_context="org")
    content = copy.deepcopy(stored.content)
    content["rules"][0]["config"]["subject"] = "changed"
    ResourceRegistration.update(content, ACTION_POLICY_SLUG, str(stored.pk))
    (run,) = ActionRun.objects.all()
    assert run.rule == RULE


@pytest.mark.django_db
def test_a_type_without_policies_records_none():
    todo(rbac_context="org")
    assert not ActionRun.objects.exists()


@pytest.mark.django_db
def test_an_own_model_write_makes_no_query(django_assert_num_queries):
    with django_assert_num_queries(0):
        record_action_runs(sender=ActionRun, instance=None, using="default")
        record_action_runs(sender=Resource, instance=None, using="default")


@pytest.mark.django_db
def test_a_decision_in_no_context_makes_no_query(django_assert_num_queries):
    """A write whose decision has no context a workflow decided in (a type
    with no workflow, or only the ``None`` context) looks up no action
    policy: no query."""
    resource = todo(rbac_context="org")

    def decision(*contexts):
        return WorkflowDecision(
            type_iri=TODO,
            stored_pk=None,
            actor=None,
            checked=True,
            prior=None,
            proposed={},
            contexts_after=(None,),
            contexts=tuple(
                ContextDecision(
                    context=context,
                    policy=DefaultPolicyReference(TODO),
                    transition=TransitionData("not started", None, INITIALIZE),
                    error=None,
                    entering=True,
                )
                for context in contexts
            ),
        )

    with django_assert_num_queries(0):
        for found in (decision(), decision(None)):
            record_action_runs(
                sender=Resource,
                instance=resource,
                using="default",
                resource_type_uri=TODO,
                decision=found,
            )


@pytest.mark.django_db
def test_a_failing_actor_hook_records_no_actor_and_the_write_stands(
    caplog, monkeypatch
):
    def broken(request, user):
        raise RuntimeError("no iri")

    monkeypatch.setattr("scrud_django.outbox.recording.user_iri", broken)
    policy()
    resource = todo(rbac_context="org")
    ActionRun.objects.all().delete()
    user = writer("org")
    with (
        acting_as(user),
        caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"),
    ):
        ResourceRegistration.update(
            dict(IN_PROGRESS, rbac_context="org"), "todos", str(resource.pk)
        )
    (run,) = ActionRun.objects.all()
    assert run.trigger["actor"] is None
    assert run.user_id == str(user.pk)
    assert "no iri" in caplog.text
    assert Resource.objects.get(pk=resource.pk).content["status"] == "in progress"


@pytest.mark.django_db(databases=["default", "other"])
def test_a_run_is_written_on_the_writes_database(monkeypatch):
    stored = policy()
    resource = todo(rbac_context="org")
    ActionRun.objects.all().delete()
    monkeypatch.setattr(
        "scrud_django.outbox.recording.stored_action_policies",
        lambda type_uri, contexts, using: [stored],
    )
    decision = WorkflowDecision(
        type_iri=TODO,
        stored_pk=None,
        actor=None,
        checked=True,
        prior=None,
        proposed={},
        contexts_after=("org",),
        contexts=(
            ContextDecision(
                context="org",
                policy=DefaultPolicyReference(TODO),
                transition=TransitionData("not started", None, INITIALIZE),
                error=None,
                entering=True,
            ),
        ),
    )
    record_action_runs(
        sender=Resource,
        instance=resource,
        using="other",
        resource_type_uri=TODO,
        decision=decision,
    )
    assert ActionRun.objects.using("other").count() == 1
    assert not ActionRun.objects.using("default").exists()


@pytest.mark.django_db
def test_malformed_stored_rules_are_skipped_with_a_warning(caplog):
    stored = policy()
    content = copy.deepcopy(stored.content)
    content["rules"] = [
        "junk",
        {**RULE, "on": {"enter": ["a"]}},
        {**RULE, "on": 5},
        RULE,
    ]
    Resource.objects.filter(pk=stored.pk).update(content=content)
    bad_lists = policy()
    Resource.objects.filter(pk=bad_lists.pk).update(
        content={**bad_lists.content, "rules": {"a": 1}}
    )
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"):
        todo(rbac_context="org")
    (run,) = ActionRun.objects.all()
    assert run.policy_pk == str(stored.pk)
    for index in (0, 1, 2):
        assert f"policy {stored.pk} rule {index} is skipped" in caplog.text
    assert f"policy {bad_lists.pk} is skipped" in caplog.text


@pytest.mark.django_db
def test_a_stored_rule_with_an_unknown_key_still_records(caplog):
    """A rule stored before validation refused unknown keys (or past the
    API) still records its runs, its unknown key copied as stored and
    ignored: skipping it would silently drop the notifications it sends
    today. Nothing is logged for it."""
    rule = {**RULE, "only_if_may_acts": True}
    stored = policy(rules=[rule])
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow_actions"):
        todo(rbac_context="org")
    (run,) = ActionRun.objects.all()
    assert run.policy_pk == str(stored.pk)
    assert run.rule == rule
    assert "skipped" not in caplog.text
