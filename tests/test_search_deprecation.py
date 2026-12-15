"""The test run indexes nothing: the settings configure haystack's simple
backend and no signal processor, so no test writes an index on disk. The
adapter's own tests connect its processor (`tests/conftest.py`'s ``indexed``).
"""

import warnings

import pytest
from django.apps import apps
from haystack import connection_router, connections
from haystack.backends.simple_backend import SimpleSearchBackend
from haystack.signals import BaseSignalProcessor

from scrud_django import search
from scrud_django.registration import ResourceRegistration
from scrud_django.search import OnCommitSignalProcessor
from scrud_django.search_indexes import ResourceIndex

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
    monkeypatch.setattr(search, "_WARNED", set())
    monkeypatch.setattr(
        SimpleSearchBackend, "update", lambda self, *a, **kw: calls.append("update")
    )
    monkeypatch.setattr(
        SimpleSearchBackend, "remove", lambda self, *a, **kw: calls.append("remove")
    )

    register_test_types()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with django_capture_on_commit_callbacks(execute=True):
            resource = ResourceRegistration.register(
                content=partner_profile_post_data, register_type="partner-profiles"
            )
        with django_capture_on_commit_callbacks(execute=True):
            resource.delete()

    assert calls == []
    assert not [w for w in caught if str(w.message).startswith("scrud_django.search")]


PROCESSOR = r"^scrud_django\.search\.OnCommitSignalProcessor is deprecated"
INDEX = r"^scrud_django\.search_indexes\.ResourceIndex is deprecated"


def test_setting_up_the_processor_warns(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=PROCESSOR):
        processor = OnCommitSignalProcessor(connections, connection_router)
    processor.teardown()


def test_building_the_index_warns(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=INDEX):
        ResourceIndex()


def test_each_path_warns_once_a_process(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning):
        ResourceIndex()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ResourceIndex()
    assert caught == []


def test_the_message_says_what_replaces_it_and_what_to_do():
    message = search.deprecation_message("scrud_django.search.OnCommitSignalProcessor")
    assert "kept for one release" in message
    assert "SearchDocument" in message
    assert "HAYSTACK_SIGNAL_PROCESSOR" in message
