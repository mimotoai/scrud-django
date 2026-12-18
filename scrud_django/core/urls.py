"""Links without DRF: the absolute URL of a named route, and where each
type's API routes are (`note_api_routes`, `api_route_name`, `api_reverse`).
A link of an API version is reversed within that version alone
(`versioned_namespace`); a failure is logged on ``scrud_django.urls``."""

import logging
import sys
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from django.core.exceptions import ImproperlyConfigured
from django.urls import NoReverseMatch, URLResolver, get_resolver, get_urlconf
from django.urls import reverse as path_reverse

from scrud_django import reverse
from scrud_django.core.versions import (
    ApiVersion,
    serving_label,
    version_for_namespace,
    versions,
)

logger = logging.getLogger("scrud_django.urls")

# The slugs of the types whose API routes a front end built, by the URL
# namespace it named them in (``None``: none, as DRF's registration names
# them), in the order they were noted.
_api_routes: dict[str | None, dict[str, None]] = {}
_api_routes_lock = threading.Lock()

#: The slugs no type may have: the first path segment of the routes of a
#: scrud API that are not a type's: the service catalog (``services/``),
#: scoped-rbac's (``roles/``, ``role-assignments/``, ``user-rbac-policy/``,
#: and its HSR route ``_hsr/``), the collection documents' (the ninja
#: front end's ``routers.COLLECTION_ROUTES``) and an API version's own
#: documents' (``type-documents/``, ``routers.type_documents_router``).
#: Public as ``scrud_django.ninja.api.RESERVED_SLUGS``; kept here so that
#: the core refuses them too (a ``TypeDefinition``'s slug).
RESERVED_SLUGS = frozenset(
    {
        "services",
        "roles",
        "role-assignments",
        "user-rbac-policy",
        "_hsr",
        "collections-json-schema",
        "collections-json-ld",
        "type-documents",
    }
)

# The first path segments code-declared routes serve (type slugs, own-model
# router prefixes, scrud's own routes), by API (its URL namespace, ``None``
# when it has none).
_fixed_slugs: dict[str | None, set[str]] = {}

# The APIs that mount a family router (`note_family_api`): their URL
# namespace (short, as given) and API version label (``None``: unversioned).
_family_apis: dict[str | None, str | None] = {}

#: The kinds of a type's API routes: its list (``<slug>-list``) and its
#: items' (``<slug>-detail``).
ROUTE_KINDS = ("list", "detail")


def note_api_routes(slugs: Iterable[str], *, namespace: str | None) -> None:
    """Note that a front end built the API routes of the types `slugs`,
    named ``<slug>-list`` and ``<slug>-detail`` in the URL namespace
    `namespace` (``None``: outside any, as DRF's registration names them;
    scrud's ninja ``api()``: its ``urls_namespace``), so that
    `api_route_name` looks for a type's routes there too. The URLconf
    serving a request decides which of them it routes."""
    slugs = list(slugs)
    with _api_routes_lock:
        noted = _api_routes.setdefault(namespace, {})
        for slug in slugs:
            noted[slug] = None


def note_fixed_slugs(api_key: str | None, slugs: Iterable[str]) -> None:
    """Note the first path segments (`slugs`) a code-declared route of the
    API `api_key` (its URL namespace) serves: a type's slug, an own-model
    router's prefix, one of scrud's own routes. A route that serves any
    first segment (a family router mounted at ``""``) is not noted."""
    slugs = [slug for slug in slugs if slug]
    with _api_routes_lock:
        _fixed_slugs.setdefault(api_key, set()).update(slugs)


def note_family_api(api_key: str | None, label: str | None) -> None:
    """Note that the API named `api_key` (its URL namespace, ``None`` for
    DRF's un-namespaced API) mounts a family router, serving the families of
    the API version `label` (``None``: unversioned)."""
    with _api_routes_lock:
        _family_apis[api_key] = label


def family_apis() -> tuple[tuple[str | None, str | None], ...]:
    """``(namespace, label)`` of each API noted to mount a family router
    (`note_family_api`), in the order noted."""
    with _api_routes_lock:
        return tuple(_family_apis.items())


