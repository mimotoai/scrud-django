"""Sending recorded action runs (#63, spec
``2026-12-12-action-policies-design`` §4): `send_actions` claims runs under
a lease (`claim_runs`), then works each outside that transaction
(`work_run`): skipped when it no longer applies, delivered once per
recipient (an ``ActionDelivery`` row each, committed with its delivery),
retried when a kind or a lookup fails, failed at
``ACTION_MAX_ATTEMPTS``. Every status update checks the lease is still the
sender's.

The family types, flows, grants and runs are `tests.fixtures`' action
helpers; `tests.action_kinds.RecordingKind` is the kind ``recording``."""

import json
import logging
import threading
from datetime import timedelta

import pytest
from django.core import mail
from django.db import connection, transaction
from django.test import override_settings
from django.utils.timezone import now
from scoped_rbac import iris

from scrud_django.models import Resource
from scrud_django.outbox import send_actions
from scrud_django.outbox.models import ActionDelivery, ActionRun
from scrud_django.outbox.sending import claim_runs, work_run
from scrud_django.registration import workflow_policy_resource_type

from . import action_kinds as recording
from .factories import UserFactory
from .fixtures import (
    CHECKLIST,
    FLOW,
    OVERLAPPING,
    OVERLAPPING_FLOW,
    OVERLAPPING_SLUG,
    TWO_WRITERS,
    flow_type,
    iri_of,
    participant,
    run_together,
    serving_action_family,
    store,
)
from .fixtures import run_for as recorded_run
from .front_ends import api_url

BASE_URL = "https://outbox.example"
KINDS = {"email": "scrud_django.outbox.kinds.EmailKind", "recording": recording.PATH}
LOGGER = "scrud_django.workflow_actions"


def outbox_settings(**extra):
    """``SCRUD_OUTBOX`` with the kinds ``email`` and ``recording`` and
    ``BASE_URL`` (unless `extra` sets it to ``None``), and `extra`."""
    found = {"ACTION_KINDS": KINDS, "BASE_URL": BASE_URL, **extra}
    return override_settings(
        SCRUD_OUTBOX={k: v for k, v in found.items() if v is not None}
    )


@pytest.fixture(autouse=True)
def served(monkeypatch):
    """The action family served, the outbox's settings, and the recording
    kind's record emptied before and after."""
    recording.reset()
    with serving_action_family(monkeypatch), outbox_settings():
        yield
    recording.reset()


def run_for(resource, **rule):
    """A recorded run of `resource` sent by the ``recording`` kind (unless
    `rule` names another)."""
    return recorded_run(resource, **{"kind": "recording", **rule})


def to_all(*users):
    """A ``to`` naming each of `users` by IRI, in order."""
    return json.dumps([iri_of(user) for user in users])


def delivered():
    """``(run pk, user pk)`` of each delivery the recording kind made."""
    return [(run.pk, user.pk) for run, user in recording.DELIVERED]


def deliveries(run):
    return sorted(
        ActionDelivery.objects.filter(run=run).values_list("user_id", flat=True)
    )


def two_assignees():
    """A checklist in "filling" and two participants it is sent to."""
    first, second = participant(CHECKLIST), participant(CHECKLIST)
    return store(flow_type()), first, second


# Delivered, skipped, counted


@pytest.mark.django_db
def test_a_run_is_delivered_and_done():
    row = flow_type()
    me = participant(CHECKLIST)
    resource = store(row, assignees={"filling": iri_of(me)})
    run = run_for(
        resource, kind="email", config={"subject": "Your turn", "body": "{{ href }}"}
    )
    assert send_actions() == 1
    (sent,) = mail.outbox
    assert sent.to == [me.email]
    assert sent.subject == "Your turn"
    path = api_url(
        "ninja", "family-detail", kwargs={"type_slug": row.slug, "slug": resource.pk}
    )
    assert sent.body == BASE_URL + path
    run.refresh_from_db()
    assert run.status == ActionRun.Status.DONE
    assert run.finished_at is not None
    # Its work counted its one attempt.
    assert run.attempts == 1
    assert run.last_error == ""
    # Finished, it keeps neither claim nor lease.
    assert run.claim == ""
    assert run.claimed_until is None
    assert deliveries(run) == [str(me.pk)]


