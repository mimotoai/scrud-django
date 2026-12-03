"""The registry of the API versions a project serves (`ApiVersion`,
`register_version`), the label of the version serving the work in hand
(`serving_as`, `serving_label`), which the per-version lookups read, and the
label the work's writes record for audit (`audit_as`, `audit_label`). No DRF
here: the ninja and UI adapters call this."""

import re
import threading
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from django.core.exceptions import ImproperlyConfigured
from django.utils.http import http_date

#: What a version label looks like, matched whole (``fullmatch``; ``\Z``,
#: not ``$``, which also matches before a final newline).
LABEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*\Z")

#: The longest label: the outbox records a write's label
#: (``OutboxEvent.api_label``) in a column of this many characters.
MAX_LABEL_LENGTH = 64

#: What a header's ``Link`` target is made of, matched whole
#: (``fullmatch``): the characters a URI holds unencoded (RFC 3986:
#: unreserved and reserved) and percent-encoded octets (``%`` and two hex
#: digits). Any other is percent-encoded: a CR or LF would fail every
#: response (Django's ``BadHeaderError``), an angle bracket end the
#: ``<...>`` target early, a space or ``"`` add parameters to it.
_LINK_CHARACTERS = re.compile(
    r"(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})+"
)

#: The Unicode categories no label, namespace or audit label holds: a
#: control character (``Cc``: C0, DEL and C1, a newline or NEL included),
#: a lone surrogate (``Cs``: a ``str`` holds one, an encoder refuses it),
#: and a line or paragraph separator (``Zl``, ``Zp``).
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})

#: What a short URL namespace may not hold besides those: a ``:`` (which
#: separates an outer ``include``'s namespace) or whitespace.
_NAMESPACE_FORBIDDEN = re.compile(r"[:\s]")


def _has_forbidden_character(value: str) -> bool:
    """Whether `value` holds a character of `_FORBIDDEN_CATEGORIES`."""
    return any(unicodedata.category(c) in _FORBIDDEN_CATEGORIES for c in value)


def is_label(value) -> bool:
    """Whether `value` is a label an API version could have: a plain
    ``str`` (not a subclass) matching `LABEL_PATTERN` whole, of at most
    `MAX_LABEL_LENGTH` characters."""
    return (
        type(value) is str
        and len(value) <= MAX_LABEL_LENGTH
        and LABEL_PATTERN.fullmatch(value) is not None
    )


def is_short_namespace(value) -> bool:
    """Whether `value` is a short URL namespace a version can be routed
    in: a plain non-empty ``str`` (not a subclass) without ``:``,
    whitespace, a control character (Unicode ``Cc``), a line or paragraph
    separator, or a lone surrogate."""
    return (
        type(value) is str
        and bool(value)
        and _NAMESPACE_FORBIDDEN.search(value) is None
        and not _has_forbidden_character(value)
    )


def check_version_label(label, *, what: str) -> None:
    """``ValueError`` unless `label` is ``None`` or a label an API version
    could have (`is_label`), as `serving_as` raises it: a registration
    helper's ``label=`` (`what` names it), which no version could serve
    under another."""
    if label is not None and not is_label(label):
        raise ValueError(
            f"{what}: label {label!r} names no API version: a version label "
            f"is a str matching {LABEL_PATTERN.pattern} of at most "
            f"{MAX_LABEL_LENGTH} characters."
        )


def check_api_label(label) -> None:
    r"""``ValueError`` unless `label`, a write's ``api_label``
    (``ModelWorkflow.write``, ``.delete``, `audit_as`, a
    ``WorkflowDecision``'s), is a plain ``str`` (not a subclass) of 1 to
    `MAX_LABEL_LENGTH` characters, which the outbox can record, holding no
    control character (Unicode ``Cc``: ``\x00``-``\x1f``, ``\x7f`` and
    ``\x80``-``\x9f``, a trailing newline included), line or paragraph
    separator (``Zl``, ``Zp``), or lone surrogate (``Cs``, which no
    database encoding takes). A hand-written route's label need not match
    `LABEL_PATTERN` (it names no scrud version): ``"legacy V0"`` is one."""
    if (
        type(label) is not str
        or not 0 < len(label) <= MAX_LABEL_LENGTH
        or _has_forbidden_character(label)
    ):
        raise ValueError(
            f"api_label {label!r} must be a str of 1 to {MAX_LABEL_LENGTH} "
            "characters without a control character, a line or paragraph "
            "separator, or a lone surrogate."
        )


