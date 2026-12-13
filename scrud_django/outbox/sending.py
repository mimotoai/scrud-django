"""`send_actions`: sending recorded `ActionRun` rows (#63, spec
``2026-12-12-action-policies-design`` §4).

A short transaction claims runs under a lease (`claim_runs`); each is then
worked outside it (`work_run`), so that each recipient's delivery commits
on its own. The lease keeps other senders off a run meanwhile, and the
unique ``ActionDelivery(run, user_id)`` row keeps a recipient from being
sent twice should a lease expire mid-run. Every update of a run's status
is filtered by its claim token, so a sender whose lease was taken over
changes nothing.

Delivery is at least once per recipient: a crash after a kind sent and
before its delivery row committed sends to that recipient again. Imports
nothing from ``rest_framework``."""

import logging
from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, connections, router, transaction
from django.db.models import Q
from django.utils import timezone

from scrud_django.core.authz import content_of
from scrud_django.core.signals import acting_as
from scrud_django.outbox import conf
from scrud_django.outbox.kinds import Action, NoAddress, kind_named
from scrud_django.outbox.models import ActionDelivery, ActionRun
from scrud_django.outbox.requests import outbox_request
from scrud_django.outbox.resolution import (
    Skip,
    check_still_there,
    instance_href,
    load_instance,
    resolve_recipients,
    serving_outbox_version,
)

logger = logging.getLogger("scrud_django.workflow_actions")

Status = ActionRun.Status


def send_actions(batch: int = 100) -> int:
    """Send up to `batch` action runs, oldest (lowest ``pk``) first, on
    ``router.db_for_write(ActionRun)``: claimed (`claim_runs`), then each
    worked (`work_run`). Returns how many it finished (done, skipped or
    failed); a run whose attempt failed and is pending again is not
    counted. A failing run never holds up the others."""
    if batch < 1:
        raise ValueError(f"batch must be at least 1, not {batch!r}.")
    using = router.db_for_write(ActionRun)
    return sum(_work(pk, claim, using) for pk, claim in claim_runs(batch, using))


def claim_runs(batch: int, using: str) -> list[tuple[int, str]]:
    """Claim up to `batch` runs, oldest first, in one transaction on
    `using`: those ``pending``, and those ``sending`` whose lease expired (a
    crashed sender's), locked with ``select_for_update`` (``skip_locked``
    where the backend supports it, as `send_events` does), each set
    ``sending`` with a claim token of its own and a lease of
    ``SCRUD_OUTBOX["ACTION_LEASE"]`` seconds. Returns ``(pk, claim)`` of
    each, in order."""
    started = timezone.now()
    until = started + timedelta(seconds=conf.lease_seconds())
    features = connections[using].features
    runs = ActionRun.objects.using(using)
    claimed = []
    with transaction.atomic(using=using):
        pks = list(
            runs.select_for_update(
                skip_locked=features.has_select_for_update_skip_locked
            )
            .filter(
                Q(status=Status.PENDING)
                | Q(status=Status.SENDING, claimed_until__lt=started)
            )
            .order_by("pk")
            .values_list("pk", flat=True)[:batch]
        )
        for pk in pks:
            claim = uuid4().hex
            runs.filter(pk=pk).update(
                status=Status.SENDING, claim=claim, claimed_until=until
            )
            claimed.append((pk, claim))
    return claimed


def work_run(pk: int, claim: str, using: str) -> None:
    """Work the run `pk` claimed with `claim` on `using` (spec §4 steps
    1-7), outside any transaction of its own, inside the API version the
    outbox serves (`serving_outbox_version`) and acting as the run's actor
    (``None`` when the user is gone): reread the instance, skipped
    (``reason``) when the run no longer applies; else deliver to each
    recipient not yet delivered, in a transaction each with its
    ``ActionDelivery`` row. All delivered or dropped: ``done``. A kind that
    raised, an unknown kind, or any other error (an ``ImproperlyConfigured``
    lookup, a hook failing): a failed attempt, ``pending`` again, or
    ``failed`` at ``SCRUD_OUTBOX["ACTION_MAX_ATTEMPTS"]``. Nothing changes
    when the claim is no longer the run's."""
    _work(pk, claim, using)


def _work(pk, claim, using) -> bool:
    """`work_run`; whether the run finished (done, skipped or failed)."""
    run = (
        ActionRun.objects.using(using)
        .filter(pk=pk, claim=claim, status=Status.SENDING)
        .first()
    )
    if run is None:
        return False
    try:
        with serving_outbox_version(), acting_as(_actor(run)):
            errors = _deliver_run(run, using)
    except Skip as skip:
        return _update(run, claim, using, status=Status.SKIPPED, reason=skip.reason)
    except Exception as exc:  # noqa: BLE001 - a failed attempt, step 7
        logger.warning(
            "Action run %s (%s %s) failed: %s",
            run.pk,
            run.type_uri,
            run.resource_pk,
            exc,
            exc_info=not isinstance(exc, ImproperlyConfigured),
        )
        errors = [_text(exc)]
    if not errors:
        return _update(run, claim, using, status=Status.DONE)
    return _attempt_failed(run, claim, using, "\n".join(errors))