def mounts_family_router(request=None, *, label: str | None) -> bool:
    """Whether the API serving `request` mounts a family router: given a
    request resolved in a noted API (`serving_api_namespace`), whether that
    API (its URL namespace, ``None`` for DRF's) is among `family_apis`'.
    Otherwise (no request, or one no API serves), whether any API noted
    there serves the API version `label` (``None``: an unversioned one), so
    that a lookup without a request cannot tell two unversioned APIs apart.
    A lookup of a family type in an API that mounts no family router
    (``api(families=False)``) is never made: that API serves, lists and
    links no family type. Reads no database."""
    noted = family_apis()
    serving = serving_api_namespace(request)
    if serving is not _NO_API:
        return any(namespace == serving for namespace, _ in noted)
    return any(noted_label == label for _, noted_label in noted)


def fixed_slugs() -> frozenset[str]:
    """The first path segments code-declared routes serve, of every API
    (`note_fixed_slugs`)."""
    with _api_routes_lock:
        return frozenset(slug for noted in _fixed_slugs.values() for slug in noted)


def api_namespaces() -> tuple[str | None, ...]:
    """The URL namespaces a front end named a type's API routes in
    (`note_api_routes`), in the order they were first noted (``None``:
    outside any)."""
    with _api_routes_lock:
        return tuple(_api_routes)


#: `api_slugs`' default: the slugs noted in any namespace.
_ANY_NAMESPACE = object()


def api_slugs(*, namespace=_ANY_NAMESPACE) -> tuple[str, ...]:
    """The slugs of the types whose API routes a front end built
    (`note_api_routes`), each once, in the order they were first noted: in
    any namespace, or, given a `namespace`, in that one alone (``None``:
    outside any, as DRF's registration names them)."""
    with _api_routes_lock:
        if namespace is not _ANY_NAMESPACE:
            return tuple(_api_routes.get(namespace, ()))
        found = {}
        for noted in _api_routes.values():
            found.update(noted)
        return tuple(found)


def api_route_name(
    slug: str, kind: Literal["list", "detail"], *, request=None, namespace=None
) -> str | None:
    """The name of the API route of the type `slug` of `kind` (``"list"``:
    ``<slug>-list``; ``"detail"``: ``<slug>-detail``, reversed with one
    key) in the URLconf serving the request: the bare name when it
    reverses (DRF's registration, or a route named so by hand), else the
    first noted namespace's (`api_namespaces`: scrud's ninja ``api()``'s
    ``"<namespace>:<slug>-<kind>"``) that does; ``None`` when none does.
    Given a `request` an API serves (`serving_api_namespace`: resolved in a
    noted namespace, DRF's included, outside any), that API's route alone is
    looked for (R5): an answer it computes links to its own routes, never
    another API's (``None`` when it has none), at the full namespace the
    request was resolved in, outer ones included (``x:scrud-v2:<slug>-<kind>``
    for a request at ``/x/v2/...``). A request no API serves (a
    UI page's, the studio's, or one not resolved) looks as without one, or
    in `namespace` when given.

    `namespace` names the API to look in when no API serves the request
    (the UI's: `scrud_django.ui.conf.ui_namespace`). An API version's
    (`versioned_namespace`: its short or full namespace) is looked in
    alone, at its full namespace (``"x:scrud-v2:<slug>-<kind>"``, else
    ``None``): never another version's route, nor a global one. Any other
    is looked in after the bare name, before the other noted namespaces,
    which never include a version's: a version's route is found by naming
    the version, never by trying each (``None`` otherwise).

    A name found is only where the route is: whether its view is one scrud
    built is its mark's to say (`scrud_django.core.types.route_authorization`).
    Without a request an API serves, a namespace an outer ``include``
    nests an unversioned API's in is not looked in. ``ValueError`` for
    another `kind`."""
    if kind not in ROUTE_KINDS:
        raise ValueError(f"api_route_name: {kind!r} is not one of {ROUTE_KINDS}.")
    name = f"{slug}-{kind}"
    args = ("key",) if kind == "detail" else ()
    serving = serving_api_namespace(request)
    if serving is not _NO_API:
        # An API's routes are named in the full namespace the request was
        # resolved in, outer ones included (``x:scrud-v2``, ``a:b:inner``).
        qualified = (
            name if serving is None else f"{request.resolver_match.namespace}:{name}"
        )
        return qualified if _reverses(qualified, args) else None
    if namespace:
        try:
            versioned = versioned_namespace(namespace=namespace)
        except NoReverseMatch:  # logged: the version is not routed once
            return None
        if versioned is not None:
            qualified = f"{versioned[1]}:{name}"
            return qualified if _reverses(qualified, args) else None
    if _reverses(name, args):
        return name
    if namespace and _reverses(f"{namespace}:{name}", args):
        return f"{namespace}:{name}"
    # Reversing imported the URLconf, which builds (and notes) its APIs:
    # the namespaces are read after it. A version's is never tried: its
    # routes are found by naming it, never by trial.
    for namespace in api_namespaces():
        if (
            namespace
            and version_for_namespace(namespace) is None
            and _reverses(f"{namespace}:{name}", args)
        ):
            return f"{namespace}:{name}"
    return None


