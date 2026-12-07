"""The ninja front end's family router: one per API, mounted last at its
root, serving every type a family serves there (types defined through the
API, `scrud_django.core.families`) with `type_router`'s operations, at
``<type_slug>/`` (``family-list``) and ``<type_slug>/<slug>/``
(``family-detail``).

Django never tries a later pattern once one matches, even when its view
answers 404, so the router's ``type_slug`` is a path converter matching only
the slug of a type the API serves by family (`FamilyTypeConverter`): any
other path does not match, and resolution goes on to what the URLconf
mounts after the API (an app's own API, a plain view, the UI)."""

from scrudful.ninja import ScrudfulRouter

from scrud_django.core.families import (  # noqa: F401 (re-exported)
    FamilySlug,
    FamilyTypeConverter,
    register_family_converter,
)
from scrud_django.core.urls import FAMILY_ROUTES, FAMILY_TYPE_KWARG
from scrud_django.ninja import routers
from scrud_django.ninja.versions import ApiContext

#: The path parameter naming the family type (`FamilyTypeConverter`).
TYPE_SLUG = FAMILY_TYPE_KWARG

#: The operation ids' prefix: ``family_list``, ``family_create``,
#: ``family_retrieve``, ``family_replace``, ``family_destroy``.
OPERATION_PREFIX = "family"


def family_type(request):
    """The type the family route serving `request` resolved (its
    ``type_slug``, a `FamilySlug`)."""
    return request.resolver_match.kwargs[TYPE_SLUG].resource_type


class FamilyTypes:
    """The type of the family router (`routers.type_operations`): the one
    its path names (`family_type`), none without a request (scrudful's
    describe mode); every method (`routers.ROUTED_METHODS`); no document
    media type."""

    methods = routers.ROUTED_METHODS
    document_media_type = None

    def read(self, request, using):
        """The type the request's path resolved (read on `type_db` by the
        converter, whatever `using`); ``None`` without a request."""
        return None if request is None else family_type(request)

    def slug(self, request):
        """The type's slug, ``None`` without a request."""
        return None if request is None else family_type(request).slug


def family_router(
    *,
    converter: str,
    ctx: ApiContext | None = None,
    urls_namespace: str | None = None,
) -> ScrudfulRouter:
    """The family router of an API, for its root (``""``): `type_router`'s
    operations, the same methods, conditional requests, negotiation, errors
    and answers, at ``"/{<converter>:type_slug}/"`` (``family-list``) and
    ``"/{<converter>:type_slug}/{slug}/"`` (``family-detail``), the type
    read from the path (`FamilyTypes`); `converter` is the name
    `register_family_converter` gave the API's converter. `ctx` and
    `urls_namespace` are `type_router`'s.

    Its HTTP Schema Resources (``_hsr/type_slug``, ``_hsr/type_slug.slug``)
    describe no type: without a request there is none, so they name no
    schema or context Links (each response names its type's)."""
    router = routers.types_router()
    segment = f"/{{{converter}:{TYPE_SLUG}}}/"
    routers.type_operations(
        router,
        FamilyTypes(),
        routers.api_context(ctx, urls_namespace),
        list_path=segment,
        item_path=f"{segment}{{slug}}/",
        list_name=FAMILY_ROUTES["list"],
        item_name=FAMILY_ROUTES["detail"],
        operation_prefix=OPERATION_PREFIX,
        type_slug=True,
    )
    return router
