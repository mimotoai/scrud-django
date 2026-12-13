"""What a version of a scrud ninja API is built from: its context
(`ApiContext`: its label and URL namespace, which its routers link
within), its declaration (`VersionDeclaration`: its type specs and its
own-model router factories, which a later version carries forward), the
``NinjaAPI`` it is built as (`ScrudNinjaAPI`), and the wrapper that has
every route of a version answer serving its label (`serve_version`)."""

import functools
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields
from types import MappingProxyType

import ninja
from django.core.exceptions import ImproperlyConfigured
from django.core.validators import slug_re
from django.urls import get_resolver
from scoped_rbac import semantic

from scrud_django import reverse as scrud_reverse
from scrud_django.core import documents
from scrud_django.core import urls as core_urls
from scrud_django.core.versions import (
    LABEL_PATTERN,
    MAX_LABEL_LENGTH,
    ApiVersion,
    is_label,
    is_short_namespace,
    serving_as,
)
from scrud_django.registration import (
    _KIND_NAMES,
    TypeSpec,
    claim_router_documents,
    representation_differences,
)


@dataclass(frozen=True)
class ApiContext:
    """The API a router is built for: its version's label (`label`,
    ``None`` for an unversioned API) and the short URL namespace its routes
    are named in (`urls_namespace`, ``scrud-v1``; an outer ``include`` may
    nest it, `full_namespace`). ``api()`` always names one; ``None`` is
    only the context of an unversioned router built outside any API
    (``routers.type_router(spec)``): its routes' links are reversed as
    `scrud_django.core.urls.absolute_reverse` reverses a name given no
    namespace (within the request's first), while, once the URLconf is
    imported, its own `full_namespace` and `reverse` have no namespace to
    reverse in (``ImproperlyConfigured``).
    A version's context names a label a version could have
    (`scrud_django.core.versions.is_label`) and its short namespace
    (``is_short_namespace``: a plain non-empty ``str`` without ``:``,
    whitespace, a control character (Unicode ``Cc``), a line or paragraph
    separator, or a lone surrogate), ``ImproperlyConfigured`` otherwise:
    its links are reversed in it, never outside. An unversioned context's
    namespace is a plain ``str`` or ``None``.

    An own-model router factory registers its type's schema and JSON-LD
    context with it (`register_documents`) and links to them
    (`schema_link`, `context_link`): a version's own, or, unversioned,
    scoped-rbac's global ``semantic/`` documents."""

    label: str | None
    urls_namespace: str | None

    def __post_init__(self):
        label, namespace = self.label, self.urls_namespace
        if label is None:
            if namespace is not None and type(namespace) is not str:
                raise ImproperlyConfigured(
                    f"ApiContext(urls_namespace={namespace!r}) needs a str "
                    "namespace, or None."
                )
            return
        if not is_label(label):
            raise ImproperlyConfigured(
                f"ApiContext(label={label!r}) needs a label a version could "
                f"have: a str matching {LABEL_PATTERN.pattern} of at most "
                f"{MAX_LABEL_LENGTH} characters."
            )
        if not is_short_namespace(namespace):
            raise ImproperlyConfigured(
                f"ApiContext(label={label!r}) needs the version's "
                f"urls_namespace, a non-empty short namespace (a str without "
                f"':', whitespace, a control character, a line or paragraph "
                f"separator, or a lone surrogate), not "
                f"{namespace!r}: its links are reversed in it."
            )

    def full_namespace(self) -> str:
        """The namespace the URLconf routes this API in, outer namespaces
        included (``x:scrud-v2``): `scrud_django.core.urls.full_namespace`.
        ``ImproperlyConfigured`` when the URLconf in use routes none or
        several namespaces ending in `urls_namespace` (a version not routed,
        or routed under several: ``scrud_django.E014``; any context whose
        `urls_namespace` is ``None``); while that URLconf is still
        importing, `urls_namespace` itself."""
        return core_urls.full_namespace(self.urls_namespace)

    def reverse(self, name: str, *, args=(), kwargs=None, request=None) -> str:
        """The URL of this API's route `name`, reversed within its full
        namespace only (never another API's): absolute given a `request`,
        as `scrud_django.reverse` gives it. ``NoReverseMatch`` when the API
        has no such route; ``ImproperlyConfigured``, unlogged, when it has
        no one full namespace (`full_namespace`: not routed, or routed under
        several namespaces, ``scrud_django.E014``; no `urls_namespace`),
        where the version's own links
        (``scrud_django.core.urls.versioned_namespace``) log the same
        condition and raise ``NoReverseMatch``."""
        return scrud_reverse(
            f"{self.full_namespace()}:{name}",
            args=args or None,
            kwargs=kwargs,
            request=request,
        )

    def register_documents(
        self,
        iri: str,
        *,
        schema: documents.Document | None = None,
        context: documents.Document | None = None,
        input_schema: documents.Document | None = None,
    ) -> None:
        """Register the JSON Schema (`schema`) and JSON-LD context
        (`context`) of the type `iri` as this API generates them, and the
        JSON Schema of the body it accepts (`input_schema`: never served,
        it is what ``scrud_django.E018`` compares across versions, falling
        back to `schema`). Each is a mapping, or a callable of no
        arguments returning one, called each time it is served (and, for
        the schemas, by the system checks: ``scrud_django.W011`` when it
        raises a database error there); ``None``: none. `schema_link` and
        `context_link` name the first two. Call it from an own-model router
        factory, which ``api()`` calls with this context.

        A version's are its own (`scrud_django.core.documents`), served at
        its ``type-documents/<slug>/json-schema/`` and ``.../json-ld/``
        (``type-json-schema``, ``type-json-ld``), the slug being that of
        the prefix the router is mounted at (``"posts/"``: ``posts``;
        ``ImproperlyConfigured`` outside a factory ``api()`` calls, or for
        a prefix that is not one URL segment). Within a factory ``api()``
        calls, a context of another label than the API being built (another
        version's, or unversioned in a version) is ``ImproperlyConfigured``,
        before anything is registered. A type the version serves
        through a type spec (stored, computed or built-in) has its spec's
        documents: registering others for it is ``ImproperlyConfigured``,
        and a type spec of a type registered here is refused in the
        version after (`registration.claim_router_documents`). An
        unversioned API's are scoped-rbac's, served by its global
        ``semantic/`` routes (``scoped_rbac.semantic.register_schema(...,
        front_end="ninja")`` and ``register_context``), as before
        versions."""
        building = _building.get()
        if building is not None and building[0] != self.label:
            raise ImproperlyConfigured(
                f"ApiContext.register_documents({iri!r}): the router factory "
                f"api() is building for the API with the label "
                f"{building[0]!r} (at {building[1]!r}) registers documents "
                f"for the API with the label {self.label!r}: a factory "
                "registers documents only for the API api() calls it for, "
                "not another API's (which it would add to, or replace)."
            )
        if self.label is None:
            if schema is not None:
                semantic.register_schema(iri, schema, front_end="ninja")
            if context is not None:
                semantic.register_context(iri, context)
            return
        if building is None:
            raise ImproperlyConfigured(
                f"ApiContext.register_documents({iri!r}): the API version "
                f"{self.label!r} serves a type's documents under the slug "
                "of the router being built (call it from a router factory "
                "api() calls)."
            )
        prefix = building[1]
        slug = router_slug(prefix)
        if not slug_re.fullmatch(slug):
            raise ImproperlyConfigured(
                f"ApiContext.register_documents({iri!r}): the router at "
                f"{prefix!r} of the API version {self.label!r} has no slug "
                "of one URL segment to serve its type's documents under."
            )
        with claim_router_documents(self.label, iri):
            documents.register_documents(
                self.label,
                iri,
                slug=slug,
                schema=schema,
                context=context,
                input_schema=input_schema,
            )

    def schema_link(self, iri: str):
        """The ``@scrudful`` ``schema_link_or_func`` of the type `iri`, a
        function ``(request, obj=None)``: in a version, the URL of the
        schema it registered (`register_documents`) at its
        ``type-json-schema`` route, ``None`` when it registered none; in an
        unversioned API, scoped-rbac's global ``semantic/`` schema
        (``scoped_rbac.semantic.link_options``), as before versions."""
        return self._document_link(iri, "schema_link_or_func")

    def context_link(self, iri: str):
        """The ``@scrudful`` ``context_link_or_func`` of the type `iri`: as
        `schema_link`, of its JSON-LD context (``type-json-ld``)."""
        return self._document_link(iri, "context_link_or_func")

    def _document_link(self, iri, option):
        if self.label is None:
            return semantic.link_options(iri, front_end="ninja")[option]
        kind = _DOCUMENT_KINDS[option]
        label = self.label
        namespace = self.urls_namespace

        def link(request, obj=None):
            registered = documents.documents_for(label, iri)
            if registered is None:
                return None
            return documents.document_url(
                registered, kind, request=request, namespace=namespace
            )

        return link