#: What `serving_api_namespace` answers for a request no API serves.
_NO_API = object()


def serving_api_namespace(request):
    """The noted API namespace (`api_namespaces`) `request` was resolved in:
    a ninja ``api()``'s ``urls_namespace``, or ``None`` for a route outside
    any namespace once DRF's registration noted that (``None``) one;
    `_NO_API` for a request resolved elsewhere (the UI's ``scrud_ui``, the
    studio's ``scrud-studio``, a namespace no API noted) or not resolved.
    Noted names are short; an API nested under outer includes resolves in
    ``outer:inner``, so the last segment is the one compared."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        return _NO_API
    namespace = getattr(match, "namespace", "") or None
    if namespace is None:
        return None if None in api_namespaces() else _NO_API
    short = namespace.rpartition(":")[2]
    return short if short in api_namespaces() else _NO_API


def _namespace_counts(patterns, outer="", counts=None):
    """How many includes of the URL `patterns` (walked recursively) are named
    each namespace, qualified by the namespaces they are nested in
    (``outer:inner``), as Django reverses them."""
    counts = {} if counts is None else counts
    for entry in patterns:
        if not isinstance(entry, URLResolver):
            continue
        namespace = outer
        if entry.namespace:
            namespace = f"{outer}:{entry.namespace}" if outer else entry.namespace
            counts[namespace] = counts.get(namespace, 0) + 1
        _namespace_counts(entry.url_patterns, namespace, counts)
    return counts


# The resolver the answers below were found in, and them by short name.
_full_cache: tuple[object, dict[str, str]] | None = None
_full_lock = threading.Lock()


def _urlconf_importing(resolver) -> bool:
    """Whether the resolver's URLconf module is imported but not finished
    (it has no ``urlpatterns`` yet): a call made from inside it. Read from
    the module's namespace, not with ``getattr``: a URLconf that builds its
    ``urlpatterns`` in a module ``__getattr__`` on first use is not
    finished until it has, and asking it would build it again."""
    name = resolver.urlconf_name
    if not isinstance(name, str):
        return False
    module = sys.modules.get(name)
    return module is not None and "urlpatterns" not in vars(module)


def _resolver_in_use():
    """The resolver of the URLconf in use, the one Django's ``reverse``
    reads: the request's (``request.urlconf``, which the handler sets with
    ``set_urlconf``) while one is served, else ``ROOT_URLCONF``'s."""
    return get_resolver(get_urlconf())


