"""The test run indexes nothing: the settings configure haystack's simple
backend and no signal processor, so no test writes an index on disk. The
adapter's own tests connect its processor (`tests/conftest.py`'s ``indexed``).
"""

import pytest
from django.apps import apps
from haystack.backends.simple_backend import SimpleSearchBackend
from haystack.signals import BaseSignalProcessor

from scrud_django.registration import ResourceRegistration

from .fixtures import *  # noqa
from .fixtures import register_test_types


def test_the_test_settings_configure_no_index_on_disk():
    from django.conf import settings

    from tests import settings as test_settings

    assert not hasattr(settings, "HAYSTACK_SIGNAL_PROCESSOR")
    assert settings.HAYSTACK_CONNECTIONS["default"]["ENGINE"] == (
        "haystack.backends.simple_backend.SimpleEngine"
    )
    assert not hasattr(test_settings, "WHOOSH_INDEX")
    assert type(apps.get_app_config("haystack").signal_processor) is BaseSignalProcessor


@pytest.mark.django_db
def test_a_resource_written_with_the_test_settings_indexes_nothing(
    monkeypatch, partner_profile_post_data, django_capture_on_commit_callbacks
):
    calls = []
    monkeypatch.setattr(
        SimpleSearchBackend, "update", lambda self, *a, **kw: calls.append("update")
    )
    monkeypatch.setattr(
        SimpleSearchBackend, "remove", lambda self, *a, **kw: calls.append("remove")
    )

    register_test_types()
    with django_capture_on_commit_callbacks(execute=True):
        resource = ResourceRegistration.register(
            content=partner_profile_post_data, register_type="partner-profiles"
        )
    with django_capture_on_commit_callbacks(execute=True):
        resource.delete()

    assert calls == []