@dataclass(frozen=True)
class ApiVersion:
    """One served version: its `label` (``v1``), the short URL namespace
    (`urls_namespace`) its routes are named in, and, once deprecated, when
    (`deprecated`, then `sunset`: both timezone-aware ``datetime``s) and
    where it is explained (`deprecation_link`, `sunset_link`). A label is
    one a version could have (`is_label`: a plain ``str`` matching
    `LABEL_PATTERN` whole, of at most `MAX_LABEL_LENGTH` characters);
    `urls_namespace` is a short name (`is_short_namespace`: a plain
    non-empty ``str`` without ``:``, which separates an outer
    ``include``'s namespace, whitespace, a control character (Unicode
    ``Cc``), a line or paragraph separator, or a lone surrogate); a link
    holds only the characters a URI holds unencoded (RFC 3986) and
    percent-encoded octets (``%`` and two hex digits), any other
    percent-encoded (an IDN host in its punycode form); and the headers
    the dates make can be written (the headers are built once here, to
    check they can be written).
    ``ImproperlyConfigured`` otherwise."""

    label: str
    urls_namespace: str
    deprecated: datetime | None = None
    sunset: datetime | None = None
    deprecation_link: str | None = None
    sunset_link: str | None = None

    def __post_init__(self):
        label = self.label
        if type(label) is not str or LABEL_PATTERN.fullmatch(label) is None:
            raise ImproperlyConfigured(
                f"API version label {label!r} must be a str matching "
                f"{LABEL_PATTERN.pattern}."
            )
        if len(label) > MAX_LABEL_LENGTH:
            raise ImproperlyConfigured(
                f"API version label {label!r} must have at most "
                f"{MAX_LABEL_LENGTH} characters."
            )
        namespace = self.urls_namespace
        if not is_short_namespace(namespace):
            raise ImproperlyConfigured(
                f"API version {label!r}: urls_namespace {namespace!r} must be "
                "a non-empty short namespace (a str) without ':' (an outer "
                "include names the namespaces around it), whitespace, a "
                "control character, a line or paragraph separator, or a lone "
                "surrogate."
            )
        for name in ("deprecation_link", "sunset_link"):
            link = getattr(self, name)
            if link is not None and (
                type(link) is not str or _LINK_CHARACTERS.fullmatch(link) is None
            ):
                raise ImproperlyConfigured(
                    f"API version {label!r}: {name} {link!r} must be a URL of "
                    "the characters a URI holds unencoded (RFC 3986) and "
                    "percent-encoded octets ('%' and two hex digits), as it "
                    "is written in a Link header: percent-encode any other "
                    "(a space, '\"', '<', '>', a control or non-ASCII "
                    "character; an IDN host in its punycode form)."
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
        # Every response of the version writes them: dates they cannot
        # write (a sunset late on 31 December 9999 west of UTC is in the
        # year 10000 in GMT) are refused here, not on each response.
        try:
            self.headers()
        except (ValueError, OverflowError, OSError) as error:
            raise ImproperlyConfigured(
                f"API version {label!r}: its deprecated or sunset date "
                f"cannot be written in a header ({error})."
            ) from error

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


#: The URL namespace of an unversioned API (``scrud_django.urls``'s); a
#: version's is ``f"{DEFAULT_NAMESPACE}-{label}"`` unless it names one,
#: never this one (`register_version`).
DEFAULT_NAMESPACE = "scrud"

_versions: dict[str, ApiVersion] = {}
_versions_lock = threading.Lock()


def register_version(version: ApiVersion) -> None:
    """Register `version`, replacing one of its label with the same
    namespace (a URLconf imported twice); ``ImproperlyConfigured`` when the
    label is registered for another namespace, or the namespace for another
    label (a namespace names one version: its requests are served as it,
    and links are reversed in it), or when the namespace is the unversioned
    API's (`DEFAULT_NAMESPACE`: an unversioned ``api()`` routed there would
    be taken for the version)."""
    if version.urls_namespace == DEFAULT_NAMESPACE:
        raise ImproperlyConfigured(
            f"API version {version.label!r}: the namespace "
            f"{DEFAULT_NAMESPACE!r} is the unversioned API's (an unversioned "
            "api() routed there would be taken for the version). Leave "
            f"urls_namespace unset ({DEFAULT_NAMESPACE}-{version.label}) or "
            "name another."
        )
    with _versions_lock:
        earlier = _versions.get(version.label)
        if earlier is not None and earlier.urls_namespace != version.urls_namespace:
            raise ImproperlyConfigured(
                f"API version {version.label!r} is already registered for the "
                f"namespace {earlier.urls_namespace!r}, not "
                f"{version.urls_namespace!r}."
            )
        for other in _versions.values():
            if (
                other.label != version.label
                and other.urls_namespace == version.urls_namespace
            ):
                raise ImproperlyConfigured(
                    f"The namespace {version.urls_namespace!r} is already "
                    f"registered for the API version {other.label!r}, not "
                    f"{version.label!r}: give each version a namespace of its "
                    "own."
                )
        _versions[version.label] = version


def _forget_version(label: str) -> None:
    """Forget the version `label` (``scrud_django.ninja.api._forget_version``:
    a test's reset, or the label's first build failing)."""
    with _versions_lock:
        _versions.pop(label, None)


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

# The label the work's writes record (``audit_as``), when it is not the
# serving one; ``None``: the serving label is recorded.
_AUDIT: ContextVar = ContextVar("scrud_audit_label", default=None)


@contextmanager
def serving_as(label: str | None) -> Iterator[None]:
    """Name `label` (``None``: none) as the version serving the work run
    inside, in this thread or task: the per-version lookups (slugs, hooks,
    the catalog, documents, links) read it. It is reset however the block
    ends. ``ValueError`` for a label no version could have (`is_label`:
    not a plain ``str`` matching `LABEL_PATTERN` whole, or longer than
    `MAX_LABEL_LENGTH`); a label a write records for audit only is
    `audit_as`'s."""
    if label is not None and not is_label(label):
        raise ValueError(
            f"Cannot be serving {label!r}: an API version label is a str "
            f"matching {LABEL_PATTERN.pattern} of at most {MAX_LABEL_LENGTH} "
            "characters."
        )
    token = _SERVING.set(label)
    try:
        yield
    finally:
        _SERVING.reset(token)


def serving_label() -> str | None:
    """The label `serving_as` names, else ``None``."""
    return _SERVING.get()


@contextmanager
def audit_as(label: str | None) -> Iterator[None]:
    """Name `label` as the ``api_label`` the writes run inside record (their
    ``WorkflowDecision``, ``scrud_post_save`` / ``scrud_post_delete`` and
    outbox event), in this thread or task, without changing
    `serving_label`, which the lookups read: a hand-written route's
    ``"v0"`` (``ModelWorkflow.write(api_label=...)``). ``None``: the
    serving label is recorded. ``ValueError`` (`check_api_label`) for one
    that is not a plain ``str`` of 1 to `MAX_LABEL_LENGTH` characters
    without a control character, a line or paragraph separator, or a lone
    surrogate; it need not match `LABEL_PATTERN`. It is reset however the
    block ends."""
    if label is not None:
        check_api_label(label)
    token = _AUDIT.set(label)
    try:
        yield
    finally:
        _AUDIT.reset(token)


def explicit_audit_label() -> str | None:
    """The label `audit_as` names, else ``None`` (not the serving one)."""
    return _AUDIT.get()


def audit_label() -> str | None:
    """The ``api_label`` a write records: `audit_as`'s label, else
    `serving_label`."""
    explicit = _AUDIT.get()
    return serving_label() if explicit is None else explicit
