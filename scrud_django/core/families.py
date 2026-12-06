"""Type families, without DRF: a family is a prefix of type IRIs, defined by
code (`register_code_family`, public as ``scrud_django.families.type_family``)
and/or by a stored ``TypeFamily`` resource, one family per prefix. Types
stored under a family's prefix (definitions made through the API) are served
by the family router, with the family's hooks.

The lookups here read the database uncached: stored families are few, and
their prefixes are matched in Python."""

import contextvars
import functools
import itertools
import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.urls import register_converter

from scrud_django.core.types import TypeOptions

logger = logging.getLogger("scrud_django.urls")

TYPE_DEFINITION_TYPE_URI = "http://api.openteams.com/json-ld/TypeDefinition"
TYPE_FAMILY_TYPE_URI = "http://api.openteams.com/json-ld/TypeFamily"
TYPE_DEFINITION_SLUG = "type-definitions"
TYPE_FAMILY_SLUG = "type-families"

# A definition's `served` when it names none: served everywhere.
SERVED_EVERYWHERE = {"*": "latest"}

_ABSOLUTE_IRI = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:\S+$")


@dataclass(frozen=True)
class Family:
    """A family of types: the IRIs under `prefix`. `versions` limits it to
    those API version labels (``None``: every API)."""

    prefix: str
    versions: tuple[str, ...] | None = None
    options: TypeOptions = field(default_factory=TypeOptions)


_code_families: dict[str, TypeOptions] = {}
_code_lock = threading.Lock()


def check_prefix(prefix) -> None:
    """``ValueError`` unless `prefix` is an absolute IRI ending in ``/`` or
    ``#``."""
    if (
        not isinstance(prefix, str)
        or not _ABSOLUTE_IRI.match(prefix)
        or prefix[-1] not in "/#"
    ):
        raise ValueError(
            f"A type family's prefix is an absolute IRI ending in '/' or "
            f"'#'; {prefix!r} is not."
        )


def register_code_family(prefix: str, options: TypeOptions) -> None:
    """Declare the family `prefix` in code, with `options` for every type
    in it. ``ValueError`` for a prefix that is not an absolute IRI ending
    in ``/`` or ``#``, or that equals, nests in or contains another code
    family's, and for `options` with a ``compute``: a family serves stored
    JSON types, never computed ones."""
    check_prefix(prefix)
    if options.compute is not None:
        raise ValueError(
            f"The type family {prefix!r} serves stored JSON types: its options "
            "may not have a compute (a computed type's)."
        )
    with _code_lock:
        for other in _code_families:
            if prefix.startswith(other) or other.startswith(prefix):
                raise ValueError(
                    f"The type family {prefix!r} nests or overlaps the code "
                    f"family {other!r}."
                )
        _code_families[prefix] = options


def code_families() -> tuple[Family, ...]:
    """The families declared in code."""
    with _code_lock:
        return tuple(Family(p, None, o) for p, o in _code_families.items())


def _types_db(using):
    """`using`, else where types are written (`registration.type_db`): a
    type is never read through ``db_for_read`` (a replica may be stale)."""
    from scrud_django.registration import type_db

    return using or type_db()


def _resources_db(using):
    from scrud_django.registration import write_db

    return using or write_db()


def _stored_families(using):
    """``{prefix: versions}`` of the stored ``TypeFamily`` resources. Empty
    while no such type exists."""
    from scrud_django.models import Resource, ResourceType

    types = ResourceType.objects.using(_types_db(using))
    resources = Resource.objects.using(_resources_db(using))
    family_type = types.filter(type_uri=TYPE_FAMILY_TYPE_URI).first()
    if family_type is None:
        return {}
    found = {}
    for resource in resources.filter(resource_type=family_type):
        content = resource.content
        if not isinstance(content, dict) or not isinstance(content.get("prefix"), str):
            continue
        versions = content.get("versions")
        found[content["prefix"]] = None if versions is None else tuple(versions)
    return found