@pytest.mark.django_db
def test_send_actions_returns_finished_count():
    """Done and skipped runs count; a run that failed an attempt and is
    pending again does not; `batch` bounds the runs claimed."""
    resource, first, second = two_assignees()
    done = run_for(resource, to=to_all(first))
    skipped = run_for(store(resource.resource_type, state="awaiting"))
    retried = run_for(resource, to=to_all(second))
    recording.RAISE_FOR.add(second.username)
    assert send_actions() == 2
    assert {r.pk: r.status for r in ActionRun.objects.all()} == {
        done.pk: "done",
        skipped.pk: "skipped",
        retried.pk: "pending",
    }
    recording.RAISE_FOR.clear()
    later = run_for(resource, to=to_all(first))
    assert send_actions(batch=1) == 1
    assert ActionRun.objects.get(pk=later.pk).status == "pending"
    assert send_actions(batch=1) == 1
    assert send_actions() == 0
    with pytest.raises(ValueError):
        send_actions(batch=0)


@pytest.mark.django_db
def test_skipped_runs_record_their_reason():
    me = participant(CHECKLIST)
    row = flow_type()
    gone = store(row, assignees={"filling": iri_of(me)})
    deleted = run_for(gone)
    gone.delete()
    moved_on = store(row, state="awaiting", assignees={"filling": iri_of(me)})
    left = run_for(moved_on, state="filling")
    assert send_actions() == 2
    for run, reason in ((deleted, "deleted"), (left, "state left")):
        run.refresh_from_db()
        assert run.status == ActionRun.Status.SKIPPED
        assert run.reason == reason
        assert run.finished_at is not None
        assert run.attempts == 1  # counted when its work started
        assert run.claim == ""
    assert delivered() == []
    assert not ActionDelivery.objects.exists()


@pytest.mark.django_db
def test_empty_email_is_dropped_and_the_run_done(caplog):
    """A recipient without an email address is dropped (logged at INFO),
    not a failure: their delivery row is rolled back, the others get
    theirs, and the run is done."""
    resource, silent, addressed = two_assignees()
    silent.email = ""
    silent.save()
    run = run_for(resource, kind="email", to=to_all(silent, addressed))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert send_actions() == 1
    assert [m.to for m in mail.outbox] == [[addressed.email]]
    run.refresh_from_db()
    assert run.status == ActionRun.Status.DONE
    assert run.attempts == 1  # counted when its work started, not by the drop
    assert deliveries(run) == [str(addressed.pk)]
    assert any(
        r.levelno == logging.INFO
        and f"run {run.pk}" in r.getMessage()
        and silent.username in r.getMessage()
        for r in caplog.records
    ), caplog.text


# Retries


@pytest.mark.django_db
def test_a_kind_failing_on_the_second_recipient_keeps_the_first_delivered():
    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    recording.RAISE_FOR.add(second.username)
    assert send_actions() == 0
    run.refresh_from_db()
    assert run.status == ActionRun.Status.PENDING
    assert run.attempts == 1
    assert f"refused for {second.username}" in run.last_error
    assert run.claim == ""
    assert run.claimed_until is None
    assert run.finished_at is None
    assert delivered() == [(run.pk, first.pk)]
    assert deliveries(run) == [str(first.pk)]

    recording.RAISE_FOR.clear()
    assert send_actions() == 1
    assert delivered() == [(run.pk, first.pk), (run.pk, second.pk)]
    run.refresh_from_db()
    assert run.status == ActionRun.Status.DONE
    assert run.attempts == 2  # each attempt's work counts one
    assert deliveries(run) == sorted([str(first.pk), str(second.pk)])


@pytest.mark.django_db
def test_a_kind_failing_on_the_first_recipient_still_sends_the_second():
    """One recipient's failure is theirs: the later recipient is still
    delivered, and the run is pending again with the first named in its
    ``last_error``."""
    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    recording.RAISE_FOR.add(first.username)
    assert send_actions() == 0
    assert delivered() == [(run.pk, second.pk)]
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert run.last_error.startswith(f"{iri_of(first)}: ")
    assert f"refused for {first.username}" in run.last_error
    assert second.username not in run.last_error
    assert deliveries(run) == [str(second.pk)]


