from django.core.serializers.json import DjangoJSONEncoder
from django.db import models

from scrud_django.core.versions import MAX_LABEL_LENGTH


class OutboxEvent(models.Model):
    """One write of a type ``SCRUD_OUTBOX["TYPES"]`` lists, stored in the
    write's transaction (`scrud_django.outbox.receivers.store_event`) and
    delivered by `scrud_django.outbox.send_events`, which sets `sent_at`.

    `type_uri` is the resource type's URI (an own model's IRI), `resource_pk`
    the written object's primary key as text, `action` ``CREATE``,
    ``UPDATE`` or ``DELETE``. `checked` is the decision's (``True``: the
    workflow check ran; ``False``: the save skipped it), ``None`` for a
    delete or a save sent without a decision. `transitions` is a list, in
    the decision's order, of ``{"context", "transition", "prior_state",
    "proposed_state", "leaving", "error"}`` (``error`` the workflow error's
    message, ``transition`` and the states ``None`` with it), one per
    context a type-bound policy decided in. `flow_transitions` (#70) is a
    list of the writer's flow transitions, ``{"context", "workflow",
    "revision", "transition", "prior_state", "proposed_state", "leaving"}``
    (``workflow`` the flow's URN, ``revision`` the number of its revision the
    write was decided under), ``[]`` for a write without one (and for
    events stored before it was added). `user_id` is
    the actor's primary key as text, ``None`` when unknown; `content` the
    content written (``None`` for an own model's delete), `prior_content`
    the stored content before it (``None`` for a create or a delete).
    `api_label` is the API version that carried the write (``"v1"``, or a
    route's audit label, ``core.versions.audit_label``), ``None`` for an
    unversioned API or server code, for audit only; at most
    ``core.versions.MAX_LABEL_LENGTH`` characters.

    `content` and `prior_content` are written with ``DjangoJSONEncoder``, so
    that an own model's state with dates, times, decimals or UUIDs is
    recorded (as strings) rather than failing the write."""

    type_uri = models.TextField()
    resource_pk = models.CharField(max_length=255)
    action = models.CharField(max_length=6)
    checked = models.BooleanField(null=True)
    transitions = models.JSONField(default=list)
    flow_transitions = models.JSONField(default=list)
    user_id = models.CharField(max_length=255, null=True)
    content = models.JSONField(null=True, encoder=DjangoJSONEncoder)
    prior_content = models.JSONField(null=True, encoder=DjangoJSONEncoder)
    api_label = models.CharField(max_length=MAX_LABEL_LENGTH, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["sent_at", "id"])]

    def __str__(self):
        return f"{self.action} {self.type_uri} {self.resource_pk}"


class ActionRun(models.Model):
    """One firing of an action policy's rule (#63), stored in the write's
    transaction and sent later by the outbox sender. `policy_pk` and `rule`
    (a copy) name what fired, `trigger` what fired it. `claim` is the
    sender's lease token (a uuid4 hex) while `status` is ``sending``, until
    `claimed_until`; both are cleared when the run is ``pending`` again or
    finished (``done``, ``skipped`` or ``failed``). `attempts` counts the
    attempts whose work started. `reason` is set only on a skip, saying
    why (``"deleted"``, ``"context left"``, ``"state left"``, ``"no
    workflow"``); `last_error` holds the failure of the latest failed
    attempt (that of a ``failed`` run among them)."""

    class Status(models.TextChoices):
        PENDING = "pending"
        SENDING = "sending"
        DONE = "done"
        SKIPPED = "skipped"
        FAILED = "failed"

    type_uri = models.TextField()
    resource_pk = models.CharField(max_length=255)
    context = models.TextField()
    policy_pk = models.CharField(max_length=255)
    rule = models.JSONField()
    trigger = models.JSONField()
    user_id = models.CharField(max_length=255, null=True)
    api_label = models.CharField(max_length=MAX_LABEL_LENGTH, null=True, blank=True)
    status = models.CharField(max_length=8, choices=Status, default=Status.PENDING)
    claim = models.CharField(max_length=32, blank=True)
    claimed_until = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    reason = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["status", "id"])]

    def __str__(self):
        return f"{self.status} {self.type_uri} {self.resource_pk}"


class ActionDelivery(models.Model):
    """One recipient an `ActionRun` was sent to, so a retry sends to each
    user once."""

    run = models.ForeignKey(
        ActionRun, on_delete=models.CASCADE, related_name="deliveries"
    )
    user_id = models.CharField(max_length=255)
    delivered_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["run", "user_id"], name="scrud_outbox_action_delivery_once"
            )
        ]