def full_namespace(short: str) -> str:
    """The full namespace (``outer:inner``) the short API namespace `short`
    is routed in by the URLconf in use (`_resolver_in_use`: a request's
    own ``request.urlconf`` included), found by walking it. Answers are
    cached per resolver, so a swapped ``ROOT_URLCONF`` (or a request routed
    by another URLconf) is walked afresh. A
    call made while the URLconf is still importing answers `short` and
    caches nothing. ``ImproperlyConfigured`` when none or several routed
    namespaces end in `short`."""
    global _full_cache
    resolver = _resolver_in_use()
    if _urlconf_importing(resolver):
        return short
    with _full_lock:
        if _full_cache is None or _full_cache[0] is not resolver:
            _full_cache = (resolver, {})
        found = _full_cache[1].get(short)
    if found is not None:
        return found
    matches = [
        full
        for full in _namespace_counts(resolver.url_patterns)
        if full.rpartition(":")[2] == short
    ]
    if len(matches) != 1:
        raise ImproperlyConfigured(
            f"The URLconf routes {len(matches)} namespaces ending in "
            f"{short!r} ({matches}); expected exactly one."
        )
    with _full_lock:
        if _full_cache is not None and _full_cache[0] is resolver:
            _full_cache[1][short] = matches[0]
    return matches[0]


def known_full_namespace(short: str) -> str:
    """The answer `full_namespace` cached for `short` under the URLconf in
    use, else `short`. It never walks the URLconf."""
    with _full_lock:
        cache = _full_cache
    if cache is not None and cache[0] is _resolver_in_use():
        return cache[1].get(short, short)
    return short


def _reverses(name, args) -> bool:
    try:
        path_reverse(name, args=args)
    except NoReverseMatch:
        return False
    return True


def api_reverse(
    slug: str,
    kind: Literal["list", "detail"],
    *,
    args=(),
    kwargs=None,
    request=None,
    namespace=None,
) -> str:
    """The URL path of the API route of the type `slug` of `kind`
    (`api_route_name`: the API serving `request` first, else the one
    `namespace` names), reversed with `args` or `kwargs`, as ``reverse``
    gives it. ``NoReverseMatch`` when the URLconf routes none."""
    name = api_route_name(slug, kind, request=request, namespace=namespace)
    if name is None:
        raise NoReverseMatch(
            f"The URLconf routes no {kind} of the type {slug!r} "
            f"({slug}-{kind}, in no namespace or a noted API's)."
        )
    return path_reverse(name, args=args or None, kwargs=kwargs)


def versioned_namespace(
    request=None, namespace: str | None = None
) -> tuple[ApiVersion, str] | None:
    """``(version, full namespace)`` of the API version links are reversed
    in for `request`, else for `namespace`; ``None`` for no version (an
    unversioned API's namespace, another, or none).

    A request resolved under a namespace whose last segment is a version's
    (`scrud_django.core.versions.version_for_namespace`) is in that version,
    at the full namespace it was resolved under, outer ones included
    (``x:scrud-v2``: where the request came in, so a link never leaves it).
    Without one, `namespace` is looked up likewise: a qualified name is kept
    as it is; a short one (``scrud-v2``) is mapped through `full_namespace`,
    exactly the one namespace the URLconf routes it in. ``NoReverseMatch``
    (logged at ERROR on ``scrud_django.urls``) when the URLconf routes that
    short name in none, or in several (``scrud_django.E014``).

    Neither naming a version, the work in hand's (`serving_label`: the UI's
    pages run as the version the UI binds to) is used when no API serves
    `request` (`serving_api_namespace`: a UI page's, the studio's, none) and
    no `namespace` is given: what such a request links to is in the
    version it reads through, never in whichever one a fallback finds."""
    match = getattr(request, "resolver_match", None)
    resolved = getattr(match, "namespace", "") or None
    given = namespace
    namespace = resolved or namespace
    version = None
    if namespace:
        version = version_for_namespace(namespace.rpartition(":")[2])
    if version is None:
        label = serving_label()
        if label is None or given or serving_api_namespace(request) is not _NO_API:
            return None
        version = versions().get(label)
        if version is None:
            return None
        namespace = version.urls_namespace
        resolved = None
    if resolved or ":" in namespace:
        return version, namespace
    short = namespace.rpartition(":")[2]
    try:
        return version, full_namespace(short)
    except ImproperlyConfigured as exc:
        logger.error(
            "No link of the API version %r can be reversed: %s", version.label, exc
        )
        raise NoReverseMatch(str(exc)) from exc