@pytest.mark.django_db
def test_one_recipients_resolution_failing_still_sends_the_others(monkeypatch, caplog):
    """``USER_FROM_IRI`` raising for the first recipient: logged at WARNING
    with its traceback and recorded as that recipient's error (a failed
    attempt, retried), while the second is delivered; the retry sends to
    the first alone once the hook answers."""
    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    default = iris.user_from_iri
    broken = {iri_of(first)}

    def user_from_iri(request, iri):
        if iri in broken:
            raise RuntimeError("the directory is down")
        return default(request, iri)

    monkeypatch.setattr(iris, "user_from_iri", user_from_iri)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert send_actions() == 0
    assert delivered() == [(run.pk, second.pk)]
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert run.last_error == f"{iri_of(first)}: the directory is down"
    (warning,) = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "could not decide" in r.getMessage()
    ]
    assert f"run {run.pk}" in warning.getMessage()
    assert iri_of(first) in warning.getMessage()
    assert warning.exc_info is not None

    broken.clear()
    assert send_actions() == 1
    assert delivered() == [(run.pk, second.pk), (run.pk, first.pk)]
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("done", 2)


@pytest.mark.django_db
def test_a_configuration_error_resolving_one_recipient_fails_the_run(monkeypatch):
    """An ``ImproperlyConfigured`` while deciding a recipient is no one
    recipient's: the whole attempt fails, nobody delivered."""
    from django.core.exceptions import ImproperlyConfigured

    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    default = iris.user_from_iri

    def user_from_iri(request, iri):
        if iri == iri_of(first):
            raise ImproperlyConfigured("USER_FROM_IRI is misconfigured")
        return default(request, iri)

    monkeypatch.setattr(iris, "user_from_iri", user_from_iri)
    assert send_actions() == 0
    assert delivered() == []
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert run.last_error == "USER_FROM_IRI is misconfigured"


@pytest.mark.django_db
def test_another_integrity_error_on_the_delivery_row_is_a_failure(monkeypatch):
    """An ``IntegrityError`` inserting a recipient's ``ActionDelivery`` row
    when no row for them is there (not the unique row of another sender) is
    not read as delivered: their failure, the kind not called; the next
    recipient is still delivered."""
    from django.db import IntegrityError

    from scrud_django.outbox import sending

    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    real = sending._insert_delivery

    def insert(run_pk, user_id, using):
        if user_id == str(first.pk):
            raise IntegrityError("CHECK constraint failed: something else")
        return real(run_pk, user_id, using)

    monkeypatch.setattr(sending, "_insert_delivery", insert)
    assert send_actions() == 0
    assert delivered() == [(run.pk, second.pk)]
    run.refresh_from_db()
    assert run.status == "pending"
    assert run.last_error == (
        f"{iri_of(first)}: CHECK constraint failed: something else"
    )
    assert deliveries(run) == [str(second.pk)]


@pytest.mark.django_db
def test_a_bug_evaluating_to_is_a_failed_attempt_not_done(monkeypatch, caplog):
    """An exception out of the recipient expression's evaluation (a bug, an
    API change of cel_expr_python), unlike a CEL evaluation error, is not
    read as no recipient: the attempt fails, rather than the run ending
    done with nobody emailed."""
    from scrud_django.outbox import policies

    class Broken:
        def eval(self, data):
            raise AttributeError("'Value' object has no attribute 'type'")

    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    monkeypatch.setattr(policies, "compile_to", lambda expression: Broken())
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert send_actions() == 0
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert "has no attribute 'type'" in run.last_error
    assert "sent nothing" not in caplog.text
    assert delivered() == []


@pytest.mark.parametrize(
    "to", ["null", "content.nobody['x']", '"urn:scoped-rbac:user:999999"']
)
@pytest.mark.django_db
def test_a_run_sent_to_nobody_is_done_with_one_warning(to, caplog):
    """A ``to`` naming nobody (null, an evaluation error), or naming only
    recipients who are dropped: the run is done (no failure: ``last_error``
    stays empty) and one WARNING names the run, saying it sent nothing. A
    run that sent to someone logs none."""
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to)
    sent = run_for(resource, to=to_all(first))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert send_actions() == 2
    run.refresh_from_db()
    assert (run.status, run.last_error) == ("done", "")
    summaries = [
        r.getMessage() for r in caplog.records if "sent nothing" in r.getMessage()
    ]
    assert len(summaries) == 1, summaries
    assert f"Action run {run.pk} " in summaries[0]
    assert "no recipients" in summaries[0]
    assert ActionRun.objects.get(pk=sent.pk).status == "done"
    assert delivered() == [(sent.pk, first.pk)]