#: The `documents.TypeDocuments` field each link option names.
_DOCUMENT_KINDS = {
    "schema_link_or_func": "schema",
    "context_link_or_func": "context",
}

# The label of the API whose own-model router ``api()`` is building, and
# the router's prefix (`building_router`).
_building: ContextVar[tuple[str | None, str] | None] = ContextVar(
    "scrud_building_router", default=None
)


@contextmanager
def building_router(label: str | None, prefix: str) -> Iterator[None]:
    """Within, an own-model router factory is building the router of the
    API `label` (``None``: unversioned) mounted at `prefix`, under whose
    slug `ApiContext.register_documents` serves a version's documents;
    that method refuses to register another API's documents there."""
    token = _building.set((label, prefix))
    try:
        yield
    finally:
        _building.reset(token)


#: An own-model router factory: the router of one API, built for its
#: context (`ApiContext`), so that a router carried forward to a later
#: version is built afresh for it.
RouterFactory = Callable[[ApiContext], ninja.Router]


@dataclass(frozen=True)
class VersionDeclaration:
    """What an ``api()`` was declared with, which ``api(based_on=...)``
    copies: its type specs (`types`, those passed, not the built-in or UI
    types every API serves) and its own-model routers by prefix
    (`routers`: `RouterFactory` values; an unversioned API's may be
    ``ninja.Router`` instances)."""

    types: tuple[TypeSpec, ...]
    routers: Mapping[str, RouterFactory]

    def __post_init__(self):
        object.__setattr__(self, "types", tuple(self.types))
        object.__setattr__(self, "routers", MappingProxyType(dict(self.routers)))


