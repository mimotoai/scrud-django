"""A scrud ninja API built with ``action_policies=False``
(`tests.test_action_policy_routes`), at ``/off/`` (namespace
``action-policies-off``): no ``action-policies/`` route."""

from django.urls import path

import scrud_django.ninja

API = scrud_django.ninja.api(
    urls_namespace="action-policies-off", action_policies=False, ui_types=False
)

urlpatterns = [path("off/", API.urls)]