def _reverse_in_version(version, full, names, *, args, kwargs, request, probe=False):
    """The URL of the first of `names` the API version `version` routes
    (within its full namespace `full` only); ``NoReverseMatch`` (logged at
    ERROR, unless `probe`) when it routes none: a link of a version never
    points into another, nor at a global name."""
    error = None
    for name in names:
        qualified = name if ":" in name else f"{full}:{name}"
        try:
            return reverse(qualified, args=args or None, kwargs=kwargs, request=request)
        except NoReverseMatch as exc:
            error = exc
    if probe:
        raise error
    logger.error(
        "The API version %r (namespace %r) routes no %s: a link of a version "
        "is reversed within it alone, never another version's or a global "
        "route.",
        version.label,
        full,
        " or ".join(repr(name) for name in names),
    )
    raise error


def absolute_reverse(name, *, args=(), kwargs=None, request=None, namespace=None):
    """The URL of the route `name`: absolute when given a `request`, as DRF's
    ``reverse`` gives it (`scrud_django.reverse`, which mirrors it): through
    the request's versioning scheme when it has one (a DRF request of a
    versioned view), the request's ``?format=`` override kept.

    A request resolved under a URL namespace (a ninja API's
    ``urls_namespace``) reverses `name` within it first, so links point at the
    API that served the request; a name the namespace lacks, or a request
    without a namespace, reverses globally. `namespace` is the namespace to
    reverse within first when there is no request resolved under one: a link
    an API describes without a request (scrudful's HTTP Schema Resource,
    built in its describe mode) points at that API's routes.

    A name neither reverses within is reversed within each namespace an
    API's routes are named in (`api_namespaces`), in turn, unless an API
    serves the request (`serving_api_namespace`, DRF's routes outside any
    namespace included) or the `namespace` given is a noted one, by its
    last segment (an API nested in outer namespaces describes its links in
    its full one) (``NoReverseMatch`` then: a link always points at the API
    that served the request, never into another): a UI page (resolved in the UI's
    namespace) or a request with no route links to the API that routes the
    name, a ninja ``api()``'s in a ninja-only project. An API version's
    namespace is never among them: a version's links are reversed within it
    alone, by naming it (`namespace`, or the work in hand's version,
    `versioned_namespace`), never found by trying each. A request resolved
    outside any namespace counts as DRF's API once DRF's registration noted
    it (``None``), so an app's own un-namespaced view that is no API gets no
    fallback either: a name only a ninja API routes raises there. Falling
    back from the namespace to the bare name is logged at DEBUG on
    ``scrud_django.urls``.

    Within an API version (`versioned_namespace` of the request's
    namespace, else of `namespace`: a short name mapped to its full one),
    `name` is reversed within the version's full namespace only, with no
    fallback: ``NoReverseMatch``, logged at ERROR, when the version does not
    route it."""
    return _absolute_reverse(
        name, args=args, kwargs=kwargs, request=request, namespace=namespace
    )


def _absolute_reverse(name, *, args, kwargs, request, namespace, probe=False):
    """`absolute_reverse`; with `probe`, only whether `name` reverses: the
    path is reversed (`request` is read for where it was resolved, never
    for its host) and a version routing no `name` is not logged at ERROR."""
    versioned = versioned_namespace(request, namespace)
    link_request = None if probe else request
    if versioned is not None:
        return _reverse_in_version(
            *versioned,
            (name,),
            args=args,
            kwargs=kwargs,
            request=link_request,
            probe=probe,
        )
    match = getattr(request, "resolver_match", None)
    namespace = getattr(match, "namespace", "") or namespace
    if namespace and ":" not in name:
        try:
            return reverse(
                f"{namespace}:{name}",
                args=args or None,
                kwargs=kwargs,
                request=link_request,
            )
        except NoReverseMatch:
            logger.debug(
                "%r is not a route of the namespace %r: reversing the bare name.",
                name,
                namespace,
            )
    try:
        return reverse(name, args=args or None, kwargs=kwargs, request=link_request)
    except NoReverseMatch as error:
        namespaces = api_namespaces()
        if (
            ":" in name
            or (namespace and namespace.rpartition(":")[2] in namespaces)
            or serving_api_namespace(request) is not _NO_API
        ):
            raise
        for api_namespace in namespaces:
            if not api_namespace or version_for_namespace(api_namespace) is not None:
                continue
            try:
                return reverse(
                    f"{api_namespace}:{name}",
                    args=args or None,
                    kwargs=kwargs,
                    request=link_request,
                )
            except NoReverseMatch:
                pass
        raise error


