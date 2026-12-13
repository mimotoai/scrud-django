"""The DRF routes of the ``ActionPolicy`` type (#63), served as the families'
types are (`scrud_django.drf.families`), through the same write path as the UI
types', with the type's write hook (`prepare_action_policy_write`)."""

import functools

from scrudful.rest_framework import scrudful_viewset

from scrud_django.drf.ui import UIContentValidationMixin
from scrud_django.drf.views import ResourceViewSet
from scrud_django.outbox.policies import (
    outbox_type_specs,
    prepare_action_policy_write,
)
from scrud_django.registration import resource_type_urls


@scrudful_viewset
class ActionPolicyViewSet(UIContentValidationMixin, ResourceViewSet):
    prepare_write = staticmethod(prepare_action_policy_write)


def action_policy_urls():
    """The DRF routes of the ``ActionPolicy`` type (`outbox_type_specs`; none
    without the outbox app), each type registered first (`TypeSpec.register`)."""
    urls = []
    for spec in outbox_type_specs():
        urls.extend(
            spec.register(
                urls_func=functools.partial(
                    resource_type_urls, viewset_class=ActionPolicyViewSet
                )
            )
        )
    return urls