@pytest.mark.django_db
def test_attempts_reaching_the_maximum_fail_the_run(caplog):
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    recording.RAISE_FOR.add(first.username)
    with outbox_settings(ACTION_MAX_ATTEMPTS=2):
        assert send_actions() == 0
        run.refresh_from_db()
        assert (run.status, run.attempts) == ("pending", 1)
        with caplog.at_level(logging.ERROR, logger=LOGGER):
            assert send_actions() == 1
        run.refresh_from_db()
        assert (run.status, run.attempts) == ("failed", 2)
        assert run.finished_at is not None
        assert f"refused for {first.username}" in run.last_error
        assert send_actions() == 0
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert error.name == LOGGER
    assert f"run {run.pk}" in error.getMessage()
    assert delivered() == []


@pytest.mark.django_db
def test_unknown_kind_fails_the_run():
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first), kind="carrier-pigeon")
    assert send_actions() == 0
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert "carrier-pigeon" in run.last_error
    with outbox_settings(ACTION_MAX_ATTEMPTS=2):
        assert send_actions() == 1
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("failed", 2)
    assert delivered() == []


@pytest.mark.django_db
def test_a_failing_run_does_not_hold_up_the_next():
    resource, first, second = two_assignees()
    failing = run_for(resource, to=to_all(first))
    next_run = run_for(resource, to=to_all(second))
    recording.RAISE_FOR.add(first.username)
    assert send_actions() == 1
    assert delivered() == [(next_run.pk, second.pk)]
    assert ActionRun.objects.get(pk=failing.pk).status == "pending"
    assert ActionRun.objects.get(pk=next_run.pk).status == "done"


@pytest.mark.django_db
def test_an_unexpected_error_is_a_failed_attempt(monkeypatch):
    """A hook raising while recipients are decided fails that run's
    attempt (recorded in ``last_error``); the next run is still sent."""
    resource, first, second = two_assignees()
    broken = run_for(resource, to=to_all(first))
    fine = run_for(resource, to=to_all(second))
    default = iris.user_from_iri

    def user_from_iri(request, iri):
        if iri == iri_of(first):
            raise RuntimeError("the directory is down")
        return default(request, iri)

    monkeypatch.setattr(iris, "user_from_iri", user_from_iri)
    assert send_actions() == 1
    broken.refresh_from_db()
    assert (broken.status, broken.attempts) == ("pending", 1)
    assert "the directory is down" in broken.last_error
    assert delivered() == [(fine.pk, second.pk)]


# Misconfiguration is a failed attempt (spec §4 step 7)


@pytest.mark.django_db
def test_an_unrouted_api_version_fails_the_attempt():
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    with outbox_settings(API_VERSION="no-such-version"):
        assert send_actions() == 0
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert "no-such-version" in run.last_error
    assert delivered() == []


@pytest.mark.django_db
def test_a_broken_policy_lookup_fails_the_attempt():
    """Two workflow policies for the type in the run's context: the
    lookup's ``ImproperlyConfigured`` is a failed attempt, not a skip."""
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    Resource.objects.create(
        resource_type=workflow_policy_resource_type(),
        content={"resource_type": CHECKLIST, **FLOW, "rbac_context": "org"},
        etag="x",
        modified_at=now(),
    )
    assert send_actions() == 0
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert run.last_error
    assert delivered() == []


@pytest.mark.django_db
def test_a_hook_needing_a_host_without_base_url_fails_the_attempt(monkeypatch):
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    default = iris.user_from_iri

    def user_from_iri(request, iri):
        request.get_host()
        return default(request, iri)

    monkeypatch.setattr(iris, "user_from_iri", user_from_iri)
    with outbox_settings(BASE_URL=None):
        assert send_actions() == 0
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 1)
    assert "BASE_URL" in run.last_error
    assert delivered() == []


# Leases