def first_absolute_reverse(
    names, *, args=(), kwargs=None, request=None, namespace=None
):
    """`absolute_reverse` of the first of `names` the serving namespace (the
    request's, else `namespace`) has, else of the first reversible globally:
    a route two front ends name differently (DRF's ``role-list``,
    scoped-rbac's ninja ``scoped-rbac-role-list``) points at the API that
    served the request. ``NoReverseMatch`` when none reverses (or there is
    none); a bare string (one name, not a sequence of them) is a
    ``TypeError``. Within an API version, as `absolute_reverse`: the first
    of `names` the version routes, with no global fallback (``NoReverseMatch``
    logged at ERROR when it routes none); falling back to the bare names is
    logged at DEBUG."""
    if isinstance(names, str):
        raise TypeError(
            f"first_absolute_reverse takes a sequence of names, not {names!r}."
        )
    names = tuple(names)
    versioned = versioned_namespace(request, namespace)
    if versioned is not None:
        if not names:
            raise NoReverseMatch(f"None of {names!r} is a route.")
        return _reverse_in_version(
            *versioned, names, args=args, kwargs=kwargs, request=request
        )
    match = getattr(request, "resolver_match", None)
    serving = getattr(match, "namespace", "") or namespace
    error = NoReverseMatch(f"None of {names!r} is a route.")
    if serving:
        for name in names:
            try:
                return reverse(
                    f"{serving}:{name}",
                    args=args or None,
                    kwargs=kwargs,
                    request=request,
                )
            except NoReverseMatch as exc:
                error = exc
        logger.debug(
            "None of %r is a route of the namespace %r: reversing the bare names.",
            names,
            serving,
        )
    for name in names:
        try:
            return reverse(name, args=args or None, kwargs=kwargs, request=request)
        except NoReverseMatch as exc:
            error = exc
    raise error


#: The route names of the family router (``scrud_django.ninja.families``),
#: by kind: a family type's list (reversed with ``type_slug``) and its
#: items' (with ``type_slug`` and the item's key, ``slug``).
FAMILY_ROUTES = {"list": "family-list", "detail": "family-detail"}

#: The path parameter of a family route naming its type: what tells a
#: resolved match is a family route (a code type slugged ``family`` has
#: routes named as `FAMILY_ROUTES` too).
FAMILY_TYPE_KWARG = "type_slug"


def type_reverse(
    resource_type,
    kind: Literal["list", "detail"],
    *,
    key=None,
    request=None,
    namespace=None,
) -> str:
    """The URL of `resource_type`'s API route of `kind` (absolute when given
    a `request`; ``"detail"``: of its item `key`), as `absolute_reverse`
    links: in the API serving `request` (else the one `namespace` names),
    within an API version that version's alone.

    A type code declared (`_code_declared`), or one no family serves, has
    its own route (``<slug>-<kind>``, `scrud_django.core.types.route_name`:
    the slug the serving version serves it under), its links exactly those
    its own route gives (its ``NoReverseMatch`` or ``LookupError``
    included). A type a family serves (`_family_type`) has the family
    router's (`FAMILY_ROUTES`, reversed with ``type_slug`` and, for an
    item, ``slug``), in the same API, never a ``<slug>-<kind>`` route some
    other view of the project is named; ``NoReverseMatch`` (logged at ERROR
    on ``scrud_django.urls``) when that API routes none. ``ValueError`` for
    another `kind`."""
    name, args, kwargs, family = _type_route(
        resource_type, kind, key=key, request=request, caller="type_reverse"
    )
    try:
        return absolute_reverse(
            name, args=args, kwargs=kwargs, request=request, namespace=namespace
        )
    except NoReverseMatch:
        if not family:
            raise
        logger.error(
            "The type %r (slug %r) has no route of its own and the API "
            "serving the request routes no %r: its link cannot be reversed.",
            resource_type.type_uri,
            resource_type.slug,
            FAMILY_ROUTES[kind],
        )
        raise


