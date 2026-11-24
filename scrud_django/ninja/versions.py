"""What a version of a scrud ninja API is built from: its context
(`ApiContext`: its label and URL namespace, which its routers link
within), its declaration (`VersionDeclaration`: its type specs and its
own-model router factories, which a later version carries forward), the
``NinjaAPI`` it is built as (`ScrudNinjaAPI`), and the wrapper that has
every route of a version answer serving its label (`serve_version`)."""

import functools
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

import ninja
from django.core.exceptions import ImproperlyConfigured
from django.urls import get_resolver

from scrud_django import reverse as scrud_reverse
from scrud_django.core import urls as core_urls
from scrud_django.core.versions import ApiVersion, serving_as
from scrud_django.registration import TypeSpec, representation_differences


@dataclass(frozen=True)
class ApiContext:
    """The API a router is built for: its version's label (`version`,
    ``None`` for an unversioned API) and the short URL namespace its routes
    are named in (`urls_namespace`, ``scrud-v1``; an outer ``include`` may
    nest it, `full_namespace`). ``api()`` always names one; ``None`` is
    only the context of a router built outside any API
    (``routers.type_router(spec)``: links reversed outside any namespace)."""

    version: str | None
    urls_namespace: str | None

    def full_namespace(self) -> str:
        """The namespace the URLconf routes this API in, outer namespaces
        included (``x:scrud-v2``): `scrud_django.core.urls.full_namespace`."""
        return core_urls.full_namespace(self.urls_namespace)

    def reverse(self, name: str, *, args=(), kwargs=None, request=None) -> str:
        """The URL of this API's route `name`, reversed within its full
        namespace only (never another API's): absolute given a `request`,
        as `scrud_django.reverse` gives it. ``NoReverseMatch`` when the API
        has no such route."""
        return scrud_reverse(
            f"{self.full_namespace()}:{name}",
            args=args or None,
            kwargs=kwargs,
            request=request,
        )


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
    until it has."""
    name = get_resolver().urlconf_name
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
    scrud_routers: Mapping[str, ninja.Router] = MappingProxyType({})

    @property
    def urls_namespace(self) -> str:
        short = self._scrud_urls_namespace
        if _urlconf_ready():
            try:
                return core_urls.full_namespace(short)
            except ImproperlyConfigured:
                # Not routed by the URLconf in use, or routed more than once
                # (scrud_django.E010, E014): the short name, as ninja names it.
                pass
        return core_urls.known_full_namespace(short)

    @urls_namespace.setter
    def urls_namespace(self, value: str) -> None:
        self._scrud_urls_namespace = value


def serve_version(api: ScrudNinjaAPI) -> None:
    """Have every URL pattern of the versioned `api` (its operations, its
    405s, its HTTP Schema Resources, its docs) answer serving its version's
    label (`scrud_django.core.versions.serving_as`). Call it after every
    other wrapping but the route marks
    (``routers.mark_core_routes``, which mark the outermost view), before
    ``api.urls`` is read."""
    label = api.scrud_version.label
    get_urls = api._get_urls

    @functools.wraps(get_urls)
    def _get_urls():
        patterns = get_urls()
        for pattern in patterns:
            pattern.callback = _serving(pattern.callback, label)
        return patterns

    api._get_urls = _get_urls


def _serving(view, label):
    @functools.wraps(view)
    def served(request, *args, **kwargs):
        with serving_as(label):
            return view(request, *args, **kwargs)

    return served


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
    version's own."""
    first: dict[str, tuple[str, TypeSpec]] = {}
    problems = []
    for label, specs in served.items():
        for spec in specs:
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


def declared_in(label: str) -> str | None:
    """The module name of the URLconf whose import built the version
    `label` last, else ``None``."""
    with _built_lock:
        return _declared_in.get(label)


def built_versions() -> Mapping[str, ScrudNinjaAPI]:
    """The last API built for each version, by label."""
    with _built_lock:
        return MappingProxyType(dict(_built))