def lease(run, *, claim="old-sender", seconds):
    """`run` claimed by `claim` until `seconds` from now (in the past when
    negative)."""
    run.status = ActionRun.Status.SENDING
    run.claim = claim
    run.claimed_until = now() + timedelta(seconds=seconds)
    run.save()


@pytest.mark.django_db
def test_an_expired_lease_is_reclaimed_without_resending():
    """A crashed sender's run (its lease expired) after delivering to the
    first recipient: reclaimed, and sent to the second only."""
    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    lease(run, seconds=-1)
    ActionDelivery.objects.create(run=run, user_id=str(first.pk))
    assert send_actions() == 1
    assert delivered() == [(run.pk, second.pk)]
    run.refresh_from_db()
    assert run.status == ActionRun.Status.DONE
    assert deliveries(run) == sorted([str(first.pk), str(second.pk)])


@pytest.mark.django_db
def test_an_already_delivered_recipient_is_not_sent_again(monkeypatch):
    """A delivery row committed by another sender after this one read the
    run's deliveries: its insert's ``IntegrityError`` reads as already
    delivered, and the kind is not called."""
    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    from scrud_django.outbox import sending

    real = sending._delivered_to

    def raced(run, using):
        found = real(run, using)
        ActionDelivery.objects.create(run=run, user_id=str(first.pk))
        return found

    monkeypatch.setattr(sending, "_delivered_to", raced)
    assert send_actions() == 1
    assert delivered() == [(run.pk, second.pk)]
    assert ActionRun.objects.get(pk=run.pk).status == "done"


@pytest.mark.django_db
def test_a_live_lease_is_not_reclaimed():
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    lease(run, seconds=60)
    assert send_actions() == 0
    assert delivered() == []
    run.refresh_from_db()
    assert (run.status, run.claim) == ("sending", "old-sender")


@pytest.mark.django_db
def test_claim_runs_sets_the_lease():
    resource, first, _ = two_assignees()
    runs = [run_for(resource, to=to_all(first)) for _ in range(3)]
    with outbox_settings(ACTION_LEASE=120):
        before = now()
        claimed = claim_runs(2, "default")
    assert [pk for pk, _ in claimed] == [runs[0].pk, runs[1].pk]
    assert len({token for _, token in claimed}) == 2
    for pk, token in claimed:
        run = ActionRun.objects.get(pk=pk)
        assert (run.status, run.claim) == ("sending", token)
        assert before + timedelta(seconds=119) < run.claimed_until
        assert run.claimed_until <= now() + timedelta(seconds=120)
    assert ActionRun.objects.get(pk=runs[2].pk).status == "pending"


@pytest.mark.django_db
def test_a_stale_sender_cannot_change_a_reclaimed_run():
    """`work_run` with a claim another sender has since replaced changes
    nothing and sends nothing."""
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    ((pk, claim),) = claim_runs(10, "default")
    ActionRun.objects.filter(pk=pk).update(claim="newer-sender")
    work_run(pk, claim, "default")
    assert delivered() == []
    run.refresh_from_db()
    # The claim counts no attempt, and the stale sender's work never
    # started (its renewal found the claim replaced): none.
    assert (run.status, run.claim, run.attempts) == ("sending", "newer-sender", 0)
    assert run.finished_at is None


@pytest.mark.django_db
def test_a_lease_lost_mid_run_leaves_the_status_to_its_new_sender(monkeypatch):
    """The lease taken over while this sender delivers: the delivery it
    made stands (its row committed), but its done changes nothing, and its
    failure neither."""
    resource, first, second = two_assignees()
    run = run_for(resource, to=to_all(first, second))
    real = recording.RecordingKind.deliver

    def deliver(self, action):
        ActionRun.objects.filter(pk=action.run.pk).update(claim="newer-sender")
        real(self, action)

    monkeypatch.setattr(recording.RecordingKind, "deliver", deliver)
    ((pk, claim),) = claim_runs(10, "default")
    recording.RAISE_FOR.add(second.username)
    work_run(pk, claim, "default")
    run.refresh_from_db()
    # The one attempt is its work's (started before the lease was lost);
    # its failure added none.
    assert (run.status, run.claim, run.attempts) == ("sending", "newer-sender", 1)
    assert run.last_error == ""
    assert deliveries(run) == [str(first.pk)]