def _urlconf_ready() -> bool:
    """Whether the URLconf in use has finished importing (a call made while
    it imports, or before it was first imported, must not import it). Read
    from the module's namespace, as
    `scrud_django.core.urls._urlconf_importing` reads it: a URLconf that
    builds its ``urlpatterns`` in a module ``__getattr__`` is not finished
    until it has. The URLconf in use is the one `full_namespace` walks
    (`scrud_django.core.urls._resolver_in_use`: a request's own
    ``request.urlconf`` included)."""
    name = core_urls._resolver_in_use().urlconf_name
    if not isinstance(name, str):
        return True
    module = sys.modules.get(name)
    return module is not None and "urlpatterns" in vars(module)


class ScrudNinjaAPI(ninja.NinjaAPI):
    """The ``NinjaAPI`` scrud's ``api()`` builds: its version
    (`scrud_version`, ``None`` unversioned), its context (`scrud_context`),
    its declaration (`scrud_declaration`), every type spec it serves
    (`scrud_specs`, the built-in and UI types' included), and the routers it
    mounted by prefix (`scrud_routers`: each type's and each own-model
    router).

    Its ``urls_namespace`` is the full namespace the URLconf routes it in
    (``x:scrud-v2``) once the URLconf is imported, so that ninja's root and
    docs reverse it under an outer namespace, and the short name it was
    given (``scrud-v2``) while the URLconf is importing, where ninja's
    ``urls`` takes the last segment alone."""

    scrud_version: ApiVersion | None = None
    scrud_context: ApiContext
    scrud_declaration: VersionDeclaration
    scrud_specs: tuple[TypeSpec, ...] = ()
    #: Whether it serves type families (``api(families=...)``).
    scrud_families: bool = True
    #: Whether it serves ``action-policies`` (``api(action_policies=...)``).
    scrud_action_policies: bool = True
    scrud_routers: Mapping[str, ninja.Router] = MappingProxyType({})

    def add_router(self, prefix, router, **kwargs):
        """ninja's, noting the first path segment `prefix` serves
        (`scrud_django.core.urls.note_fixed_slugs`): a router added by
        code, an own-model router's included."""
        result = super().add_router(prefix, router, **kwargs)
        core_urls.note_fixed_slugs(
            self._scrud_urls_namespace, [router_slug(prefix).split("/")[0]]
        )
        return result

    @property
    def urls_namespace(self) -> str:
        short = self._scrud_urls_namespace
        if _urlconf_ready():
            try:
                return core_urls.full_namespace(short)
            except ImproperlyConfigured:
                # Not routed by the URLconf in use, or routed more than once
                # (scrud_django.E010, E014): known_full_namespace(short)
                # below, the answer full_namespace cached for it under this
                # URLconf, else the short name, as ninja names it.
                pass
        return core_urls.known_full_namespace(short)

    @urls_namespace.setter
    def urls_namespace(self, value: str) -> None:
        self._scrud_urls_namespace = value

    def get_openapi_schema(self, *, path_prefix=None, path_params=None):
        """ninja's OpenAPI document, with ``deprecated: true`` on every
        operation of a deprecated version."""
        schema = super().get_openapi_schema(
            path_prefix=path_prefix, path_params=path_params
        )
        if self.scrud_version is not None and self.scrud_version.deprecated:
            for item in schema["paths"].values():
                for operation in item.values():
                    # A path item's operations carry "responses"; its other
                    # keys (shared parameters, a summary) are not operations.
                    if isinstance(operation, dict) and "responses" in operation:
                        operation["deprecated"] = True
        return schema