def type_routed(
    resource_type,
    kind: Literal["list", "detail"],
    *,
    key=None,
    request=None,
    namespace=None,
) -> bool:
    """Whether `type_reverse` finds `resource_type`'s route of `kind` (of
    its item `key`, for ``"detail"``), asked as it would be asked, but
    reversing the path only (`request` is read for where it was resolved,
    never for its host) and logging nothing at ERROR when there is none
    (``NoReverseMatch``, or ``LookupError`` for a type the serving version
    does not serve): a caller that links where it can decides first.
    ``ValueError`` for another `kind`."""
    try:
        name, args, kwargs, _ = _type_route(
            resource_type, kind, key=key, request=request, caller="type_routed"
        )
        _absolute_reverse(
            name,
            args=args,
            kwargs=kwargs,
            request=request,
            namespace=namespace,
            probe=True,
        )
    except (NoReverseMatch, LookupError):
        return False
    return True


def _type_route(resource_type, kind, *, key, request, caller):
    """``(name, args, kwargs, family)``: the route `type_reverse` reverses
    for `resource_type`'s `kind` (its own, by the slug the serving version
    serves it under, ``LookupError`` when none; else, for a type a family
    serves, the family router's, `family` true)."""
    from scrud_django.core.types import route_name

    if kind not in ROUTE_KINDS:
        raise ValueError(f"{caller}: {kind!r} is not one of {ROUTE_KINDS}.")
    if _code_declared(resource_type) or not _family_type(resource_type, request):
        # Its own route, exactly as before families.
        name = route_name(resource_type, kind, families=False)
        return name, [key] if kind == "detail" else [], None, False
    kwargs = {"type_slug": resource_type.slug}
    if kind == "detail":
        kwargs["slug"] = key
    return FAMILY_ROUTES[kind], [], kwargs, True


def _code_declared(resource_type) -> bool:
    """Whether code declared `resource_type` (a spec or registration noted
    its slug, it is a built-in type, or code claimed its IRI): its routes
    are its own, never a family's. Reads no database."""
    from scrud_django.core.types import _built_in_slug, type_slugs
    from scrud_django.registration import code_claimed

    return (
        resource_type.slug in type_slugs()
        or _built_in_slug(resource_type.type_uri) is not None
        or code_claimed(resource_type.type_uri)
    )


_family_memo: ContextVar[dict[str, bool] | None] = ContextVar(
    "scrud_family_type_memo", default=None
)


@contextmanager
def family_type_memo() -> Iterator[dict[str, bool]]:
    """Inside this scope `_family_type`'s answer for a type (a bool per type
    IRI) is computed once, so a list of many rows reads the family tables
    once, not once per row. Nested scopes share the outermost one; outside
    any, `_family_type` is not cached. Per context (thread or task), reset
    when the outermost scope exits."""
    memo = _family_memo.get()
    if memo is not None:
        yield memo
        return
    token = _family_memo.set({})
    try:
        yield _family_memo.get()
    finally:
        _family_memo.reset(token)


def _family_type(resource_type, request) -> bool:
    """Whether `resource_type` is a type a family serves: the type the
    family route serving `request` resolved (its ``type_slug``, which
    carries it), else one whose IRI falls under a family (code families
    first: they read no database). The answer is memoized per type IRI
    inside `family_type_memo`."""
    memo = _family_memo.get()
    if memo is None:
        return _decide_family_type(resource_type, request)
    iri = resource_type.type_uri
    if iri not in memo:
        memo[iri] = _decide_family_type(resource_type, request)
    return memo[iri]


def _decide_family_type(resource_type, request) -> bool:
    from scrud_django.core.families import (
        code_family_for,
        database_guarded,
        family_for,
    )

    match = getattr(request, "resolver_match", None)
    served = getattr(
        getattr(match, "kwargs", {}).get(FAMILY_TYPE_KWARG), "resource_type", None
    )
    if served is not None and served.type_uri == resource_type.type_uri:
        return True
    if code_family_for(resource_type.type_uri) is not None:
        return True
    return database_guarded(family_for, None, resource_type.type_uri) is not None