@TWO_WRITERS
@pytest.mark.django_db(transaction=True)
def test_two_senders_take_different_runs():
    """While one sender's claiming transaction holds its runs' rows, a
    second takes the next runs (``SKIP LOCKED``), never the same."""
    runs = [
        ActionRun.objects.create(
            type_uri="urn:sending-test",
            resource_pk=str(i),
            context="org",
            policy_pk="1",
            rule={},
            trigger={},
        )
        for i in range(4)
    ]
    holding = threading.Event()
    released = threading.Event()

    def first():
        with transaction.atomic():
            claimed = claim_runs(2, "default")
            holding.set()
            # Held until the second sender has claimed (or 10 seconds).
            released.wait(10)
        return claimed

    def second():
        holding.wait(10)
        try:
            return claim_runs(2, "default"), not released.is_set()
        finally:
            released.set()

    taken, (other, while_held) = run_together(first, second, delay=0)
    assert [pk for pk, _ in taken] == [runs[0].pk, runs[1].pk]
    assert [pk for pk, _ in other] == [runs[2].pk, runs[3].pk]
    if connection.features.has_select_for_update_skip_locked:
        assert while_held
    claims = dict(ActionRun.objects.values_list("pk", "claim"))
    assert claims == dict(taken + other)


# Recipients and the actor


@pytest.mark.django_db
def test_the_kind_runs_as_the_writes_actor():
    resource, first, _ = two_assignees()
    writer = UserFactory()
    gone = UserFactory()
    by_writer = run_for(resource, to=to_all(first))
    by_writer.user_id = str(writer.pk)
    by_writer.save()
    by_gone = run_for(resource, to=to_all(first))
    by_gone.user_id = str(gone.pk)
    by_gone.save()
    gone.delete()
    run_for(resource, to=to_all(first))
    assert send_actions() == 3
    assert recording.ACTORS == [writer, None, None]


@pytest.mark.django_db
def test_an_enter_rule_asks_for_an_exit_out_of_the_state_entered(monkeypatch):
    """Content ambiguous between ``filling`` and ``awaiting``, entering
    ``awaiting`` (which has no exit), for a user whose only exit is out of
    ``filling``: under ``only_if_may_act`` the rule entering ``awaiting``
    asks for an exit out of ``awaiting`` alone (spec §4 step 5: the state
    entered, for a state trigger) and drops them, while a transition rule
    asks about every state the content is in.

    (`may_act_on` answers no to every exit of content ambiguous in a
    context, whose PUT the policy itself refuses, so the states asked are
    pinned where they are handed to `resolve_recipients`.)"""
    from scrud_django.outbox import sending

    asked = {}
    real = sending.resolve_recipients

    def resolve_recipients(run, resource, states, request, **kwargs):
        asked[run.pk] = states
        return real(run, resource, states, request, **kwargs)

    monkeypatch.setattr(sending, "resolve_recipients", resolve_recipients)
    row = flow_type(OVERLAPPING, OVERLAPPING_SLUG, OVERLAPPING_FLOW)
    me = participant(OVERLAPPING)
    resource = store(
        row, ready=True, assignees={"filling": iri_of(me), "awaiting": iri_of(me)}
    )
    entering = run_for(resource, state="awaiting", only_if_may_act=True)
    moved = run_for(
        resource,
        on={"transition": "submit"},
        state="awaiting",
        only_if_may_act=True,
    )
    assert send_actions() == 2
    assert asked == {
        entering.pk: {"awaiting"},
        moved.pk: {"filling", "awaiting"},
    }
    assert delivered() == []
    assert ActionRun.objects.get(pk=entering.pk).status == "done"
    assert deliveries(entering) == []


# What a recipient is shown: their GET (spec §5)


def _redacted(request, resource_type, obj):
    """``read_view``: the content without its ``secret``, marked."""
    content = {key: value for key, value in obj.content.items() if key != "secret"}
    return {**content, "redacted": True}, f"{obj.etag}r"


def family_options(monkeypatch, **options):
    """The action family's types given the hooks `options`."""
    from scrud_django.core import families
    from scrud_django.core.types import TypeOptions

    from .fixtures import ACTION_PREFIX

    monkeypatch.setitem(families._code_families, ACTION_PREFIX, TypeOptions(**options))


