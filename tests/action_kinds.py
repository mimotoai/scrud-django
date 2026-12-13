"""A recording action kind for tests (#63): `deliver` appends
``(run, recipient)`` to `DELIVERED`, and raises for a recipient whose username is
in `RAISE_FOR`."""

DELIVERED: list = []
RAISE_FOR: set = set()
PATH = "tests.action_kinds.RecordingKind"


def reset():
    DELIVERED.clear()
    RAISE_FOR.clear()


class RecordingKind:
    def validate(self, config):
        return []

    def deliver(self, action):
        if action.recipient.get_username() in RAISE_FOR:
            raise RuntimeError(f"refused for {action.recipient.get_username()}")
        DELIVERED.append((action.run, action.recipient))
