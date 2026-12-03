"""The system checks of the types the UI app does not serve, when the project
includes it: those it refuses for their DRF-only authorization
(`check_drf_only_authorization`, ``scrud_django_ui.W003``), registered types
with no API route it can serve (`check_unrouted_types`,
``scrud_django_ui.W004``), type slugs its own routes shadow
(`check_reserved_slugs`, ``scrud_django_ui.W005``), and the API version it
binds to (`check_ui_api_version`, ``scrud_django_ui.E003``)."""

from collections.abc import Mapping

from django.core import checks
from django.db import DatabaseError
from django.urls import NoReverseMatch, get_resolver

DRF_ONLY_ID = "scrud_django_ui.W003"
UNROUTED_ID = "scrud_django_ui.W004"
RESERVED_SLUG_ID = "scrud_django_ui.W005"
UI_API_VERSION_ID = "scrud_django_ui.E003"

# The suffixes of the names of a type's API routes (``<slug>-list``,
# ``<slug>-detail``), as registration names them.
ROUTE_SUFFIXES = ("-list", "-detail")


def _ui_included() -> bool:
    """Whether the project includes the UI app, the hooks its URLconf
    registers loaded first (importing it notes its registrations)."""
    from scrud_django.core.types import ensure_hooks_loaded
    from scrud_django.ui.branches.selection import ui_base_info

    ensure_hooks_loaded()
    try:
        ui_base_info()
    except NoReverseMatch:
        return False
    return True


def check_drf_only_authorization(app_configs, **kwargs):
    """A Warning (``scrud_django_ui.W003``) naming each type whose API routes
    are in the URLconf (`pages.routed`) but which the UI app refuses (a 404,
    as for a slug it does not serve) for the authorization of their views
    (`pages.refusal`): a custom ``viewset_class``'s (its ``IsAuthorized``
    subclasses and their compositions), or views not built by registration,
    which the core does not ask; with how to opt in. The types asked about
    are those the UI would be asked to serve (`asked_slugs`): registered in
    this process, or stored and routed in the URLconf. Nothing when the
    project does not include the UI app."""
    from scrud_django.ui import pages

    if not _ui_included():
        return []
    found = []
    for slug in asked_slugs():
        authorization = pages.refusal(slug)
        if authorization is None:
            continue
        found.append(
            checks.Warning(
                f"The UI app does not serve the type {slug!r} (its pages, "
                f"embeds and prefixes answer 404): {authorization}, and the "
                "UI reads through the core, which does not ask them.",
                hint=(
                    "Declare the type's rules to the core as both checks= and "
                    "object_checks= on its registration, or pass "
                    'ui_authorization="core" to its registration if the '
                    "core's checks (its grants and hooks) are complete for it "
                    "(for a type routed by hand, register those options with "
                    "scrud_django.core.types.register_type_options)."
                ),
                obj=slug,
                id=DRF_ONLY_ID,
            )
        )
    return found


def asked_slugs() -> list[str]:
    """The slugs of the types the UI may be asked to serve, sorted: those
    registered in this process (`scrud_django.core.types.type_slugs`), and
    those routed in the root URLconf (`routed_slugs`) whose type is stored
    (``registration.get_resource_type_for`` finds it, as the UI asks before
    serving one): a type routed by hand needs no registration in this
    process. A route named so whose slug names no stored type (another
    app's ``<name>-list``) is none; nor, when the database cannot be read,
    is any slug not registered in this process."""
    from scrud_django.core.types import type_slugs

    registered = set(type_slugs())
    return sorted(registered | stored_slugs(routed_slugs() - registered))


def stored_slugs(slugs) -> set[str]:
    """Those of `slugs` whose type is stored (a ``ResourceType`` row has the
    slug, as ``registration.get_resource_type_for`` finds it before the UI
    serves one); none when the database cannot be read. One read, and no
    write: unlike ``get_resource_type_for`` it retries no pending
    registration, which a system check must not do."""
    from scrud_django.models import ResourceType

    try:
        return set(
            ResourceType.objects.filter(slug__in=sorted(slugs)).values_list(
                "slug", flat=True
            )
        )
    except DatabaseError:
        return set()