def serve_version(api: ScrudNinjaAPI) -> None:
    """Have every URL pattern of the versioned `api` (its operations, its
    405s, its HTTP Schema Resources, its docs) answer serving its version's
    label (`scrud_django.core.versions.serving_as`), and, when the version
    is deprecated, carrying its ``Deprecation``, ``Sunset`` and ``Link``
    headers (`ApiVersion.headers`). Call it after every other wrapping but
    the route marks (``routers.mark_core_routes``, which mark the outermost
    view), before ``api.urls`` is read.

    Not covered: Django's 404 for a path that matches no route of the
    version, and an exception that escapes as a 500 outside DEBUG: neither
    reaches a pattern's callback as a return value."""
    version = api.scrud_version
    label = version.label
    headers = version.headers()
    get_urls = api._get_urls

    @functools.wraps(get_urls)
    def _get_urls():
        patterns = get_urls()
        for pattern in patterns:
            pattern.callback = _serving(pattern.callback, label, headers)
        return patterns

    api._get_urls = _get_urls


def _serving(view, label, headers):
    @functools.wraps(view)
    def served(request, *args, **kwargs):
        with serving_as(label):
            response = view(request, *args, **kwargs)
        for name, value in headers:
            _add_header(response, name, value)
        return response

    return served


def _add_header(response, name, value):
    """Set the header `name` on `response`; a ``Link`` is appended, with
    ``", "``, to the relations it already carries."""
    if name == "Link" and response.headers.get("Link"):
        value = f"{response.headers['Link']}, {value}"
    response.headers[name] = value


def router_slug(prefix: str) -> str:
    """The slug an own-model router mounted at `prefix` serves
    (``"posts/"``: ``"posts"``)."""
    return prefix.strip("/")


def slug_conflicts(
    specs: Iterable[TypeSpec], routers: Mapping[str, object]
) -> list[str]:
    """What one version serves twice: a slug served by two of its type
    `specs`, an own-model router (by its prefix, `router_slug`) or a route
    of scrud's own (``api.RESERVED_SLUGS``); and a type IRI served under
    two slugs. One sentence each, in declaration order."""
    from scrud_django.ninja.api import RESERVED_SLUGS

    problems = []
    servers: dict[str, list[str]] = {}
    for slug in RESERVED_SLUGS:
        servers[slug] = ["scrud's own routes"]
    iri_slugs: dict[str, list[str]] = {}
    for spec in specs:
        servers.setdefault(spec.slug, []).append(f"the type {spec.resource_type_uri}")
        iri_slugs.setdefault(spec.resource_type_uri, []).append(spec.slug)
    for prefix in routers:
        slug = router_slug(prefix)
        if slug:
            servers.setdefault(slug, []).append(f"the router at {prefix!r}")
    for slug, names in servers.items():
        if len(names) > 1:
            problems.append(f"the slug {slug!r} is served by {' and '.join(names)}")
    for iri, slugs in iri_slugs.items():
        if len(set(slugs)) > 1:
            problems.append(
                f"the type {iri} is served under the slugs "
                f"{', '.join(repr(slug) for slug in slugs)}"
            )
    return problems


