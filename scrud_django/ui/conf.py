"""``SCRUD_UI``: ``API_VERSION``, the label of the API version the UI app
binds to (``api(label=...)``): its pages, embeds, branch prefixes and the
studio read through that version and link into it alone (`ui_api`).

Unset, the UI binds to the one scrud API the URLconf routes, so a project
with a single API needs no setting. An ``API_VERSION`` that names no
version the URLconf routes exactly once (a typo among them), a
``SCRUD_UI`` that is not a mapping, and several scrud APIs, one of them a
version, with no ``API_VERSION``, bind it to no API (`UNBOUND`): its pages
and the studio answer 404 and its embeds refuse, never reading through
another API (``scrud_django_ui.E003``). Several
unversioned APIs keep the lookup they had before versions: a type's route
is the first one that reverses (``API_VERSION`` names a version, so it
cannot choose between them). The UI looks for a type's routes with
`ui_route_name` and `ui_reverse`."""

import functools
import threading
from collections.abc import Mapping
from contextlib import contextmanager

from django.conf import settings
from django.urls import NoReverseMatch
from django.urls import reverse as path_reverse

from scrud_django.core.urls import (
    _NO_API,
    _namespace_counts,
    _resolver_in_use,
    _urlconf_importing,
    api_namespaces,
    api_reverse,
    api_route_name,
    api_slugs,
    family_apis,
    mounts_family_router,
    serving_api_namespace,
    type_reverse,
)
from scrud_django.core.versions import (
    ApiVersion,
    serving_as,
    serving_label,
    version_for_namespace,
    versions,
)


def ui_settings() -> Mapping:
    """``SCRUD_UI``, ``{}`` when unset or ``None``; as set otherwise, so a
    value that is not a mapping (a falsy one such as ``[]`` or ``""``
    included) binds the UI to no API (`ui_api`)."""
    found = getattr(settings, "SCRUD_UI", None)
    return {} if found is None else found


# What `routed_apis` was computed for (the resolver, the noted namespaces
# and DRF slugs, the versions), and its answer.
_routed_cache: tuple[tuple, tuple] | None = None
_routed_lock = threading.Lock()


def routed_apis() -> tuple[tuple[str | None, str | None], ...]:
    """The scrud APIs the URLconf in use (`scrud_django.core.urls`'
    ``_resolver_in_use``: a request's own ``request.urlconf`` included, as
    `scrud_django.core.urls.full_namespace` reads it) routes, each as ``(full namespace,
    version label)``: a ninja ``api()``'s whose namespace it includes
    (``outer:inner``, as Django reverses it; the label ``None`` for an
    unversioned one), sorted by namespace, after DRF's registrations
    (``(None, None)``: routes outside any namespace) when one of their
    types' routes reverses. A plain ``NinjaAPI`` is none. Empty while the
    URLconf is still importing. Answers are cached per resolver, noted
    namespaces and DRF slugs, and versions."""
    global _routed_cache
    resolver = _resolver_in_use()
    if _urlconf_importing(resolver):
        return ()
    # Read first: importing the URLconf builds its APIs, which note their
    # namespaces.
    patterns = resolver.url_patterns
    key = (
        resolver,
        api_namespaces(),
        api_slugs(namespace=None),
        tuple(versions()),
    )
    with _routed_lock:
        cached = _routed_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    noted = {namespace for namespace in key[1] if namespace}
    found = []
    if None in key[1] and any(_routes_bare(slug) for slug in api_slugs(namespace=None)):
        found.append((None, None))
    for full in sorted(_namespace_counts(patterns)):
        short = full.rpartition(":")[2]
        version = version_for_namespace(short)
        if version is not None:
            found.append((full, version.label))
        elif short in noted:
            found.append((full, None))
    answer = tuple(found)
    with _routed_lock:
        _routed_cache = (key, answer)
    return answer


def _routes_bare(slug) -> bool:
    for name, args in ((f"{slug}-list", ()), (f"{slug}-detail", ("key",))):
        try:
            path_reverse(name, args=args)
        except NoReverseMatch:
            continue
        return True
    return False


class _Unbound:
    __slots__ = ()

    def __repr__(self):
        return "UNBOUND"

    def __reduce__(self):
        # The module global: ``copy``, ``deepcopy`` and ``pickle`` answer
        # the one `UNBOUND`, which callers compare by identity.
        return "UNBOUND"


#: What `ui_api` answers when the UI binds to no API
#: (``scrud_django_ui.E003``), in three cases: ``SCRUD_UI`` is set to
#: something that is not a mapping (a falsy one, ``[]`` or ``""``, included:
#: only an unset or ``None`` ``SCRUD_UI`` is ``{}``); its ``API_VERSION``
#: names no version the URLconf routes exactly once (a typo, or a version
#: routed under several namespaces); or no ``API_VERSION`` is set and the
#: URLconf routes several scrud APIs, one of them a version. Not
#: `scrud_django.core.urls._NO_API`, which is "no API serves this request".
UNBOUND = _Unbound()