def code_family_for(type_iri: str) -> Family | None:
    """The code family `type_iri` falls under, ``None`` for none. Reads no
    database: only code families carry options."""
    best = None
    for family in code_families():
        if type_iri.startswith(family.prefix) and (
            best is None or len(family.prefix) > len(best.prefix)
        ):
            best = family
    return best


def database_guarded(function, default, *args, **kwargs):
    """`function(*args, **kwargs)`, or `default` when the database cannot
    answer (unreachable, or without the tables yet: ``DatabaseError``). It
    runs in a savepoint, so a failed query leaves an open transaction
    usable.

    `default` too on the event loop, where the database cannot be read
    (``SynchronousOnlyOperation``, no ``DatabaseError``): under ASGI Django
    resolves a path there (the family router's and the UI's path
    converters ask these lookups), so family types are served only through
    the sync (WSGI) handler, and on the event loop every lookup answers as
    without families. The first such lookup in the process logs a warning
    (logger ``scrud_django.urls``; follow-up ``family-asgi``)."""
    from django.core.exceptions import SynchronousOnlyOperation
    from django.db import DatabaseError, transaction

    try:
        with transaction.atomic(using=_types_db(None)):
            return function(*args, **kwargs)
    except DatabaseError:
        return default
    except SynchronousOnlyOperation:
        _warn_event_loop_once()
        return default


# Whether `database_guarded` has warned that a family lookup ran on the
# event loop (once per process).
_event_loop_warned = False
_event_loop_lock = threading.Lock()


def _warn_event_loop_once() -> None:
    global _event_loop_warned
    with _event_loop_lock:
        if _event_loop_warned:
            return
        _event_loop_warned = True
    logger.warning(
        "A type family lookup ran on the event loop (Django resolves a path "
        "there under ASGI), where it cannot read the database: it answered "
        "as without families. Family types are served only through the sync "
        "(WSGI) handler."
    )


def all_families(*, using: str | None = None) -> tuple[Family, ...]:
    """Every family, stored and code, one per prefix: code supplies the
    options, the stored one the versions."""
    code = {family.prefix: family for family in code_families()}
    merged = dict(code)
    for prefix, versions in _stored_families(using).items():
        options = code[prefix].options if prefix in code else TypeOptions()
        merged[prefix] = Family(prefix, versions, options)
    return tuple(merged.values())


def family_for(type_iri: str, *, using: str | None = None) -> Family | None:
    """The family whose prefix `type_iri` falls under (the longest, should
    prefixes overlap), ``None`` for none."""
    best = None
    for family in all_families(using=using):
        if type_iri.startswith(family.prefix) and (
            best is None or len(family.prefix) > len(best.prefix)
        ):
            best = family
    return best


def serves(family: Family, label: str | None) -> bool:
    """Whether `family` is served in the API version `label`: it names no
    versions, or names `label`. An unversioned API (``None``) is served only
    families naming no versions."""
    return family.versions is None or (label is not None and label in family.versions)


def definition_for(type_uri: str, *, using: str | None = None):
    """The stored ``TypeDefinition`` resource defining `type_uri` (the
    lowest key, should there be several), ``None`` for none (or no such
    type yet). The database finds the candidates by their content's
    ``type_uri``; each is compared here too, since MariaDB compares a JSON
    string under the column's collation, which may ignore case."""
    from scrud_django.models import Resource, ResourceType
    from scrud_django.rows import unsorted

    types = ResourceType.objects.using(_types_db(using))
    definition_type = types.filter(type_uri=TYPE_DEFINITION_TYPE_URI).first()
    if definition_type is None:
        return None
    resources = Resource.objects.using(_resources_db(using))
    candidates = unsorted(
        resources.filter(resource_type=definition_type, content__type_uri=type_uri)
    )
    exact = [
        candidate
        for candidate in candidates
        if isinstance(candidate.content, dict)
        and candidate.content.get("type_uri") == type_uri
    ]
    return min(exact, key=lambda candidate: candidate.pk, default=None)