@pytest.mark.django_db
def test_an_email_shows_the_content_as_the_recipient_gets_it(monkeypatch):
    """A type whose ``read_view`` redacts ``secret``: the email renders
    what its recipient's GET answers, never the stored secret (the
    anti-goal: an email showing a recipient content they can't GET)."""
    family_options(monkeypatch, read_view=_redacted)
    me = participant(CHECKLIST)
    resource = store(
        flow_type(), assignees={"filling": iri_of(me)}, title="Q3", secret="hunter2"
    )
    run = run_for(
        resource,
        kind="email",
        config={
            "subject": "{{ resource.title }}",
            "body": "[{{ resource.secret }}] {{ resource.redacted }}",
        },
    )
    assert send_actions() == 1
    (sent,) = mail.outbox
    assert sent.subject == "Q3"
    assert "hunter2" not in sent.body
    assert sent.body == "[] True"
    assert ActionRun.objects.get(pk=run.pk).status == "done"
    assert Resource.objects.get(pk=resource.pk).content["secret"] == "hunter2"


@pytest.mark.django_db
def test_a_type_serving_no_get_sends_no_mail(monkeypatch, caplog):
    """A type whose ``methods`` leave out GET answers its detail GET 405:
    nobody may GET it, so each recipient is dropped (at INFO) and the run
    is done with nothing sent."""
    family_options(monkeypatch, methods={"PUT", "POST"})
    me = participant(CHECKLIST)
    resource = store(flow_type(), assignees={"filling": iri_of(me)})
    run = run_for(resource, kind="email")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert send_actions() == 1
    assert mail.outbox == []
    run.refresh_from_db()
    assert run.status == ActionRun.Status.DONE
    assert deliveries(run) == []
    assert any(
        r.levelno == logging.INFO
        and f"run {run.pk}" in r.getMessage()
        and "serves no GET" in r.getMessage()
        for r in caplog.records
    ), caplog.text


@pytest.mark.django_db
def test_each_recipient_gets_copies_of_the_resource_and_trigger(monkeypatch):
    """A kind emptying the content and the trigger it was given changes
    neither the next recipient's nor the stored ones; an email template
    calling ``resource.clear`` neither."""
    resource, first, second = two_assignees()
    resource.content["title"] = "Q3"
    resource.save()
    seen = []

    def deliver(self, action):
        seen.append((action.resource.get("title"), action.trigger.get("state")))
        action.resource.clear()
        action.trigger.clear()

    monkeypatch.setattr(recording.RecordingKind, "deliver", deliver)
    run = run_for(resource, to=to_all(first, second))
    mailed = run_for(
        resource,
        kind="email",
        to=to_all(first, second),
        config={"subject": "s", "body": "{{ resource.title }}{{ resource.clear }}"},
    )
    assert send_actions() == 2
    assert seen == [("Q3", "filling"), ("Q3", "filling")]
    assert [m.body for m in mail.outbox] == ["Q3None", "Q3None"]
    for done in (run, mailed):
        done.refresh_from_db()
        assert done.trigger["state"] == "filling"
    assert Resource.objects.get(pk=resource.pk).content["title"] == "Q3"


# Attempts are counted when a run's work starts


@pytest.mark.django_db
def test_an_attempt_is_counted_when_the_work_starts_not_at_claim():
    """`claim_runs` counts no attempt; `work_run` counts one with its
    lease's renewal. A run claimed and never worked (its sender stopped
    before reaching it), its lease then expiring and the run reclaimed,
    keeps its attempts until it is worked. (Each claim counted one before:
    a batch whose sender died early used up the attempts of every run it
    had claimed and never touched.)"""
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    ((pk, _),) = claim_runs(10, "default")
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("sending", 0)
    lease(run, seconds=-1)
    ((_, claim),) = claim_runs(10, "default")
    run.refresh_from_db()
    assert (run.status, run.claim, run.attempts) == ("sending", claim, 0)
    assert delivered() == []
    work_run(pk, claim, "default")
    run.refresh_from_db()
    assert (run.status, run.attempts) == ("done", 1)
    assert delivered() == [(run.pk, first.pk)]


class Crash(BaseException):
    """A sender dying mid-run: not an ``Exception``, so no failed attempt
    is recorded."""