def ui_api():
    """The API the UI binds to, as ``(full namespace, version)``, which
    `ui_namespace` and `ui_version` both read:

    * ``SCRUD_UI["API_VERSION"]`` set: its version, at the one full
      namespace (``outer:inner``) the URLconf routes it in; `UNBOUND` when
      it names no routed version (a typo), or one routed under several
      namespaces (``scrud_django.E014``). Never another API.
    * Unset: the one scrud API the URLconf routes (`routed_apis`), its
      version ``None`` when unversioned (its namespace ``None`` when it is
      DRF's, outside any namespace). `UNBOUND` when it routes several, one
      of them a version (``scrud_django_ui.E003``): never a guess among
      them. ``None`` when it routes none, or several unversioned ones: the
      UI then looks for each route as before versions, the first that
      reverses.
    * `UNBOUND` for a ``SCRUD_UI`` that is not a mapping (E003)."""
    found = ui_settings()
    if not isinstance(found, Mapping):
        return UNBOUND
    label = found.get("API_VERSION")
    apis = routed_apis()
    if label is None:
        if len(apis) > 1 and any(routed is not None for _, routed in apis):
            return UNBOUND
        if len(apis) != 1:
            return None
        full, routed = apis[0]
        if routed is None:
            return full, None
        version = versions().get(routed)
        return (full, version) if version is not None else None
    matches = [full for full, routed in apis if routed is not None and routed == label]
    version = versions().get(label) if isinstance(label, str) else None
    if len(matches) != 1 or version is None:
        return UNBOUND
    return matches[0], version


def ui_version() -> ApiVersion | None:
    """The API version the UI binds to (`ui_api`), else ``None``: an
    unversioned API, none decided, or no API (``scrud_django_ui.E003``)."""
    bound = ui_api()
    return bound[1] if isinstance(bound, tuple) else None


def ui_namespace() -> str | None:
    """The full namespace (``outer:inner``) of the API the UI binds to
    (`ui_api`), which its reverses are made within. ``None`` when the one
    API is DRF's (outside any namespace), when none is decided (several
    unversioned APIs and no setting: the UI then looks for each route as it
    did before versions, the first that reverses) and when the UI binds to
    no API
    (`UNBOUND`: `ui_route_name` then finds none)."""
    bound = ui_api()
    return bound[0] if isinstance(bound, tuple) else None


def _namespace_for(request):
    """The full namespace the UI reads through for `request` (``None``: no
    namespace, DRF's or undecided), or `UNBOUND` when the UI binds to no API
    and no API serves `request`."""
    bound = ui_api()
    if bound is UNBOUND and serving_api_namespace(request) is _NO_API:
        return UNBOUND
    return bound[0] if isinstance(bound, tuple) else None


def ui_route_name(slug: str, kind, *, request=None) -> str | None:
    """`scrud_django.core.urls.api_route_name` of the type `slug` in the
    API the UI binds to (`ui_namespace`), or in the API serving `request`
    when one does. ``None`` when the UI binds to no API (`UNBOUND`) and no
    API serves `request`: a UI bound to nothing reads through nothing."""
    namespace = _namespace_for(request)
    if namespace is UNBOUND:
        return None
    return api_route_name(slug, kind, request=request, namespace=namespace)


def ui_reverse(slug: str, kind, *, args=(), kwargs=None, request=None) -> str:
    """`scrud_django.core.urls.api_reverse` of the type `slug` in the API
    the UI binds to (`ui_route_name`); for a type only a family serves there
    (`ui_family_type`), the family router's route
    (`scrud_django.core.urls.type_reverse`), in that API alone.
    ``NoReverseMatch`` when the URLconf routes none there, or the UI binds
    to no API (`UNBOUND`)."""
    namespace = _namespace_for(request)
    if namespace is UNBOUND:
        raise NoReverseMatch(
            f"The UI app binds to no API (scrud_django_ui.E003), so it reads "
            f"no {kind} of the type {slug!r}."
        )
    if api_route_name(slug, kind, request=request, namespace=namespace) is None:
        family = ui_family_type(slug)
        if family is not None:
            return type_reverse(
                family,
                kind,
                key=args[0] if args else None,
                request=request,
                namespace=namespace,
            )
    return api_reverse(
        slug, kind, args=args, kwargs=kwargs, request=request, namespace=namespace
    )


def ui_family_type(slug: str, using: str | None = None):
    """The type a family serves under `slug` in the API version the UI
    binds to (`scrud_django.core.families.served_family_type`, read
    uncached); ``None`` when none does there (never another version's), or
    the database cannot answer. ``None`` with no database read when the API
    the UI binds to mounts no family router (`_ui_mounts_family_router`),
    or the UI binds to none (`UNBOUND`)."""
    from scrud_django.core.families import database_guarded, served_family_type

    if not _ui_mounts_family_router():
        return None
    return database_guarded(
        served_family_type, None, slug, label=ui_label(), using=using
    )


def _ui_mounts_family_router() -> bool:
    """Whether the API the UI binds to (`ui_api`) mounts a family router
    (`scrud_django.core.urls.family_apis`): decided, whether its namespace
    (its last segment; ``None`` for DRF's) is noted there; undecided
    (``None``), whether any API serving `ui_label` is
    (`scrud_django.core.urls.mounts_family_router`); `UNBOUND`, never.
    Reads no database."""
    bound = ui_api()
    if bound is UNBOUND:
        return False
    if bound is None:
        return mounts_family_router(label=ui_label())
    full = bound[0]
    short = None if full is None else full.rpartition(":")[2]
    return any(namespace == short for namespace, _ in family_apis())


def ui_label() -> str | None:
    """The label of the API version the UI binds to (`ui_version`), else
    ``None``."""
    version = ui_version()
    return version.label if version is not None else None


@contextmanager
def ui_serving():
    """Run the block as the version the UI binds to (`serving_as` of
    `ui_label`), so that the registries read per version (a slug's type, its
    hooks, its routes) and the links the core reverses for a request no API
    serves are that version's. Nothing for an unversioned UI."""
    label = ui_label()
    if label is None or serving_label() == label:
        yield
        return
    with serving_as(label):
        yield


def serving_ui(view):
    """`view`, run inside `ui_serving`."""

    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        with ui_serving():
            return view(*args, **kwargs)

    return wrapped
