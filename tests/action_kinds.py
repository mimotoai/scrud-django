"""A recording action kind for tests (#63): `deliver` appends
``(run, recipient)`` to `DELIVERED` and the actor it runs as (`acting_user`) to
`ACTORS`, and raises for a recipient whose username is in `RAISE_FOR`."""

from scrud_django.core.signals import acting_user

DELIVERED: list = []
ACTORS: list = []
RAISE_FOR: set = set()
PATH = "tests.action_kinds.RecordingKind"


def reset():
    DELIVERED.clear()
    ACTORS.clear()
    RAISE_FOR.clear()


class RecordingKind:
    def validate(self, config):
        return []

    def deliver(self, action):
        if action.recipient.get_username() in RAISE_FOR:
            raise RuntimeError(f"refused for {action.recipient.get_username()}")
        DELIVERED.append((action.run, action.recipient))
        ACTORS.append(acting_user())
