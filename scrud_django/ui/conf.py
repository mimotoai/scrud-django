"""``SCRUD_UI``: ``API_VERSION``, the label of the API version the UI app
binds to (``api(version=...)``): its pages, embeds, branch prefixes and the
studio read through that version and link into it alone (`ui_namespace`).

Unset, the UI binds to the one scrud API the URLconf routes, so a project
with a single API needs no setting. Several scrud APIs, one of them a
version, with no ``API_VERSION``, or an ``API_VERSION`` that names no routed
version, bind it to none (``scrud_django_ui.E003``). Several unversioned
APIs keep the lookup they had before versions: a type's route is the first
one that reverses (``API_VERSION`` names a version, so it cannot choose
between them)."""

import functools
import threading
from collections.abc import Mapping
from contextlib import contextmanager

from django.conf import settings
from django.urls import NoReverseMatch, get_resolver
from django.urls import reverse as path_reverse

from scrud_django.core.urls import (
    _namespace_counts,
    _urlconf_importing,
    api_namespaces,
    api_slugs,
)
from scrud_django.core.versions import (
    ApiVersion,
    serving_as,
    serving_label,
    version_for_namespace,
    versions,
)


def ui_settings() -> Mapping:
    """``SCRUD_UI``, ``{}`` when unset."""
    return getattr(settings, "SCRUD_UI", None) or {}


def configured_version():
    """``SCRUD_UI["API_VERSION"]`` as set (``None`` when unset, or when
    ``SCRUD_UI`` is not a mapping)."""
    found = ui_settings()
    if not isinstance(found, Mapping):
        return None
    return found.get("API_VERSION")


# What `routed_apis` was computed for (the resolver, the noted namespaces
# and DRF slugs, the versions), and its answer.
_routed_cache: tuple[tuple, tuple] | None = None
_routed_lock = threading.Lock()


def routed_apis() -> tuple[tuple[str | None, str | None], ...]:
    """The scrud APIs the URLconf in use routes, each as ``(full namespace,
    version label)``: a ninja ``api()``'s whose namespace it includes
    (``outer:inner``, as Django reverses it; the label ``None`` for an
    unversioned one), sorted by namespace, after DRF's registrations
    (``(None, None)``: routes outside any namespace) when one of their
    types' routes reverses. A plain ``NinjaAPI`` is none. Empty while the
    URLconf is still importing. Answers are cached per resolver, noted
    namespaces and DRF slugs, and versions."""
    global _routed_cache
    resolver = get_resolver()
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


def ui_version() -> ApiVersion | None:
    """The API version the UI binds to: ``SCRUD_UI["API_VERSION"]``'s, when
    the URLconf routes it; unset, the one scrud API the URLconf routes
    (`routed_apis`) when it is a version. ``None`` otherwise: an unversioned
    API, or none decided (``scrud_django_ui.E003``)."""
    label = configured_version()
    apis = routed_apis()
    if label is None:
        if len(apis) != 1 or apis[0][1] is None:
            return None
        label = apis[0][1]
    elif not any(routed == label for _, routed in apis):
        return None
    return versions().get(label)


def ui_namespace() -> str | None:
    """The full namespace (``outer:inner``) of the API the UI binds to,
    which its reverses are made within: ``SCRUD_UI["API_VERSION"]``'s
    version's, when the URLconf routes it once; unset, the one scrud API's
    the URLconf routes (`routed_apis`), versioned or not. ``None`` when the
    one API is DRF's (outside any namespace), when there is none, and when
    none is decided (several APIs and no setting, a setting naming no
    routed version: ``scrud_django_ui.E003``): the UI then looks for each
    route as it did before versions (the first that reverses)."""
    label = configured_version()
    apis = routed_apis()
    if label is None:
        return apis[0][0] if len(apis) == 1 else None
    found = [full for full, routed in apis if routed is not None and routed == label]
    return found[0] if len(found) == 1 else None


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