def _deliver_run(run, using) -> list[str]:
    """Steps 1-6 for `run`: the errors of the recipients whose delivery
    failed (none when each was delivered or dropped). Raises `Skip`, and
    whatever a lookup raises."""
    resource = load_instance(run, using)
    states = check_still_there(run, resource)
    if "enter" in run.rule["on"]:
        # Step 5: the state entered, for a state trigger, not every state
        # content ambiguous there is in.
        states = frozenset({run.trigger["state"]})
    name = run.rule.get("kind")
    kind = kind_named(name) if isinstance(name, str) else None
    if kind is None:
        raise ImproperlyConfigured(
            f"The action kind {name!r} is not in SCRUD_OUTBOX['ACTION_KINDS']."
        )
    request = outbox_request()
    recipients = resolve_recipients(run, resource, states, request)
    href = instance_href(resource, request)
    content = content_of(resource)
    already = _delivered_to(run, using)
    errors = []
    for recipient in recipients:
        user_id = str(recipient.user.pk)
        if user_id in already:
            continue
        action = Action(
            recipient=recipient.user,
            recipient_iri=recipient.iri,
            resource=content,
            href=href,
            type_uri=run.type_uri,
            resource_pk=run.resource_pk,
            trigger=run.trigger,
            config=run.rule.get("config") or {},
            run=run,
        )
        try:
            _deliver_once(kind, action, user_id, using)
        except NoAddress as exc:
            logger.info(
                "Action run %s (%s %s) is not sent to %r: %s.",
                run.pk,
                run.type_uri,
                run.resource_pk,
                recipient.iri,
                exc,
            )
        except Exception as exc:  # noqa: BLE001 - remembered, step 7
            logger.warning(
                "Action run %s (%s %s) failed for %r: %s",
                run.pk,
                run.type_uri,
                run.resource_pk,
                recipient.iri,
                exc,
                exc_info=True,
            )
            errors.append(f"{recipient.iri}: {_text(exc)}")
    return errors


def _delivered_to(run, using) -> set[str]:
    """The user ids `run` was already delivered to."""
    return set(
        ActionDelivery.objects.using(using)
        .filter(run_id=run.pk)
        .values_list("user_id", flat=True)
    )


def _deliver_once(kind, action, user_id, using) -> None:
    """Deliver `action` with its ``ActionDelivery`` row, in one transaction:
    a kind that raises rolls the row back. A row already there (another
    sender's, committed) is an ``IntegrityError`` on its insert: already
    delivered, the kind not called."""
    with transaction.atomic(using=using):
        try:
            with transaction.atomic(using=using):
                ActionDelivery.objects.using(using).create(
                    run_id=action.run.pk, user_id=user_id
                )
        except IntegrityError:
            return
        kind.deliver(action)


def _actor(run):
    """The run's actor, by its ``user_id``; ``None`` when there is none or
    the user is gone."""
    if run.user_id is None:
        return None
    try:
        return get_user_model()._default_manager.filter(pk=run.user_id).first()
    except (ValueError, ValidationError):
        return None


def _text(exc) -> str:
    return str(exc) or type(exc).__name__


def _attempt_failed(run, claim, using, error) -> bool:
    """Step 7: one more attempt, with `error`; ``failed`` (logged at ERROR)
    at the maximum, else ``pending`` again with no claim. Whether the run
    finished."""
    attempts = run.attempts + 1
    if attempts >= conf.max_attempts():
        finished = _update(
            run,
            claim,
            using,
            status=Status.FAILED,
            attempts=attempts,
            last_error=error,
        )
        if finished:
            logger.error(
                "Action run %s (%s %s) failed after %s attempts: %s",
                run.pk,
                run.type_uri,
                run.resource_pk,
                attempts,
                error,
            )
        return finished
    _update(
        run,
        claim,
        using,
        status=Status.PENDING,
        attempts=attempts,
        last_error=error,
        release=True,
    )
    return False


def _update(run, claim, using, *, status, release=False, **fields) -> bool:
    """Set the run's `status` (and `fields`) only while `claim` still holds
    its lease: ``finished_at`` and no lease for a finished status, the
    claim cleared too when `release`. Whether the run finished."""
    finished = status in (Status.DONE, Status.SKIPPED, Status.FAILED)
    if finished:
        fields.update(finished_at=timezone.now(), claimed_until=None)
    if release:
        fields.update(claim="", claimed_until=None)
    updated = (
        ActionRun.objects.using(using)
        .filter(pk=run.pk, claim=claim, status=Status.SENDING)
        .update(status=status, **fields)
    )
    return finished and updated == 1
