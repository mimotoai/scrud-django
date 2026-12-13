"""The DRF front end's URLconf: scrud's DRF routes. A project staying on DRF
includes it (with the ``drf`` extra) where it included ``scrud_django.urls``,
which serves the ninja API since 0.17.0."""

from django.apps import apps
from django.urls import include, path

from scrud_django import registration, ui
from scrud_django.drf.views import (
    ResourceCollectionContextView,
    ResourceCollectionSchemaView,
    get_service_list,
)

urlpatterns = [
    path("services/", get_service_list, name="services"),
    path(
        "collections-json-schema/<str:slug>/",
        ResourceCollectionSchemaView.as_view(),
        name="collections-json-schema",
    ),
    path(
        "collections-json-ld/<str:slug>/",
        ResourceCollectionContextView.as_view(),
        name="collections-json-ld",
    ),
    path("", include("scoped_rbac.urls")),
    path("semantic/", include("scoped_rbac.semantic_urls")),
]

# Served even when the database cannot register the types now (at `migrate`,
# or while it is unreachable): each is registered when it is first read
# (`registration.register_or_defer`).
urlpatterns.extend(registration.built_in_resource_type_urls())

from scrud_django.drf.families import (  # noqa: E402
    family_resource_type_urls,
    family_urls,
)

urlpatterns.extend(family_resource_type_urls())

if ui.is_enabled():
    from scrud_django.ui.types import ui_resource_type_urls

    urlpatterns.extend(ui_resource_type_urls())
    if apps.is_installed("scrud_django.ui.studio"):
        # The studio's data, as computed resources (spec E2).
        from scrud_django.ui.studio.computed import studio_computed_type_urls

        urlpatterns.extend(studio_computed_type_urls())

if apps.is_installed("scrud_django.outbox"):
    from scrud_django.drf.outbox import action_policy_urls

    urlpatterns.extend(action_policy_urls())

# Last: the family routes match only the types a family serves, so every
# other path reaches the routes after them.
urlpatterns += family_urls()

registration.register_role_services()