def representation_conflicts(served: Mapping[str, Iterable[TypeSpec]]) -> list[str]:
    """The stored types several API versions serve with different specs:
    `served` maps each version's label to the specs it serves (in order).
    A stored (json) type's representation is its stored document, the same
    in every version: a version may serve it under a slug of its own
    (`TypeSpec.with_slug`), include it or omit it, nothing else
    (`scrud_django.registration.representation_differences`). One sentence
    for each version whose spec differs from the first version's serving
    the type, in order; a computed type's representation is each
    version's own. A type IRI served as a stored type by one version and
    as a computed type by another is one sentence too, for each version
    whose kind differs from the first version's: every version's
    registration writes its documents into the one ``ResourceType`` row of
    the IRI, so the stored type's writes would be checked against the
    computed type's schema. (Both are refused when the type is
    registered, ``scrud_django.registration.TypeSpec.register``: this sees
    them only should that check have been bypassed.)"""
    first_kind: dict[str, tuple[str, str]] = {}
    first: dict[str, tuple[str, TypeSpec]] = {}
    problems = []
    for label, specs in served.items():
        for spec in specs:
            iri = spec.resource_type_uri
            kind_label, kind = first_kind.setdefault(iri, (label, spec.kind))
            if kind != spec.kind and kind_label != label:
                problems.append(
                    f"the type {iri} is served as a {_KIND_NAMES[kind]} type by "
                    f"the API version {kind_label!r} and as a "
                    f"{_KIND_NAMES[spec.kind]} type by {label!r}, and every "
                    "version's registration writes its documents into the one "
                    "ResourceType row of the IRI"
                )
            if spec.kind != "json":
                continue
            earlier = first.setdefault(spec.resource_type_uri, (label, spec))
            if earlier[0] == label:
                continue
            differing = representation_differences(earlier[1], spec)
            if differing:
                problems.append(
                    f"the stored type {spec.resource_type_uri} is served by "
                    f"the API versions {earlier[0]!r} and {label!r} with "
                    f"different {', '.join(differing)}"
                )
    return problems


# The URLconf (its module name) importing when each version's API was
# built, by label (``None``: built outside a URLconf's import), and the
# last API built for each label.
_declared_in: dict[str, str | None] = {}
_built: dict[str, ScrudNinjaAPI] = {}
_built_lock = threading.Lock()


def note_built(api: ScrudNinjaAPI) -> None:
    """Note that `api`, a versioned API, was built, and in which URLconf's
    import (`declared_in`)."""
    resolver = get_resolver()
    name = resolver.urlconf_name
    importing = isinstance(name, str) and core_urls._urlconf_importing(resolver)
    with _built_lock:
        label = api.scrud_version.label
        _declared_in[label] = name if importing else None
        _built[label] = api


@dataclass(frozen=True)
class ServedSet:
    """What a version serves, which fixes its declaration for the process
    (`declare_served`): its types' IRIs by slug (`types`: the built-in and
    UI types' included), its own-model routers' prefixes (`routers`), its
    `ApiVersion` (`api_version`: its namespace and deprecation) and its
    OpenAPI ``info.version`` (`openapi_version`)."""

    types: Mapping[str, str]
    routers: frozenset[str]
    api_version: ApiVersion | None = None
    openapi_version: object = None

    def __post_init__(self):
        object.__setattr__(self, "types", MappingProxyType(dict(self.types)))
        object.__setattr__(self, "routers", frozenset(self.routers))


