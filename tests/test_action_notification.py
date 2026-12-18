"""The checklist app's notification, end to end (#63, spec
``2026-12-12-action-policies-design``): an ``ActionPolicy`` stored through
the API emails the assignee of the state a checklist enters, once, when
``manage.py scrud_outbox_send`` runs, and nobody once the checklist has
moved on.

A family type with the flow ``filling --submit--> awaiting``, then
``awaiting --approve--> approved`` or ``awaiting --reopen--> filling``,
stored in "org"; the filler F holds the README's Participant grants (and
may create), the assignee A of ``awaiting`` may ``approve`` or ``reopen``
out of it. The policy's ``to`` names the assignee of the state entered (else
``assignees['*']``) and leaves out the writer (``trigger.actor``). Each test
runs on both front ends."""

import json
from http import HTTPStatus
from io import StringIO

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import override_settings
from safetydance_django.test import *  # noqa: F403, F401

from scrud_django import families as public
from scrud_django.outbox.models import ActionDelivery, ActionRun
from scrud_django.outbox.policies import ACTION_POLICY_TYPE_URI

from .fixtures import *  # noqa: F401, F403
from .fixtures import (
    ACTION_PREFIX,
    ASSIGNEE_ACTS,
    CHECKLIST,
    flow_type,
    iri_of,
    isolate_code_families,
    user_with,
)
from .front_ends import api_url, serve_ninja
from .steps import *  # noqa: F403, F401

BASE_URL = "https://checklists.example"

FLOW = {
    "initial_states": {"filling": 'state == "filling"'},
    "states": {
        "awaiting": 'state == "awaiting"',
        "approved": 'state == "approved"',
    },
    "transitions": {
        "submit": {"from": "filling", "to": "awaiting"},
        "approve": {"from": "awaiting", "to": "approved"},
        "reopen": {"from": "awaiting", "to": "filling"},
    },
}

#: The assignee of the state entered, else of ``"*"``, unless they made the
#: write.
TO = (
    "[trigger.state in content.assignees"
    " ? content.assignees[trigger.state] : content.assignees['*']]"
    ".filter(r, r != trigger.actor)"
)

SUBJECT = "{{ resource.title }} is waiting for you"
BODY = "It is now in {{ trigger.state }}: {{ href }}"


def moves(*transitions):
    """A ``scrud_workflow`` grant of `transitions`, to the assignee of the
    stored state."""
    return {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": list(transitions),
            "when": ASSIGNEE_ACTS,
        }
    }


def filler():
    """May create checklists, and change or submit them while assigned."""
    return user_with(
        (
            {
                "http.GET": [CHECKLIST],
                "http.POST": {
                    CHECKLIST: {
                        "condition": {
                            "operator": "scrud_workflow",
                            "authorized_transitions": ["__INITIALIZE__"],
                        }
                    }
                },
                "http.PUT": {CHECKLIST: moves("__SAME_STATE__", "submit")},
            },
            "org",
        )
    )


def approver():
    """May approve or reopen a checklist awaiting them."""
    return user_with(
        (
            {
                "http.GET": [CHECKLIST],
                "http.PUT": {CHECKLIST: moves("approve", "reopen")},
            },
            "org",
        )
    )


def policy_admin():
    return user_with(
        (
            {
                "http.GET": [ACTION_POLICY_TYPE_URI],
                "http.POST": [ACTION_POLICY_TYPE_URI],
            },
            "org",
        )
    )


@pytest.fixture(autouse=True)
def checklists(monkeypatch, front_end):
    """The action family served by `front_end`'s URLconf, the checklist
    type with `FLOW` in "org", and the outbox's ``BASE_URL``. The
    ``ActionPolicy`` type's row is registered in the test's transaction
    (`serve_ninja`): an earlier test may have rolled back the one the DRF
    URLconf stored when imported."""
    serve_ninja()
    isolate_code_families(monkeypatch)
    public.type_family(ACTION_PREFIX)
    with override_settings(SCRUD_OUTBOX={"BASE_URL": BASE_URL}):
        yield flow_type(flow=FLOW)


def post_json(url, content):
    When.http.post(url, data=json.dumps(content), content_type="application/json")
    Then.http.status_code_is(HTTPStatus.CREATED)
    return Http.response


def put_json(url, content, etag):
    When.http.put(
        url,
        data=json.dumps(content),
        content_type="application/json",
        HTTP_IF_MATCH=etag,
    )
    Then.http.status_code_is(HTTPStatus.OK)
    return Http.response


def notify_assignees():
    """The spec's policy for the checklist type in "org", with
    ``only_if_may_act``."""
    return {
        "rbac_context": "org",
        "resource_type": CHECKLIST,
        "name": "notify assignees",
        "rules": [
            {
                "on": {"enter": "*"},
                "to": TO,
                "only_if_may_act": True,
                "kind": "email",
                "config": {"subject": SUBJECT, "body": BODY},
            }
        ],
    }


def created(front_end, row, f, a, policy=None):
    """`policy` (`notify_assignees` by default) stored through the API, and
    a checklist F created through the API, filling, then awaiting A: its
    content, detail URL and ETag."""
    Given.http.force_login(policy_admin())
    post_json(
        api_url(front_end, "action-policies-list"),
        notify_assignees() if policy is None else policy,
    )
    content = {
        "rbac_context": "org",
        "title": "Q4 release",
        "state": "filling",
        "assignees": {"filling": iri_of(f), "awaiting": iri_of(a), "*": iri_of(a)},
    }
    Given.http.force_login(f)
    answer = post_json(
        api_url(front_end, "family-list", kwargs={"type_slug": row.slug}), content
    )
    return content, answer["Location"], answer["ETag"]


