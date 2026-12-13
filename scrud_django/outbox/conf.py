"""``SCRUD_OUTBOX``: ``TYPES`` (the type URIs whose writes are recorded, a
list or tuple of strings, or ``"__all__"``; unset or empty records nothing,
``scrud_django.W010``; anything else is ``scrud_django.E013`` and records
nothing) and ``DELIVER`` (the dotted path of ``deliver(event)``, which
``manage.py scrud_outbox_send`` calls); for action policies (#63) ``BASE_URL``
(the absolute http(s) URL the sender's request is built from), ``API_VERSION``
(the API version label it reads), ``ACTION_KINDS`` (kind name to dotted path),
``ACTION_MAX_ATTEMPTS`` and ``ACTION_LEASE`` (seconds). A malformed value is
``ImproperlyConfigured``, when read."""

from collections.abc import Mapping
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

ALL = "__all__"
DEFAULT_ACTION_KINDS = {"email": "scrud_django.outbox.kinds.EmailKind"}
DEFAULT_ACTION_MAX_ATTEMPTS = 5
DEFAULT_ACTION_LEASE = 300


def outbox_settings():
    """``SCRUD_OUTBOX``, ``{}`` when unset."""
    return getattr(settings, "SCRUD_OUTBOX", None) or {}


def configured_types():
    """``SCRUD_OUTBOX["TYPES"]`` as set (``None`` when unset, or when
    ``SCRUD_OUTBOX`` is not a mapping)."""
    found = outbox_settings()
    if not isinstance(found, Mapping):
        return None
    return found.get("TYPES")


def types_are_well_formed(types):
    """Whether `types` is ``"__all__"`` or a list or tuple of strings."""
    if types == ALL:
        return True
    return isinstance(types, (list, tuple)) and all(isinstance(t, str) for t in types)


def recorded_type(type_uri) -> bool:
    """Whether the writes of `type_uri` are recorded: ``TYPES`` is
    ``"__all__"``, or a list or tuple naming it. Unset, empty or malformed
    ``TYPES`` records nothing (a string other than ``"__all__"`` is not a
    list of one). Reads settings only: no query."""
    types = configured_types()
    if types == ALL:
        return True
    if not isinstance(types, (list, tuple)):
        return False
    return type_uri in types


def records_events() -> bool:
    """Whether ``TYPES`` is well formed and names something."""
    types = configured_types()
    return bool(types) and types_are_well_formed(types)


def _setting(key, default=None):
    found = outbox_settings()
    if not isinstance(found, Mapping):
        return default
    return found.get(key, default)


def _positive_int(key, default) -> int:
    value = _setting(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ImproperlyConfigured(
            f"SCRUD_OUTBOX[{key!r}] must be a positive integer, not {value!r}."
        )
    return value


def base_url() -> str | None:
    """``SCRUD_OUTBOX["BASE_URL"]``, an absolute http(s) URL, else ``None``."""
    value = _setting("BASE_URL")
    if value is None:
        return None
    if isinstance(value, str):
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.netloc:
            return value
    raise ImproperlyConfigured(
        f"SCRUD_OUTBOX['BASE_URL'] must be an absolute http(s) URL, not {value!r}."
    )


def api_version() -> str | None:
    """``SCRUD_OUTBOX["API_VERSION"]``, a version label, else ``None``."""
    value = _setting("API_VERSION")
    if value is not None and not isinstance(value, str):
        raise ImproperlyConfigured(
            f"SCRUD_OUTBOX['API_VERSION'] must be a string, not {value!r}."
        )
    return value


def action_kind_paths() -> dict[str, str]:
    """``SCRUD_OUTBOX["ACTION_KINDS"]``: kind name to dotted path."""
    value = _setting("ACTION_KINDS", DEFAULT_ACTION_KINDS)
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ImproperlyConfigured(
            "SCRUD_OUTBOX['ACTION_KINDS'] must map kind names to dotted paths."
        )
    return dict(value)


def max_attempts() -> int:
    """``SCRUD_OUTBOX["ACTION_MAX_ATTEMPTS"]``, default 5."""
    return _positive_int("ACTION_MAX_ATTEMPTS", DEFAULT_ACTION_MAX_ATTEMPTS)


def lease_seconds() -> int:
    """``SCRUD_OUTBOX["ACTION_LEASE"]``, seconds, default 300."""
    return _positive_int("ACTION_LEASE", DEFAULT_ACTION_LEASE)