def routed_slugs() -> set[str]:
    """The slugs of the routes of the root URLconf outside any URL namespace
    named as a type's API routes are (``<slug>-list``, ``<slug>-detail``):
    the routes the UI reads a type's authorization from."""
    found = set()
    for name in get_resolver().reverse_dict:
        if not isinstance(name, str):
            continue
        for suffix in ROUTE_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                found.add(name[: -len(suffix)])
    return found


def check_unrouted_types(app_configs, **kwargs):
    """A Warning (``scrud_django_ui.W004``) naming each type registered in
    this process (`scrud_django.core.types.type_slugs`) and stored
    (`stored_slugs`: the UI would be asked to serve it) that has no API
    route the UI app can serve: no route named ``<slug>-list`` nor
    ``<slug>-detail`` outside a URL namespace, as registration names them,
    nor in the ``urls_namespace`` of a ninja ``api()`` routing it: no name
    `scrud_django.ui.conf.ui_route_name` finds, so bound to an API version,
    no route of that version, and bound to no API (``UNBOUND``), none. Its
    pages answer 404, as for a slug the UI does not serve. Nothing when the
    project does not include the UI app."""
    from scrud_django.core.types import type_slugs
    from scrud_django.ui.conf import ui_route_name

    if not _ui_included():
        return []
    unrouted = {
        slug
        for slug in type_slugs()
        if ui_route_name(slug, "list") is None and ui_route_name(slug, "detail") is None
    }
    found = []
    for slug in sorted(stored_slugs(unrouted)):
        found.append(
            checks.Warning(
                f"The UI app does not serve the type {slug!r} (its pages, "
                "embeds and prefixes answer 404): it has no API route named "
                f"{slug + '-list'!r} or {slug + '-detail'!r} outside a URL "
                "namespace or in a ninja api()'s urls_namespace, which is "
                "where the UI looks for a type's routes.",
                hint=(
                    "Route the type with registration (resource_type_urls, "
                    "json_resource_type, computed_resource_type) without a "
                    "namespace, or pass its spec to scrud's ninja "
                    "api(types=...), included without an outer namespace."
                ),
                obj=slug,
                id=UNROUTED_ID,
            )
        )
    return found


def check_reserved_slugs(app_configs, **kwargs):
    """A Warning (``scrud_django_ui.W005``) naming each type registered in
    this process (`scrud_django.core.types.type_slugs`) whose slug is the
    first path segment of one of the UI app's own routes
    (`scrud_django.ui.reserved_slugs`: ``ui-css-files``, ``ui-js-files``,
    and ``studio`` with the studio installed), which the UI app routes
    before its pages: the type's page URLs (``<slug>/``, ``<slug>/<pk>/``)
    are in theirs. Nothing when the project does not include the UI app."""
    from scrud_django.core.types import type_slugs
    from scrud_django.ui import reserved_slugs

    if not _ui_included():
        return []
    reserved = reserved_slugs()
    return [
        checks.Warning(
            f"The type {slug!r} has a slug the UI app routes itself "
            f"({slug + '/'!r}): its pages' URLs are among the UI app's own "
            "routes, which answer before them.",
            hint=(
                f"Register the type under another slug (reserved by the UI: "
                f"{', '.join(sorted(reserved))})."
            ),
            obj=slug,
            id=RESERVED_SLUG_ID,
        )
        for slug in type_slugs()
        if slug in reserved
    ]


def _described(full, label) -> str:
    if full is None:
        return "DRF's routes (outside any namespace)"
    if label is None:
        return repr(full)
    return f"{full!r} (version {label!r})"


