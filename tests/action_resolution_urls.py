"""An API version of its own, ``action-v1`` at ``/action-v1/``
(`tests.test_action_resolution`), serving one stored type, `GUARDED`, whose
``object_checks`` refuse a hidden object (``"hidden": true``): the version's hooks, which the
outbox sender reads under ``SCRUD_OUTBOX["API_VERSION"]``. Imported only
through ``ROOT_URLCONF`` (``core.types.ensure_hooks_loaded``), as a sender
process that never served a request loads it; the test names its label and
IRI rather than importing them. The label is its own."""

from django.urls import path

import scrud_django.ninja
from scrud_django import registration

LABEL = "action-v1"
GUARDED = "https://action-resolution.test/types/Guarded"


def refuse_hidden(request, resource_type, obj):
    return obj.get("hidden") is not True


guarded_spec = registration.json_resource_type_spec(
    GUARDED,
    "action-guarded",
    schema_func=lambda: {
        "$id": GUARDED,
        "$schema": "http://json-schema.org/draft-04/schema",
        "title": "Guarded",
        "type": "object",
    },
    context_func=lambda: {
        "ex": "http://example.org/guarded#",
        "@type": "http://example.org/guarded#Guarded",
    },
    object_checks=(refuse_hidden,),
)

API = scrud_django.ninja.api(label=LABEL, types=[guarded_spec], ui_types=False)

urlpatterns = [path("action-v1/", API.urls)]