def submit(content, url, etag):
    """F's submit of the checklist at `url`: its content and ETag."""
    content = dict(content, state="awaiting")
    return content, put_json(url, content, etag)["ETag"]


def send():
    out = StringIO()
    call_command("scrud_outbox_send", "--actions-only", stdout=out)
    return out.getvalue()


@pytest.mark.django_db
@test_context
def test_entering_a_state_emails_its_assignee_once(front_end, checklists):
    """F's create enters ``filling``, whose assignee is F, the writer:
    nobody is emailed. F's submit enters ``awaiting``: A, once."""
    f, a = filler(), approver()
    content, url, etag = created(front_end, checklists, f, a)
    (first,) = ActionRun.objects.all()
    assert first.trigger["state"] == "filling"
    assert first.trigger["actor"] == iri_of(f)

    assert send() == "Sent 1 action run.\n"
    assert mail.outbox == []
    first.refresh_from_db()
    assert first.status == "done"
    assert not ActionDelivery.objects.exists()

    Given.http.force_login(f)
    submit(content, url, etag)
    assert mail.outbox == []
    second = ActionRun.objects.get(status="pending")
    assert second.trigger["state"] == "awaiting"
    assert second.trigger["transition"] == "submit"

    assert send() == "Sent 1 action run.\n"

    (sent,) = mail.outbox
    assert sent.to == [a.email]
    assert sent.subject == "Q4 release is waiting for you"
    pk = url.rstrip("/").rsplit("/", 1)[-1]
    path = api_url(
        front_end, "family-detail", kwargs={"type_slug": checklists.slug, "slug": pk}
    )
    assert sent.body == f"It is now in awaiting: {BASE_URL}{path}"
    second.refresh_from_db()
    assert second.status == "done"
    assert list(
        ActionDelivery.objects.filter(run=second).values_list("user_id", flat=True)
    ) == [str(a.pk)]

    assert send() == "Sent 0 action runs.\n"
    assert len(mail.outbox) == 1


@pytest.mark.django_db
@test_context
def test_no_mail_when_the_instance_moved_on(front_end, checklists):
    """F submits and A approves before the sender runs: the runs for
    ``filling`` and ``awaiting`` are skipped, ``state left``; the run for
    ``approved`` names A (``assignees['*']``), who made the write, so
    nobody."""
    f, a = filler(), approver()
    content, url, etag = created(front_end, checklists, f, a)
    content, etag = submit(content, url, etag)
    Given.http.force_login(a)
    put_json(url, dict(content, state="approved"), etag)

    assert send() == "Sent 3 action runs.\n"

    assert mail.outbox == []
    runs = ActionRun.objects.order_by("pk")
    assert [(r.trigger["state"], r.status, r.reason) for r in runs] == [
        ("filling", "skipped", "state left"),
        ("awaiting", "skipped", "state left"),
        ("approved", "done", ""),
    ]
    assert runs[2].trigger["actor"] == iri_of(a)
    assert not ActionDelivery.objects.exists()


def notify_on_reopen():
    """A transition rule with ``only_if_may_act``: on ``reopen``, email
    the assignees of ``filling`` and ``awaiting``, only those who may move
    the checklist on from where it is now."""
    return {
        "rbac_context": "org",
        "resource_type": CHECKLIST,
        "name": "notify on reopen",
        "rules": [
            {
                "on": {"transition": "reopen"},
                "to": "[content.assignees['filling'], content.assignees['awaiting']]",
                "only_if_may_act": True,
                "kind": "email",
                "config": {
                    "subject": "{{ resource.title }} was reopened",
                    "body": "{{ trigger.transition }} from {{ trigger.prior_state }}",
                },
            }
        ],
    }


@pytest.mark.django_db
@test_context
def test_a_transition_rule_mails_only_who_may_move_it_on(front_end, checklists):
    """F submits, A reopens (a real PUT, ``awaiting`` to ``filling``): the
    ``reopen`` rule names F and A, and with ``only_if_may_act`` only F, who
    may ``submit`` out of ``filling``, is emailed; A, whose moves are out of
    ``awaiting``, is dropped."""
    f, a = filler(), approver()
    content, url, etag = created(front_end, checklists, f, a, notify_on_reopen())
    content, etag = submit(content, url, etag)
    assert not ActionRun.objects.exists()
    Given.http.force_login(a)
    put_json(url, dict(content, state="filling"), etag)
    (run,) = ActionRun.objects.all()
    assert run.trigger["transition"] == "reopen"
    assert run.trigger["state"] == "filling"
    assert run.trigger["actor"] == iri_of(a)

    assert send() == "Sent 1 action run.\n"

    (sent,) = mail.outbox
    assert sent.to == [f.email]
    assert sent.subject == "Q4 release was reopened"
    assert sent.body == "reopen from awaiting"
    run.refresh_from_db()
    assert run.status == "done"
    assert list(
        ActionDelivery.objects.filter(run=run).values_list("user_id", flat=True)
    ) == [str(f.pk)]