def check_ui_api_version(app_configs, **kwargs):
    """An Error (``scrud_django_ui.E003``) when the UI app binds to no one
    API version where it must (`scrud_django.ui.conf.ui_api`): ``SCRUD_UI``
    is not a mapping (the UI binds to no API); the URLconf routes several
    scrud APIs, one of them a version, and ``SCRUD_UI`` names no
    ``API_VERSION`` (the UI binds to no API rather than guess);
    ``API_VERSION`` names no version
    the URLconf routes, or one it routes under several namespaces
    (``scrud_django.E014``; the UI binds to no API); or the version the UI
    binds to does not serve one of the UI's own types
    (`scrud_django.ui.types.ui_type_specs`, under its slug), whose items the
    UI reads. A version routed under several namespaces is never offered as
    a label to set: E003 points at E014 instead. Nothing when the project
    does not include the UI app. Registered with Django's ``urls`` tag."""
    from scrud_django.ui.conf import routed_apis, ui_api, ui_settings

    if not _ui_included():
        return []
    setting = ui_settings()
    if not isinstance(setting, Mapping):
        return [
            checks.Error(
                f"SCRUD_UI is {setting!r}, which is not a mapping: the UI app "
                "binds to no API.",
                hint=(
                    'Set SCRUD_UI to a mapping, such as {"API_VERSION": '
                    '"<label>"}, or leave it unset for a project with one API.'
                ),
                id=UI_API_VERSION_ID,
            )
        ]
    apis = routed_apis()
    routed = {}
    for full, label in apis:
        if label is not None:
            routed.setdefault(label, []).append(full)
    once = sorted(label for label, fulls in routed.items() if len(fulls) == 1)
    several = {label: fulls for label, fulls in routed.items() if len(fulls) > 1}
    configured = setting.get("API_VERSION")
    if configured is None:
        if len(apis) > 1 and routed:
            return [
                checks.Error(
                    "The UI app binds to one scrud API, and the URLconf routes "
                    f"{len(apis)}: "
                    + ", ".join(_described(full, label) for full, label in apis)
                    + ". With no API_VERSION among versions it binds to no "
                    "API: its pages and the studio answer 404, its embeds "
                    "refuse and its branch prefixes find no API base.",
                    hint=_unset_hint(once, several),
                    id=UI_API_VERSION_ID,
                )
            ]
    elif isinstance(configured, str) and configured in several:
        return [
            checks.Error(
                f'SCRUD_UI["API_VERSION"] is {configured!r}, a version the '
                "URLconf routes under several namespaces ("
                + ", ".join(repr(full) for full in several[configured])
                + "): the UI app binds to no API.",
                hint=_several_hint(several),
                obj=configured,
                id=UI_API_VERSION_ID,
            )
        ]
    elif not isinstance(configured, str) or configured not in routed:
        return [
            checks.Error(
                f'SCRUD_UI["API_VERSION"] is {configured!r}, which names no API '
                "version the URLconf routes: the UI app binds to no API.",
                hint=(
                    "Name a routed version: "
                    + (", ".join(repr(label) for label in once) or "none is routed")
                    + "."
                ),
                obj=configured if isinstance(configured, str) else None,
                id=UI_API_VERSION_ID,
            )
        ]
    bound = ui_api()
    if not isinstance(bound, tuple) or bound[1] is None:
        return []
    return _unserved_ui_types(bound[1].label)


def _several_hint(several) -> str:
    """The advice for the versions `several` routes under several
    namespaces (label: full namespaces): route each once (E014)."""
    named = ", ".join(repr(label) for label in sorted(several))
    return (
        f"Route the version {named} under one namespace (scrud_django.E014): "
        "the UI binds to a version the URLconf routes once."
    )


def _unset_hint(once, several) -> str:
    """The advice of E003 for several APIs and no ``API_VERSION``: set it to
    one of the versions routed once (`once`), else route the versions
    `several` routes under several namespaces once (E014)."""
    if not once:
        return _several_hint(several)
    hint = (
        'Set SCRUD_UI["API_VERSION"] to the label of the version the UI reads '
        f"through (one of {', '.join(repr(label) for label in once)})."
    )
    if several:
        hint += " " + _several_hint(several)
    return hint


def _unserved_ui_types(label):
    """E003 for the UI's types the version `label` does not serve under
    their slugs."""
    from scrud_django.ninja.versions import built_versions
    from scrud_django.ui.types import ui_type_specs

    built = built_versions().get(label)
    if built is None:
        return []
    served = {spec.resource_type_uri: spec.slug for spec in built.scrud_specs}
    missing = [
        spec.slug
        for spec in ui_type_specs()
        if served.get(spec.resource_type_uri) != spec.slug
    ]
    if not missing:
        return []
    return [
        checks.Error(
            f"The UI app binds to the API version {label!r}, which does not "
            f"serve the UI's types {', '.join(missing)}: the UI reads its own "
            "items (components, stylesheets, branches) through that version.",
            hint=(
                "Serve the UI's types in the version (api(label=..., "
                "ui_types=True), the default), or bind the UI to one that "
                'does (SCRUD_UI["API_VERSION"]).'
            ),
            obj=label,
            id=UI_API_VERSION_ID,
        )
    ]