def _fixed(slug: str) -> bool:
    """Whether a fixed route serves `slug` (`core.urls.fixed_slugs`,
    `ui.reserved_slugs`): no family type has it."""
    from scrud_django import ui
    from scrud_django.core.urls import fixed_slugs

    return slug in fixed_slugs() or slug in ui.reserved_slugs()


def served_family_type(slug: str, *, label: str | None, using: str | None = None):
    """The latest ``ResourceType`` row for `slug`, if its IRI falls under a
    family that `serves` `label`, code has not claimed it
    (`registration.code_claimed`: the code-declared type wins), a stored
    ``TypeDefinition`` defines it (only definitions under a family are
    served: a row with none is not), `slug` is not one a fixed route serves
    (`core.urls.fixed_slugs`, `ui.reserved_slugs`) and its definition's
    ``served`` names `label` or ``"*"``; else ``None``. The slug matches
    exactly, whatever the column's collation. Uncached."""
    from scrud_django.models import ResourceType
    from scrud_django.registration import code_claimed, latest_revision_first

    if _fixed(slug):
        return None
    rows = ResourceType.objects.using(_types_db(using))
    row = latest_revision_first(rows.filter(slug=slug)).first()
    # MySQL's and MariaDB's default collations ignore case.
    if row is None or row.slug != slug or code_claimed(row.type_uri):
        return None
    family = family_for(row.type_uri, using=using)
    if family is None or not serves(family, label):
        return None
    definition = definition_for(row.type_uri, using=using)
    content = None if definition is None else definition.content
    served = content.get("served") if isinstance(content, dict) else None
    if isinstance(served, dict) and serves_definition(family, served, label):
        return row
    return None


def serving_family_type(slug: str, *, request=None):
    """The type a family serves under `slug` in the API version being served
    (`core.versions.serving_label`; `served_family_type`), ``None`` for
    none or when the database cannot answer (`database_guarded`): what a
    lookup by slug falls back to in a version that registered no type
    under `slug` (a collection document's, say). ``None``, with no
    database read, when the API serving `request` (else any API serving
    that version) mounts no family router
    (`core.urls.mounts_family_router`)."""
    from scrud_django.core.urls import mounts_family_router
    from scrud_django.core.versions import serving_label

    label = serving_label()
    if not mounts_family_router(request, label=label):
        return None
    return database_guarded(served_family_type, None, slug, label=label)


def collection_type_for_slug(slug: str, *, request):
    """The type a collection document of `slug` describes in the API serving
    `request`, ``None`` for none: the row `registration.get_resource_type_for`
    finds when code declared it (`core.urls._code_declared`) or it falls
    under no family (`family_for`, code families first); a row under a
    family only when that API serves it there (`serving_family_type`: never
    in an API that mounts no family router, nor in a version the family or
    the type's definition does not serve). Without such a row (a version
    that registered no type under `slug`), the type a family serves under
    `slug` there."""
    from django.http import Http404

    from scrud_django.core.urls import _code_declared
    from scrud_django.registration import get_resource_type_for

    try:
        row = get_resource_type_for(slug)
    except Http404:
        row = None
    if row is not None and (
        _code_declared(row)
        or (
            code_family_for(row.type_uri) is None
            and database_guarded(family_for, None, row.type_uri) is None
        )
    ):
        return row
    return serving_family_type(slug, request=request)