# The served set each version was first declared with, by label
# (`declare_served`), the lock each version's build holds and the thread
# holding it (`building_version`).
_served: dict[str, ServedSet] = {}
_build_locks: dict[str, threading.Lock] = {}
_build_owners: dict[str, int] = {}


@contextmanager
def building_version(label: str) -> Iterator[None]:
    """Within, the version `label` is being built: one build of a label at
    a time, whole (its declaration checked and recorded, its registrations,
    its routers' factories), so that two URLconfs building it concurrently
    cannot interleave; another thread waits for it. Not re-entrant: within
    a build of `label`, building it again, directly (a router factory of
    its own) or through another label's build, is ``ImproperlyConfigured``,
    before its served set is checked or anything of it is registered, so
    that no build of a label but the outermost resets it
    (``scrud_django.ninja.api``)."""
    me = threading.get_ident()
    with _built_lock:
        if _build_owners.get(label) == me:
            raise ImproperlyConfigured(
                f"The API version {label!r} is built again within its own "
                "build (a router factory of it building it): a label is "
                "built by one api() call at a time, whole. Build it once, "
                "or give the other API a label of its own."
            )
        lock = _build_locks.setdefault(label, threading.Lock())
    with lock:
        with _built_lock:
            _build_owners[label] = me
        try:
            yield
        finally:
            with _built_lock:
                del _build_owners[label]


def check_served(label: str, served: ServedSet) -> ServedSet | None:
    """The served set the version `label` was declared with before in this
    process (`declare_served`), else ``None``; ``ImproperlyConfigured``
    when it differs from `served`, naming what is added and removed, or
    the fields of the version that differ: every API built for a label
    routes the same version, whose registrations (its types' hooks among
    them) and deprecation each of them reads, so building it with fewer
    types or routers would leave another URLconf's routes of the others
    served without them. Nothing is changed."""
    with _built_lock:
        earlier = _served.get(label)
    if earlier is None or earlier == served:
        return earlier

    def pairs(types):
        return {f"{slug!r} ({iri})" for slug, iri in types.items()}

    old_types, new_types = pairs(earlier.types), pairs(served.types)
    changes = [
        f"{what} {sorted(found)}"
        for what, found in (
            ("types added:", new_types - old_types),
            ("types removed:", old_types - new_types),
            ("routers added:", served.routers - earlier.routers),
            ("routers removed:", earlier.routers - served.routers),
        )
        if found
    ]
    old_version, new_version = earlier.api_version, served.api_version
    changes.extend(
        f"{field.name}: {getattr(old_version, field.name)!r} -> "
        f"{getattr(new_version, field.name)!r}"
        for field in fields(ApiVersion)
        if getattr(old_version, field.name) != getattr(new_version, field.name)
    )
    if earlier.openapi_version != served.openapi_version:
        changes.append(
            f"version (OpenAPI info.version): {earlier.openapi_version!r} -> "
            f"{served.openapi_version!r}"
        )
    raise ImproperlyConfigured(
        f"The API version {label!r} is declared again otherwise than it was "
        f"declared in this process ("
        f"{'; '.join(changes)}). A label's declaration is fixed for the "
        "process: every API built for it serves the same version, whose "
        "registrations they all read. Declare it alike wherever it is "
        "built, or give the other declaration a label of its own."
    )


def declare_served(label: str, served: ServedSet) -> None:
    """Record `served` as what the version `label` serves, unless it was
    declared before (`check_served` refused another served set): once its
    build succeeded (``api()``), so that a failed build declares
    nothing."""
    with _built_lock:
        _served.setdefault(label, served)


def _forget_version(label: str) -> None:
    """Forget the version `label`'s declaration and last build
    (``scrud_django.ninja.api``'s reset: a test's, or a failed first
    build's)."""
    with _built_lock:
        _served.pop(label, None)
        _built.pop(label, None)
        _declared_in.pop(label, None)


def declared_in(label: str) -> str | None:
    """The module name of the URLconf whose import built the version
    `label` last, else ``None``."""
    with _built_lock:
        return _declared_in.get(label)


def built_versions() -> Mapping[str, ScrudNinjaAPI]:
    """The last API built for each version, by label."""
    with _built_lock:
        return MappingProxyType(dict(_built))
