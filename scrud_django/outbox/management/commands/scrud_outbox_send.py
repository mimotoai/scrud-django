from collections.abc import Mapping

from django.core.management.base import BaseCommand, CommandError
from django.utils.module_loading import import_string

from scrud_django.outbox.conf import outbox_settings, records_events
from scrud_django.outbox.delivery import send_events
from scrud_django.outbox.sending import send_actions


class Command(BaseCommand):
    help = (
        "Send up to --batch due action runs (the emails and other actions of "
        "action policies), then deliver up to --batch unsent outbox events, "
        'oldest first, with SCRUD_OUTBOX["DELIVER"] (the dotted path of '
        "deliver(event)), when DELIVER is set or TYPES records anything; print "
        "how many of each were sent. Run it again (from cron or a loop) to "
        "send more."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--batch",
            type=int,
            default=100,
            help="The most action runs, and the most events, to send (default 100).",
        )
        only = parser.add_mutually_exclusive_group()
        only.add_argument(
            "--actions-only",
            action="store_true",
            help="Send action runs only, not events.",
        )
        only.add_argument(
            "--events-only",
            action="store_true",
            help="Send events only, not action runs.",
        )

    def handle(self, *args, batch, actions_only=False, events_only=False, **options):
        # Events are sent whenever DELIVER is set (as before action policies:
        # stored events drain even once TYPES records nothing), when TYPES
        # records anything, and with --events-only; then a missing or
        # unimportable DELIVER stops the command before anything is sent.
        events = not actions_only and (
            events_only or self.deliver_path() is not None or records_events()
        )
        deliver = self.deliver_function() if events else None
        if batch < 1:
            raise CommandError(f"--batch must be at least 1, not {batch}.")
        if not events_only:
            sent = send_actions(batch=batch)
            self.stdout.write(f"Sent {sent} action run{'' if sent == 1 else 's'}.")
        if events:
            sent = send_events(deliver, batch=batch)
            self.stdout.write(f"Sent {sent} outbox event{'' if sent == 1 else 's'}.")

    def deliver_path(self):
        """``SCRUD_OUTBOX["DELIVER"]``, ``None`` when unset or empty."""
        settings = outbox_settings()
        path = settings.get("DELIVER") if isinstance(settings, Mapping) else None
        return path or None

    def deliver_function(self):
        path = self.deliver_path()
        if path is None:
            raise CommandError(
                'Set SCRUD_OUTBOX["DELIVER"] to the dotted path of deliver(event).'
            )
        try:
            return import_string(path)
        except ImportError as error:
            raise CommandError(
                f'SCRUD_OUTBOX["DELIVER"] ({path!r}) cannot be imported: {error}'
            ) from error
