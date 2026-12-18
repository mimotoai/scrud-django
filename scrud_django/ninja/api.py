"""The ninja front end's API factory."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType

import ninja
from django.apps import apps as django_apps
from django.core.exceptions import ImproperlyConfigured
from django.core.validators import slug_re
from scoped_rbac.ninja.api import router as scoped_rbac_router
from scrudful.ninja import ScrudfulRouter

from scrud_django import registration, ui
from scrud_django import services as service_catalog
from scrud_django.core import documents, transitions
from scrud_django.core import types as core_types
from scrud_django.core import urls as core_urls
from scrud_django.core import versions as core_versions
from scrud_django.core.urls import FAMILY_ROUTES, note_api_routes, note_fixed_slugs
from scrud_django.core.versions import (
    DEFAULT_NAMESPACE,
    ApiVersion,
    register_version,
)
from scrud_django.families import family_type_specs, my_work_type_spec
from scrud_django.ninja import computed, entry, errors, negotiation, services
from scrud_django.ninja import families as family_routes
from scrud_django.ninja import routers as router_kinds
from scrud_django.ninja import versions as ninja_versions
from scrud_django.ninja.versions import (
    ApiContext,
    RouterFactory,
    ScrudNinjaAPI,
    ServedSet,
    VersionDeclaration,
    building_router,
    building_version,
    check_served,
    declare_served,
    note_built,
    serve_version,
)
from scrud_django.outbox.policies import outbox_type_specs
from scrud_django.registration import TypeSpec, built_in_type_specs

#: The prefix of the URL names of scoped-rbac's routes
#: (``scoped_rbac.ninja.api.router``).
SCOPED_RBAC_ROUTES = "scoped-rbac-"

#: The slugs no type may have (`scrud_django.core.urls.RESERVED_SLUGS`): the
#: first path segment of the routes that are not a type's: the service
#: catalog (``services/``), scoped-rbac's (``roles/``, ``role-assignments/``,
#: ``user-rbac-policy/``, and its HSR route ``_hsr/``), the collection
#: documents' (`routers.COLLECTION_ROUTES`) and an API version's own
#: documents' (``type-documents/``, `routers.type_documents_router`).
RESERVED_SLUGS = core_urls.RESERVED_SLUGS


def _check_specs(specs: Sequence[object]) -> None:
    """Refuse, before anything is registered, a spec the API cannot serve:
    one that is not a `TypeSpec` (``TypeError``), a slug that is reserved
    (`RESERVED_SLUGS`), shared or not one URL segment (``slug_re``), or an IRI
    that is shared (``ImproperlyConfigured``)."""
    for spec in specs:
        if not isinstance(spec, TypeSpec):
            raise TypeError(
                f"api(types=...) takes TypeSpecs (registration."
                f"json_resource_type_spec, computed_resource_type_spec), "
                f"not {spec!r}."
            )
    by_slug: dict[str, TypeSpec] = {}
    by_iri: dict[str, TypeSpec] = {}
    for spec in specs:
        if not slug_re.fullmatch(spec.slug):
            raise ImproperlyConfigured(
                f"The type {spec.resource_type_uri} has the slug {spec.slug!r}, "
                "which is not one URL segment of letters, digits, hyphens and "
                "underscores."
            )
        if spec.slug in RESERVED_SLUGS:
            raise ImproperlyConfigured(
                f"The type {spec.resource_type_uri} has the slug {spec.slug!r}, "
                f"which is a route of its own (reserved: {sorted(RESERVED_SLUGS)})."
            )
        other = by_slug.get(spec.slug)
        if other is not None:
            raise ImproperlyConfigured(
                f"The types {other.resource_type_uri} and "
                f"{spec.resource_type_uri} have one slug, {spec.slug!r}."
            )
        other = by_iri.get(spec.resource_type_uri)
        if other is not None:
            raise ImproperlyConfigured(
                f"The type {spec.resource_type_uri} has two slugs, "
                f"{other.slug!r} and {spec.slug!r}."
            )
        by_slug[spec.slug] = by_iri[spec.resource_type_uri] = spec


def ui_specs() -> list[TypeSpec]:
    """The `TypeSpec`s of the types the UI app brings, as ``scrud_django.drf.urls``
    serves them on DRF: the UI resource types
    (`scrud_django.ui.types.ui_type_specs`) when ``scrud_django.ui`` is
    installed, and the studio's computed types
    (`scrud_django.ui.studio.computed.studio_computed_type_specs`) when
    ``scrud_django.ui.studio`` is too; none otherwise."""
    if not ui.is_enabled():
        return []
    from scrud_django.ui.types import ui_type_specs

    specs = ui_type_specs()
    if django_apps.is_installed(ui.STUDIO_APP_NAME):
        from scrud_django.ui.studio.computed import studio_computed_type_specs

        specs.extend(studio_computed_type_specs())
    return specs


# `router_kinds` is the `routers` module under a name that api()'s
# ``routers`` parameter does not shadow.


def _declaration(
    *, types, routers, based_on, add, add_routers, replace, remove, versioned
) -> VersionDeclaration:
    """The declaration of an ``api()``: its `types` and `routers`, or
    `based_on`'s with `remove`, then `replace`, then `add` and
    `add_routers` applied (keys are type slugs or router prefixes:
    ``ImproperlyConfigured`` to remove or replace one the base lacks, or to
    add one it has). ``TypeError`` for a change without `based_on`, for
    `types` or `routers` beside it, for a router that is neither a
    `RouterFactory` nor (unversioned only) a ``ninja.Router``."""
    if based_on is None:
        if add or add_routers or replace or remove:
            raise TypeError(
                "api(): add, add_routers, replace and remove change the "
                "declaration of based_on, which is not given."
            )
        declared_types = list(types)
        declared_routers = dict(routers or {})
    else:
        if not isinstance(based_on, ScrudNinjaAPI):
            raise TypeError(
                f"api(based_on=...) takes an API scrud's api() built, not {based_on!r}."
            )
        if types or routers:
            raise TypeError(
                "api(based_on=...) carries the base's types and routers "
                "forward: change them with add, add_routers, replace and "
                "remove, not types or routers."
            )
        for name, keys in (("remove", remove), ("add", add)):
            if isinstance(keys, str):
                raise TypeError(f"api({name}=...) takes a sequence, not {keys!r}.")
        base = based_on.scrud_declaration
        base_name = (
            f"the version {based_on.scrud_version.label!r}"
            if based_on.scrud_version is not None
            else "the base API"
        )
        declared_types = list(base.types)
        declared_routers = dict(base.routers)

        def type_index(slug):
            for index, spec in enumerate(declared_types):
                if spec.slug == slug:
                    return index
            return None

        def missing(name, key):
            return ImproperlyConfigured(
                f"api({name}=...): {base_name} serves no type or router "
                f"{key!r} (types: {[spec.slug for spec in declared_types]}, "
                f"routers: {list(declared_routers)})."
            )

        for key in remove:
            index = type_index(key)
            if index is not None:
                del declared_types[index]
            elif key in declared_routers:
                del declared_routers[key]
            else:
                raise missing("remove", key)
        for key, value in (replace or {}).items():
            index = type_index(key)
            if index is not None:
                if not isinstance(value, TypeSpec):
                    raise TypeError(
                        f"api(replace=...): the type {key!r} is replaced by a "
                        f"TypeSpec, not {value!r}."
                    )
                declared_types[index] = value
            elif key in declared_routers:
                declared_routers[key] = value
            else:
                raise missing("replace", key)
        for spec in add:
            slug = getattr(spec, "slug", None)
            if slug is not None and type_index(slug) is not None:
                raise ImproperlyConfigured(
                    f"api(add=...): {base_name} already serves the type "
                    f"{slug!r}: replace it instead."
                )
            declared_types.append(spec)
        for prefix, factory in (add_routers or {}).items():
            if prefix in declared_routers:
                raise ImproperlyConfigured(
                    f"api(add_routers=...): {base_name} already serves the "
                    f"router {prefix!r}: replace it instead."
                )
            declared_routers[prefix] = factory
    for prefix, router in declared_routers.items():
        if isinstance(router, ninja.Router):
            if versioned:
                raise TypeError(
                    f"api(label=...) takes router factories, callable(ctx) "
                    f"-> Router, not the router instance at {prefix!r}: each "
                    "version builds its own routers (their links are the "
                    "version's)."
                )
        elif not callable(router):
            raise TypeError(
                f"api(): the router at {prefix!r} is a router factory, "
                f"callable(ctx) -> Router, not {router!r}."
            )
    return VersionDeclaration(types=tuple(declared_types), routers=declared_routers)


def api(
    *,
    types: Sequence[TypeSpec] = (),
    urls_namespace: str | None = None,
    ui_types: bool = True,
    label: str | None = None,
    routers: Mapping[str, RouterFactory | ninja.Router] | None = None,
    based_on: ScrudNinjaAPI | None = None,
    add: Sequence[TypeSpec] = (),
    add_routers: Mapping[str, RouterFactory] | None = None,
    replace: Mapping[str, TypeSpec | RouterFactory] | None = None,
    remove: Sequence[str] = (),
    deprecated: datetime | None = None,
    sunset: datetime | None = None,
    deprecation_link: str | None = None,
    sunset_link: str | None = None,
    families: bool | None = None,
    action_policies: bool | None = None,
    **ninja_kwargs,
) -> ScrudNinjaAPI:
    """A ``NinjaAPI`` serving scrud's resource types: the built-in ones (JSON
    Schema and JSON-LD documents, indexing and workflow policies), always
    (every stored type's Links name its schema and context resources, which
    the built-in routes serve); with `ui_types` (the default), the UI app's
    when it is installed (`ui_specs`: the UI resource types, and the
    studio's computed types when the studio is installed, with their hooks,
    answering as their DRF routes do); and each of `types`, all of them checked before
    any is registered (`_check_specs`: ``TypeError`` for a non-`TypeSpec`,
    ``ImproperlyConfigured`` for a reserved or shared slug, a slug that is not
    one URL segment, or a shared IRI), then registered
    (`TypeSpec.register`): a stored type's list and item routes
    (`routers.type_router`), a computed type's item route
    (`computed.computed_router`). Also the service catalog (``services/``,
    `services.services_router`), scoped-rbac's own routes (``roles/``,
    ``role-assignments/``, ``user-rbac-policy/``, with the roles in the
    catalog, ``registration.register_role_services``), and the collection
    documents the lists link to (`routers.collections_router`). Its URL names
    are under `urls_namespace`; the rest of `ninja_kwargs` go to
    ``NinjaAPI`` (whose ``docs_url`` and ``openapi_url`` default to ``None``
    here: no interactive docs or OpenAPI document, which the DRF routes do
    not serve either, unless passed; each operation has an id of its own,
    ``<slug>_<operation>``, except that a GET and its HEAD share one, which
    OpenAPI does not allow: see follow-up ``ninja-openapi-head-operation-id``),
    but ``auth``
    (``TypeError``): scrud authenticates every
    request itself (`scrud_django.ninja.entry.entry`), as scoped-rbac
    decides, so that an anonymous request gets the anonymous user's grants
    and a hidden item is a 404 rather than ninja's 401.

    The ``ScrudfulRouter``s are mounted first, before any path that could
    shadow their HTTP Schema Resource routes (``/_hsr/``).

    Every scrud route (but scoped-rbac's, JSON-only on DRF too) negotiates
    its renderer first, every method alike, among those of its DRF view
    (`negotiation.negotiate_as_drf`: DRF's 406 for an ``Accept`` none
    serves, its 404 for an unknown ``?format=``), as DRF's ``initial()``
    does; a route that negotiates ``text/html`` is answered as JSON, as
    before. Every scrud route and scoped-rbac's then resolves its requester, every method
    alike (`entry.authenticate_first`), as DRF authenticates every request. Its
    errors are answered as on DRF (`errors.install`), as uniform errors
    are for each request (`errors.answer_natively_when_off`); the routes of
    DRF views negotiating among several renderers vary on ``Accept`` as
    theirs (`routers.vary_on_accept`; not a scrudful route's CORS
    preflight); the computed routes refuse the
    anonymous before their 405 (`computed.refuse_the_anonymous`); the
    plain routers' 405 is DRF's whatever uniform errors are
    (`routers.method_not_allowed_as_drf`); and the
    collection documents', the computed routes' and the catalog's answers
    give DRF's ``Allow`` (`routers.as_drf_api_views`,
    `services.as_drf_api_view_function`). More routers may be added before
    its ``urls`` are read; they get none of this, so each carries its own
    ``auth=`` or scrud's entry checks (``router.add_decorator(entry,
    mode="view")``, `scrud_django.ninja.entry.entry`).

    Its types' routes are noted in `urls_namespace`
    (`scrud_django.core.urls.note_api_routes`), so that the UI app finds
    and serves them (`scrud_django.core.urls.api_route_name`).

    `routers` maps a prefix (``"articles/"``) to an app's own router, mounted
    after scrud's: a `RouterFactory`, ``callable(ctx) -> Router``, called
    with the API's context (`ApiContext`), or, for an unversioned API, a
    ``ninja.Router`` instance (``TypeError`` for one with a `label`).

    With a `label` (``v1``; `ApiVersion` checks it), the API is a version,
    identified by that label: registered (`register_version`;
    ``ImproperlyConfigured``
    for a label registered under another namespace, the same namespace
    replacing it, as a URLconf imported twice does, and for the
    unversioned API's namespace, ``scrud``), in the namespace
    ``scrud-<label>`` unless `urls_namespace` names one. A label's
    declaration is fixed for the process: building it again with another
    served set (its types' IRIs by slug, the built-in and UI types'
    included, and its routers' prefixes) is ``ImproperlyConfigured``,
    naming what is added and removed, before anything is registered
    (`scrud_django.ninja.versions.check_served`), as is building it again
    with another version (namespace, deprecation, links, OpenAPI
    ``version``); a label's first build that fails declares nothing and
    leaves nothing of it registered; built again alike (its
    URLconf imported again, or a second URLconf building it), it is
    registered again in place, and nothing of it is forgotten at any
    moment. One build of a label runs at a time
    (`scrud_django.ninja.versions.building_version`), and a label's build
    started inside a build of the same label (by a router factory of it,
    directly or through another label's build) is ``ImproperlyConfigured``,
    before its served set is checked or anything is registered. Its OpenAPI
    ``info.version`` is the label unless ``version`` (ninja's keyword, passed
    on to ``NinjaAPI`` as for an unversioned API) names another; it is
    deprecated when `deprecated` (with `sunset`, `deprecation_link`,
    `sunset_link`: ``TypeError`` without a `label`), and every one of its
    routes answers serving its label (`serve_version`). A version serves
    the schema and JSON-LD context documents generated from its own code,
    which their Links name: its
    computed types' (their spec's ``schema_func`` and ``context_func``) and
    those its own-model router factories register
    (``ApiContext.register_documents``), at ``type-documents/<slug>/``
    (`routers.type_documents_router`, `scrud_django.core.documents`); a
    stored type's are its stored row's, under the version's mount.
    Versioned or not, a stored type whose spec differs from the one the
    process registered first for its IRI (unversioned, by any version, or
    by this label's earlier declaration;
    `scrud_django.registration.representation_differences`), or a type
    IRI the process registered as the other kind (a stored type and a
    computed type), is ``ImproperlyConfigured`` before anything is
    registered (`scrud_django.registration.check_representations`): its
    one ``ResourceType`` row holds one schema and context, which every API
    serving it checks writes against. So is a version's computed type
    whose ``schema_func``, ``context_func`` or slug differs from the spec
    this label registered it with before
    (`scrud_django.registration._refuse_other_computed`): the version's
    documents of it are its declaration's. An own-model router factory
    registering documents for a type the version serves through a type
    spec is ``ImproperlyConfigured`` too
    (`scrud_django.registration.claim_router_documents`). Between
    unversioned registrations alone, hooks keep
    `scrud_django.core.types.register_type_options`' rules. An unversioned
    build that fails after registering its types
    withdraws their claims, and with them the registrations it left
    pending on a database error (which would write its row on the type's
    next read), so that a corrected one may register another schema or
    context; an earlier build's claims stand, and its pending
    registrations stay pending. (A version's failed first build forgets
    the label's hooks, catalog entries, documents, claims and pending
    registrations, `_forget_version`, but not a ``ResourceType`` row it
    wrote.) The hooks, ``ResourceType`` row (when written) and
    service-catalog entry the failed unversioned build recorded stay until
    a registration replaces them, so a version's other hooks, or another
    slug's, are refused against them (follow-up
    ``failed-build-leftovers``).
    `based_on` (an API this function built; ``TypeError`` without a
    `label`) declares it as that API's declaration
    (`VersionDeclaration`: its specs and router factories, not its built
    routers) with `remove`, then `replace`, then `add` (specs) and
    `add_routers` applied, keyed by slug or prefix (``ImproperlyConfigured``
    to remove or replace a key the base lacks, or to add one it has); each
    is built afresh for this version. The API is a `ScrudNinjaAPI`, whose
    ``scrud_declaration`` a later version is based on.

    With `action_policies` (the default; None inherits `based_on`'s), the API
    serves the ``ActionPolicy`` type (``action-policies/``,
    `scrud_django.outbox.policies.outbox_type_specs`) when the
    ``scrud_django.outbox`` app is installed; ``False`` serves none.

    With `families` (the default), the API serves type families
    (`scrud_django.core.families`): the built-in ``TypeFamily`` and
    ``TypeDefinition`` types (`scrud_django.families.family_type_specs`),
    the computed ``my-work`` type (`scrud_django.families.my_work_type_spec`),
    and, mounted last at its root, after every other router (those added
    to it later aside), the family router
    (`scrud_django.ninja.families.family_router`): every stored type a
    family serves in the API (its label, or unversioned) at
    ``<type_slug>/`` and ``<type_slug>/<key>/`` (``family-list``,
    ``family-detail``), answering as a type's routes do; a path that is no
    such type matches none of its patterns, and falls through to what the
    URLconf mounts after the API. Without, neither. Not given (``None``),
    it is `based_on`'s (carried forward, as its declaration is), else
    true."""
    if "auth" in ninja_kwargs:
        raise TypeError(
            "scrud_django.ninja.api() takes no auth: scrud resolves the user of "
            "each request itself (scoped_rbac.ninja.resolve_user)."
        )
    # `label` names the version, and keys scrud's per-version registries;
    # ``version`` is ninja's (OpenAPI's ``info.version``).
    if label is None:
        given = [
            name
            for name, value in (
                ("based_on", based_on),
                ("deprecated", deprecated),
                ("sunset", sunset),
                ("deprecation_link", deprecation_link),
                ("sunset_link", sunset_link),
            )
            if value is not None
        ]
        if given:
            raise TypeError(
                f"api({', '.join(given)}=...) needs a label (an API version)."
            )
    declaration = _declaration(
        types=types,
        routers=routers,
        based_on=based_on,
        add=add,
        add_routers=add_routers,
        replace=replace,
        remove=remove,
        versioned=label is not None,
    )
    if families is None:
        # Carried forward from the base, as its declaration is.
        families = True if based_on is None else based_on.scrud_families
    if action_policies is None:
        action_policies = True if based_on is None else based_on.scrud_action_policies
    if urls_namespace is None:
        urls_namespace = (
            DEFAULT_NAMESPACE if label is None else f"{DEFAULT_NAMESPACE}-{label}"
        )
    api_version = None
    if label is not None:
        api_version = ApiVersion(
            label=label,
            urls_namespace=urls_namespace,
            deprecated=deprecated,
            sunset=sunset,
            deprecation_link=deprecation_link,
            sunset_link=sunset_link,
        )
        ninja_kwargs.setdefault("version", label)
    # No interactive docs or OpenAPI document unless asked for (the DRF
    # routes serve none); a GET and its HEAD share an operation id, so a
    # document turned on is not strictly valid (follow-up
    # `ninja-openapi-head-operation-id`).
    ninja_kwargs.setdefault("docs_url", None)
    ninja_kwargs.setdefault("openapi_url", None)
    specs = [
        *built_in_type_specs(),
        *((*family_type_specs(), my_work_type_spec()) if families else ()),
        *(ui_specs() if ui_types else ()),
        *(outbox_type_specs() if action_policies else ()),
        *declaration.types,
    ]
    # Before any side effect: nothing is registered, nor any API built.
    _check_specs(specs)
    if api_version is None:
        # A type IRI is one kind, and a stored type has one representation,
        # in the process, unversioned or by a version: another is refused
        # before anything is registered.
        registration.check_representations(specs)
        # The claims of the specs the build registers, which a failed build
        # withdraws with what they left pending (an earlier build's claims
        # stand): a corrected api() may then register another schema or
        # context (the hooks, written row and catalog entry it recorded
        # stay: `failed-build-leftovers`).
        claimed = []
        try:
            return _build(
                label=None,
                api_version=None,
                urls_namespace=urls_namespace,
                declaration=declaration,
                specs=specs,
                ninja_kwargs=ninja_kwargs,
                claimed=claimed,
                families=families,
                action_policies=action_policies,
            )
        except BaseException:
            registration._withdraw_claims(claimed)
            raise
    served = ServedSet(
        types={spec.slug: spec.resource_type_uri for spec in specs},
        routers=declaration.routers,
        api_version=api_version,
        openapi_version=ninja_kwargs["version"],
    )
    # One build of a label at a time, whole.
    with building_version(label):
        # A label's declaration is fixed for the process: one served
        # otherwise (or with another version: namespace, deprecation,
        # OpenAPI version) is refused before anything is registered.
        # Declared alike (its URLconf imported again, or the label built by
        # a second URLconf), it is registered again in place: nothing of it
        # is forgotten, at any moment.
        declared = check_served(label, served)
        # As is a stored type's representation other than the process
        # registered (unversioned, by another version, or by this label's
        # declaration before).
        registration.check_representations(specs, label=label)
        earlier_version = core_versions.versions().get(label)
        register_version(api_version)
        try:
            built = _build(
                label=label,
                api_version=api_version,
                urls_namespace=urls_namespace,
                declaration=declaration,
                specs=specs,
                ninja_kwargs=ninja_kwargs,
                families=families,
                action_policies=action_policies,
            )
        except BaseException:
            if declared is None:
                # The label's first build failed: it declares nothing, and
                # leaves nothing of it behind (no URLconf routes it). This
                # build is the label's only one (`building_version` refuses
                # one within it), so nothing of another build of the label
                # is forgotten; registrations made under the label outside
                # api() (govern(label=...), register_type_options(label=...))
                # are (follow-up versioned-failed-build-reset).
                _forget_version(label)
                if earlier_version is not None:
                    register_version(earlier_version)
            raise
        # Recorded once built: a failed build pins no declaration.
        declare_served(label, served)
        return built


def _build(
    *,
    label,
    api_version,
    urls_namespace,
    declaration,
    specs,
    ninja_kwargs,
    claimed=None,
    families=True,
    action_policies=True,
) -> ScrudNinjaAPI:
    """`api`'s API, once its specs are checked (and a version's
    declaration): its types registered, its routers built and mounted (with
    `families`, the family router last).
    The claim of each spec registered (`registration._Claim`, standing; a
    built-in type's spec claims none) is appended to `claimed`, when
    given."""
    scrud_api = ScrudNinjaAPI(
        urls_namespace=urls_namespace, default_router=ScrudfulRouter(), **ninja_kwargs
    )
    ctx = ApiContext(label=label, urls_namespace=urls_namespace)
    scrud_api.scrud_version = api_version
    scrud_api.scrud_context = ctx
    scrud_api.scrud_declaration = declaration
    scrud_api.scrud_specs = tuple(specs)
    scrud_api.scrud_families = families
    scrud_api.scrud_action_policies = action_policies
    # The routers mounted, by prefix.
    mounted = {}
    type_routes = []
    computed_routes = []
    # Each marked route's type slug, by route name.
    route_slugs = {}
    # The renderers each route's DRF view negotiates among, by route name.
    offers = {
        services.SERVICES_ROUTE: negotiation.api_view_renderers(),
        **{
            name: negotiation.api_view_renderers(media_type)
            for name, (_, media_type) in router_kinds.COLLECTION_ROUTES.items()
        },
    }
    # A version's types are registered as its own (their hooks, slugs and
    # catalog entries); an unversioned API's as before (`label` None).
    for spec in specs:
        spec._register(label=label, claims=claimed)
    # Each router is built afresh for each API, a version's for it: ninja
    # 1.7.3 binds a router to each API it is mounted on (cloning its
    # operations), but a router's link closures are its API's (`ctx`), so
    # one carried forward must be built again. The ScrudfulRouters first
    # (scrudful: a path mounted before one of their HSR routes must not
    # shadow it).
    for spec in specs:
        if spec.kind == "json":
            router = router_kinds.type_router(spec, ctx=ctx)
            scrud_api.add_router(f"{spec.slug}/", router)
            mounted[f"{spec.slug}/"] = router
            type_routes.extend((f"{spec.slug}-list", f"{spec.slug}-detail"))
            route_slugs[f"{spec.slug}-list"] = spec.slug
            route_slugs[f"{spec.slug}-detail"] = spec.slug
            offers[f"{spec.slug}-list"] = negotiation.resource_renderers()
            offers[f"{spec.slug}-detail"] = negotiation.resource_renderers(
                spec.document_media_type, router_kinds.DOCUMENT_METHODS
            )
    scrud_api.add_router("services/", services.services_router())
    # scoped-rbac's role routers read UNIFORM_ERRORS when built (scrudful's
    # 400, 412 and 428 as problem details, or not): built as with them on,
    # each answer then follows the setting per request
    # (errors.answer_natively_when_off), as on DRF.
    with errors.building_with_uniform_errors_on():
        scrud_api.add_router("", scoped_rbac_router())
    registration.register_role_services(label=label)
    for spec in specs:
        if spec.kind == "computed":
            if label is not None:
                # The version's own documents of its computed type, which
                # its Links name (core.computed.computed_link).
                schema_func, context_func = spec.document_functions()
                documents.register_documents(
                    label,
                    spec.resource_type_uri,
                    slug=spec.slug,
                    schema=schema_func,
                    context=context_func,
                )
            router = computed.computed_router(spec, ctx=ctx)
            scrud_api.add_router(f"{spec.slug}/", router)
            mounted[f"{spec.slug}/"] = router
            computed_routes.append(f"{spec.slug}-detail")
            route_slugs[f"{spec.slug}-detail"] = spec.slug
            offers[f"{spec.slug}-detail"] = negotiation.resource_renderers()
        elif spec.kind != "json":
            raise ImproperlyConfigured(
                f"The type {spec.resource_type_uri} has the kind {spec.kind!r}."
            )
    # The documents the lists' Links name.
    scrud_api.add_router("", router_kinds.collections_router())
    if label is not None:
        # The documents a version generates from its own code (its computed
        # types' and its own-model routers'), which their Links name.
        scrud_api.add_router("", router_kinds.type_documents_router(ctx))
    # The app's own routers, after scrud's.
    for prefix, router in declaration.routers.items():
        if not isinstance(router, ninja.Router):
            # A version's factory registers its documents under the slug of
            # its prefix (ApiContext.register_documents).
            with building_router(label, prefix):
                router = router(ctx)
            if not isinstance(router, ninja.Router):
                raise TypeError(
                    f"api(): the router factory at {prefix!r} returned "
                    f"{router!r}, not a ninja.Router."
                )
        scrud_api.add_router(prefix, router)
        mounted.setdefault(prefix, router)
    scrud_api.scrud_routers = MappingProxyType(mounted)
    # Each route's type slug for its core mark (`mark_core_routes`): the
    # family routes' type is the request's, none fixed.
    marks = dict(route_slugs)
    if families:
        # Last: its patterns match only the types a family serves here, so
        # every other path reaches the routes after it. Not a fixed slug
        # (it serves no first segment of its own).
        scrud_api.add_router(
            "",
            family_routes.family_router(
                converter=family_routes.register_family_converter(label), ctx=ctx
            ),
        )
        # Where a definition's slug is checked for routes the family route
        # would shadow (core.type_definitions).
        core_urls.note_family_api(urls_namespace, label)
        for name in FAMILY_ROUTES.values():
            type_routes.append(name)
            offers[name] = negotiation.resource_renderers()
            marks[name] = None
    scrud_routes = frozenset(
        [
            *type_routes,
            *computed_routes,
            *router_kinds.COLLECTION_ROUTES,
            services.SERVICES_ROUTE,
        ]
    )
    entry.authenticate_first(
        scrud_api,
        lambda name: name in scrud_routes or name.startswith(SCOPED_RBAC_ROUTES),
    )
    errors.install(scrud_api)
    computed.refuse_the_anonymous(scrud_api, computed_routes)
    router_kinds.method_not_allowed_as_drf(
        scrud_api, [*router_kinds.COLLECTION_ROUTES, *computed_routes]
    )
    errors.answer_natively_when_off(scrud_api)
    # The scrudful routers' routes, whose CORS preflight scrudful answers
    # before the DRF view.
    described = frozenset([*type_routes, services.SERVICES_ROUTE])
    negotiation.negotiate_as_drf(scrud_api, offers, described=described)
    router_kinds.vary_on_accept(scrud_api, scrud_routes, described=described)
    router_kinds.as_drf_api_views(
        scrud_api, [*router_kinds.COLLECTION_ROUTES, *computed_routes]
    )
    services.as_drf_api_view_function(
        scrud_api, [services.SERVICES_ROUTE], services.SERVICES_METHODS
    )
    if api_version is not None:
        # Every route of a version answers serving its label; inside the
        # route marks, which name the outermost view.
        serve_version(scrud_api)
    # Last: the views the URLconf serves are marked as the core's, and the
    # types' routes noted in the API's namespace (where the UI finds them).
    router_kinds.mark_core_routes(scrud_api, marks)
    note_api_routes(route_slugs.values(), namespace=urls_namespace)
    # Every first segment the API's code mounts (add_router noted the
    # routers'): its types' slugs and scrud's own routes.
    note_fixed_slugs(urls_namespace, [*route_slugs.values(), *RESERVED_SLUGS])
    if api_version is not None:
        note_built(scrud_api)
    return scrud_api


def _reset_version(label: str) -> None:
    """Forget the API version `label` in this process (as
    `_forget_version`), once no build of it is running (taking
    `building_version`: within a build of it, ``ImproperlyConfigured``),
    so that it may be declared afresh, with another served set. For tests
    only (a test that declares one label differently from another): a
    served label is never forgotten, as the routes of every URLconf
    building it read its registrations."""
    with building_version(label):
        _forget_version(label)


def _forget_version(label: str) -> None:
    """Forget what this process recorded of the API version `label`: its
    registration and declaration (`register_version`,
    `scrud_django.ninja.versions.declare_served`), its types' options and
    slugs, its catalog entries, its documents, its governed-model
    registrations, and its claims on its types' IRIs with the
    registrations it left pending (`registration._forget_representations`),
    those made under the label outside ``api()`` included. A
    ``ResourceType`` row it wrote stays: the row is the type's, not the
    version's. So do the routes noted in its namespace
    (`scrud_django.core.urls.note_api_routes`, as a build ends): after
    `_reset_version` of a built label, its namespace is still among
    `scrud_django.core.urls.api_namespaces`. Run
    holding `building_version(label)`: by `_reset_version` (a test's
    reset), and by `api` when the label's first build fails."""
    core_versions._forget_version(label)
    ninja_versions._forget_version(label)
    core_types._forget_version(label)
    documents.clear_documents(label)
    service_catalog.forget_version(label)
    transitions._forget_version(label)
    registration._forget_representations(label)