@pytest.mark.django_db
def test_a_run_whose_work_started_and_died_is_failed_at_the_maximum(monkeypatch):
    """A sender that died while working the run's last attempt (its work
    counted it, and nothing recorded the failure): the expired lease at
    ``ACTION_MAX_ATTEMPTS`` fails it when it would be claimed again."""
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))

    def deliver(self, action):
        raise Crash()

    monkeypatch.setattr(recording.RecordingKind, "deliver", deliver)
    with outbox_settings(ACTION_MAX_ATTEMPTS=1):
        ((pk, claim),) = claim_runs(10, "default")
        with pytest.raises(Crash):
            work_run(pk, claim, "default")
        run.refresh_from_db()
        assert (run.status, run.attempts) == ("sending", 1)
        lease(run, claim=claim, seconds=-1)
        assert send_actions() == 1
    run.refresh_from_db()
    assert (run.status, run.attempts, run.claim) == ("failed", 1, "")
    assert "lease expired" in run.last_error


@pytest.mark.django_db
def test_an_expired_lease_at_the_maximum_fails_without_delivering(caplog):
    """A run whose sender crashed or hung on its last attempt (its lease
    expired at ``ACTION_MAX_ATTEMPTS``) is failed when it would be claimed
    again, logged at ERROR, never worked; it counts as finished, and the
    next run is still sent."""
    resource, first, second = two_assignees()
    stuck = run_for(resource, to=to_all(first))
    stuck.attempts = 3
    lease(stuck, seconds=-1)
    below = run_for(resource, to=to_all(second))
    below.attempts = 2
    lease(below, seconds=-1)
    with (
        outbox_settings(ACTION_MAX_ATTEMPTS=3),
        caplog.at_level(logging.ERROR, logger=LOGGER),
    ):
        assert send_actions() == 2
    stuck.refresh_from_db()
    assert (stuck.status, stuck.attempts) == ("failed", 3)
    assert stuck.finished_at is not None
    assert stuck.claimed_until is None
    assert stuck.claim == ""
    assert "lease expired" in stuck.last_error
    assert deliveries(stuck) == []
    (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert f"run {stuck.pk}" in error.getMessage()
    # The one below the maximum is reclaimed, counted when worked, and sent.
    below.refresh_from_db()
    assert (below.status, below.attempts) == ("done", 3)
    assert delivered() == [(below.pk, second.pk)]


@pytest.mark.django_db
def test_a_claim_takes_only_runs_still_claimable(monkeypatch):
    """Each claim's update asks again that the run may be claimed: a run
    another sender finished after this one read it is not taken (no row
    locks needed, as on SQLite)."""
    from scrud_django.outbox import sending

    resource, first, second = two_assignees()
    taken = run_for(resource, to=to_all(first))
    finished = run_for(resource, to=to_all(second))
    real = sending.uuid4
    calls = []

    def uuid4():
        calls.append(1)
        if len(calls) == 2:
            ActionRun.objects.filter(pk=finished.pk).update(status="done")
        return real()

    monkeypatch.setattr(sending, "uuid4", uuid4)
    claimed = claim_runs(10, "default")
    assert [pk for pk, _ in claimed] == [taken.pk]
    finished.refresh_from_db()
    assert (finished.status, finished.claim, finished.attempts) == ("done", "", 0)


@pytest.mark.django_db
def test_working_a_run_renews_its_lease(monkeypatch):
    """A run's lease is renewed when its work starts, so a long batch does
    not let the leases of its later runs lapse."""
    resource, first, _ = two_assignees()
    run = run_for(resource, to=to_all(first))
    with outbox_settings(ACTION_LEASE=120):
        ((pk, claim),) = claim_runs(10, "default")
        ActionRun.objects.filter(pk=pk).update(
            claimed_until=now() - timedelta(seconds=1)
        )
        leases = []

        def deliver(self, action):
            leases.append(ActionRun.objects.get(pk=action.run.pk).claimed_until)

        monkeypatch.setattr(recording.RecordingKind, "deliver", deliver)
        before = now()
        work_run(pk, claim, "default")
    (renewed,) = leases
    assert before + timedelta(seconds=119) < renewed
    assert renewed <= now() + timedelta(seconds=120)
    assert ActionRun.objects.get(pk=run.pk).status == "done"