def served_family_types(*, label: str | None, using: str | None = None) -> list:
    """The ``ResourceType`` row (`served_family_type`) of each type an API
    version `label` (``None``: unversioned) serves through its family
    router, one per slug, in slug order. Uncached."""
    from scrud_django.models import ResourceType

    prefixes = tuple(
        family.prefix for family in all_families(using=using) if serves(family, label)
    )
    if not prefixes:
        return []
    rows = ResourceType.objects.using(_types_db(using))
    slugs = sorted(
        {
            slug
            for slug, type_uri in rows.values_list("slug", "type_uri")
            if type_uri.startswith(prefixes)
        }
    )
    found = []
    for slug in slugs:
        row = served_family_type(slug, label=label, using=using)
        if row is not None:
            found.append(row)
    return found


# Set while a path is resolved as if no family router served it
# (`ignoring_family_routes`).
_ignoring_family_routes: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "scrud_ignoring_family_routes", default=False
)


@contextmanager
def ignoring_family_routes():
    """A block in which the family routers' path converters match nothing
    (`family_routes_ignored`), so that resolving a path finds what else the
    URLconf routes there."""
    token = _ignoring_family_routes.set(True)
    try:
        yield
    finally:
        _ignoring_family_routes.reset(token)


def family_routes_ignored() -> bool:
    """Whether a path is being resolved as if no family router served it
    (`ignoring_family_routes`)."""
    return _ignoring_family_routes.get()


def serves_definition(family: Family, served, label: str | None) -> bool:
    """Whether the API version `label` (``None``: unversioned) serves a
    type of `family` whose definition's ``served`` map is `served`: the
    family `serves` `label`, and `served` names it or ``"*"``."""
    return serves(family, label) and (
        (label is not None and label in served) or "*" in served
    )


_serials = itertools.count(1)
_serials_lock = threading.Lock()


class FamilySlug(str):
    """The slug of a type a family serves (`FamilyTypeConverter`), carrying
    the `resource_type` read for it, so that a request reads it once (the
    view reuses it: `family_type`)."""

    resource_type = None

    def __new__(cls, slug: str, resource_type):
        self = super().__new__(cls, slug)
        self.resource_type = resource_type
        return self


class FamilyTypeConverter:
    """The path converter of one API's family router: a path segment is a
    match only when it is the slug of a stored type a family serves in the
    API version `label` (``None``: an unversioned API) and no fixed route
    serves (`scrud_django.core.families.served_family_type`, which reads
    the type, uncached; a database that cannot answer matches nothing).
    Any other segment is no match (``ValueError``), so the URLconf's later
    patterns are tried; so is every segment while a path is resolved
    ignoring the family routes
    (`scrud_django.core.families.ignoring_family_routes`). ``to_python``
    gives a `FamilySlug`.

    Under ASGI Django resolves a path on the event loop, where the database
    cannot be read: every segment is then no match
    (`scrud_django.core.families.database_guarded`), so the URLconf
    answers as without families; family types are served only through the
    sync (WSGI) handler."""

    regex = "[-a-zA-Z0-9_]+"

    def __init__(self, label: str | None = None):
        self.label = label

    def to_python(self, value):
        if family_routes_ignored():
            raise ValueError("the family routes are ignored")
        if _fixed(value):
            # No database (nor savepoint) for the path of a fixed route,
            # which a URLconf may mount after the family routes (DRF's
            # types after ``scrud_django.drf.urls``).
            raise ValueError(f"a fixed route serves {value!r}")
        found = database_guarded(served_family_type, None, value, label=self.label)
        if found is None:
            raise ValueError(f"no family serves a type {value!r} here")
        return FamilySlug(value, found)

    def to_url(self, value):
        return str(value)


def register_family_converter(label: str | None) -> str:
    """Register a `FamilyTypeConverter` of the API version `label` (``None``:
    unversioned) under a name of its own (Django keeps one converter per
    name, process-wide, and the serving label is unset while a URL is
    resolved: each API's converter carries its own), and return the
    name."""
    with _serials_lock:
        serial = next(_serials)
    name = f"scrud_family_type_{serial}"
    register_converter(functools.partial(FamilyTypeConverter, label), name)
    return name
