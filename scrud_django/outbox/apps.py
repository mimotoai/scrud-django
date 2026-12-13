from django.apps import AppConfig


class OutboxConfig(AppConfig):
    name = "scrud_django.outbox"
    label = "scrud_django_outbox"
    verbose_name = "scrud outbox"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        """Connect `scrud_django.outbox.receivers.store_event` to
        ``scrud_post_save`` and ``scrud_post_delete`` and
        `scrud_django.outbox.recording.record_action_runs` to
        ``scrud_post_save`` (each with a ``dispatch_uid`` of its own, so that
        a second ``ready()`` does not record twice), and register the
        outbox's system checks (`scrud_django.outbox.checks`: the
        ``SCRUD_OUTBOX`` settings and the stored action policies)."""
        from scrud_django.core.signals import scrud_post_delete, scrud_post_save
        from scrud_django.outbox import checks  # noqa: F401 (registers its check)
        from scrud_django.outbox.receivers import store_event
        from scrud_django.outbox.recording import record_action_runs

        for signal in (scrud_post_save, scrud_post_delete):
            signal.connect(store_event, dispatch_uid="scrud_django.outbox")
        scrud_post_save.connect(
            record_action_runs, dispatch_uid="scrud_django.outbox.actions"
        )
