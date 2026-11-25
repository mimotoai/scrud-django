"""The registry of the API versions a project serves (`ApiVersion`,
`register_version`), and the label of the version serving the work in hand
(`serving_as`, `serving_label`). No DRF here: the ninja and UI adapters call
this."""

import re
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from django.core.exceptions import ImproperlyConfigured
from django.utils.http import http_date

#: What a version label looks like.
LABEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

#: The longest label: the outbox records a write's label
#: (``OutboxEvent.api_label``) in a column of this many characters.
MAX_LABEL_LENGTH = 64


def check_api_label(label) -> None:
    """``ValueError`` unless `label`, a write's ``api_label``
    (``ModelWorkflow.write``, ``.delete``), is a non-empty ``str`` of at
    most `MAX_LABEL_LENGTH` characters, which the outbox can record. A
    hand-written route's label need not match `LABEL_PATTERN` (it names no
    scrud version)."""
    if not isinstance(label, str) or not 0 < len(label) <= MAX_LABEL_LENGTH:
        raise ValueError(
            f"api_label {label!r} must be a non-empty str of at most "
            f"{MAX_LABEL_LENGTH} characters."
        )


@dataclass(frozen=True)
class ApiVersion:
    """One served version: its `label` (``v1``), the short URL namespace
    (`urls_namespace`) its routes are named in, and, once deprecated, when
    (`deprecated`, then `sunset`: both timezone-aware ``datetime``s) and
    where it is explained (`deprecation_link`, `sunset_link`). A label
    matches `LABEL_PATTERN` and has at most `MAX_LABEL_LENGTH`
    characters."""

    label: str
    urls_namespace: str
    deprecated: datetime | None = None
    sunset: datetime | None = None
    deprecation_link: str | None = None
    sunset_link: str | None = None

    def __post_init__(self):
        label = self.label
        if not isinstance(label, str) or not LABEL_PATTERN.match(label):
            raise ImproperlyConfigured(
                f"API version label {label!r} must match {LABEL_PATTERN.pattern}."
            )
        if len(label) > MAX_LABEL_LENGTH:
            raise ImproperlyConfigured(
                f"API version label {label!r} must have at most "
                f"{MAX_LABEL_LENGTH} characters."
            )
        for name in ("deprecated", "sunset"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, datetime):
                raise ImproperlyConfigured(
                    f"API version {label!r}: {name} must be a datetime, not {value!r}."
                )
            if value is not None and value.utcoffset() is None:
                raise ImproperlyConfigured(
                    f"API version {label!r}: {name} must be timezone-aware."
                )
        if self.sunset is not None and self.deprecated is None:
            raise ImproperlyConfigured(
                f"API version {label!r}: a sunset needs a deprecated date."
            )
        if (
            self.sunset is not None
            and self.deprecated is not None
            and self.sunset < self.deprecated
        ):
            raise ImproperlyConfigured(
                f"API version {label!r}: sunset is before deprecated."
            )
        if self.deprecation_link is not None and self.deprecated is None:
            raise ImproperlyConfigured(
                f"API version {label!r}: a deprecation_link needs a deprecated date."
            )
        if self.sunset_link is not None and self.sunset is None:
            raise ImproperlyConfigured(
                f"API version {label!r}: a sunset_link needs a sunset date."
            )

    def headers(self) -> list[tuple[str, str]]:
        """The deprecation headers of a response of this version:
        ``Deprecation`` (RFC 9745), ``Sunset`` (RFC 8594), then a ``Link``
        for each link set; none when the version is not deprecated."""
        if self.deprecated is None:
            return []
        headers = [("Deprecation", f"@{int(self.deprecated.timestamp())}")]
        if self.sunset is not None:
            headers.append(("Sunset", http_date(self.sunset.timestamp())))
        if self.deprecation_link:
            headers.append(
                (
                    "Link",
                    f'<{self.deprecation_link}>; rel="deprecation"; type="text/html"',
                )
            )
        if self.sunset_link:
            headers.append(
                ("Link", f'<{self.sunset_link}>; rel="sunset"; type="text/html"')
            )
        return headers


_versions: dict[str, ApiVersion] = {}
_versions_lock = threading.Lock()


def register_version(version: ApiVersion) -> None:
    """Register `version`, replacing one of its label with the same
    namespace (a URLconf imported twice); ``ImproperlyConfigured`` when the
    label is registered for another namespace."""
    with _versions_lock:
        earlier = _versions.get(version.label)
        if earlier is not None and earlier.urls_namespace != version.urls_namespace:
            raise ImproperlyConfigured(
                f"API version {version.label!r} is already registered for the "
                f"namespace {earlier.urls_namespace!r}, not "
                f"{version.urls_namespace!r}."
            )
        _versions[version.label] = version


def versions() -> Mapping[str, ApiVersion]:
    """The registered versions by label, in registration order."""
    with _versions_lock:
        return MappingProxyType(dict(_versions))


def version_for_namespace(short: str) -> ApiVersion | None:
    """The version routed in the short namespace `short`, if any."""
    for version in versions().values():
        if version.urls_namespace == short:
            return version
    return None


# The label of the version serving the work in hand (``serving_as``);
# ``None``: none (an unversioned API, or no request).
_SERVING: ContextVar = ContextVar("scrud_serving_version", default=None)


@contextmanager
def serving_as(label: str | None) -> Iterator[None]:
    """Name `label` (``None``: none) as the version serving the work run
    inside, in this thread or task. It is reset however the block ends."""
    token = _SERVING.set(label)
    try:
        yield
    finally:
        _SERVING.reset(token)


def serving_label() -> str | None:
    """The label `serving_as` names, else ``None``."""
    return _SERVING.get()
