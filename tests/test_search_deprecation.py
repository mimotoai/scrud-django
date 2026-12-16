"""The test run indexes nothing: the settings configure haystack's simple
backend and no signal processor, so no test writes an index on disk. The
adapter's own tests connect its processor (`tests/conftest.py`'s ``indexed``).

The adapter is deprecated: the processor and `ResourceIndex` each warn
(`DeprecationWarning`) once a process, at the line that builds them, and the
system check ``scrud_django.W020`` warns while ``HAYSTACK_SIGNAL_PROCESSOR``
names the processor. The check imports no haystack.
"""

import warnings

import pytest
from django.apps import apps
from django.test import override_settings
from haystack import connection_router, connections
from haystack.backends.simple_backend import SimpleSearchBackend
from haystack.signals import BaseSignalProcessor

from scrud_django import search
from scrud_django.checks import check_haystack_adapter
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


PROCESSOR_PATH = "scrud_django.search.OnCommitSignalProcessor"
INDEX_PATH = "scrud_django.search_indexes.ResourceIndex"
PROCESSOR = r"^scrud_django\.search\.OnCommitSignalProcessor is deprecated"
INDEX = r"^scrud_django\.search_indexes\.ResourceIndex is deprecated"


def test_setting_up_the_processor_warns(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=PROCESSOR) as caught:
        processor = OnCommitSignalProcessor(connections, connection_router)
    try:
        (w,) = caught
        assert w.filename == __file__
        assert str(w.message) == search.deprecation_message(PROCESSOR_PATH)
    finally:
        processor.teardown()


def test_building_the_index_warns(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=INDEX) as caught:
        ResourceIndex()
    (w,) = caught
    assert w.filename == __file__
    assert str(w.message) == search.deprecation_message(INDEX_PATH)


def test_each_path_warns_once_a_process(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning):
        ResourceIndex()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ResourceIndex()
    assert caught == []

    processors = []
    try:
        with pytest.warns(DeprecationWarning, match=PROCESSOR) as first:
            processors.append(OnCommitSignalProcessor(connections, connection_router))
        assert len(first) == 1
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            processors.append(OnCommitSignalProcessor(connections, connection_router))
        assert caught == []
        # Paths are independent: the processor having warned, the index still does.
        monkeypatch.setattr(search, "_WARNED", {PROCESSOR_PATH})
        with pytest.warns(DeprecationWarning, match=INDEX):
            ResourceIndex()
    finally:
        for processor in processors:
            processor.teardown()


def test_a_warning_turned_into_an_error_is_raised_again(monkeypatch):
    monkeypatch.setattr(search, "_WARNED", set())
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        with pytest.raises(DeprecationWarning):
            ResourceIndex()
        with pytest.raises(DeprecationWarning):
            ResourceIndex()


def test_the_message_names_the_removal_and_what_to_do():
    assert search.deprecation_message(PROCESSOR_PATH) == (
        f"{PROCESSOR_PATH} is deprecated and will be removed in scrud-django "
        "0.23.0: scrud never queries its index. Remove HAYSTACK_SIGNAL_PROCESSOR "
        "unless you query the haystack index yourself; a database-backed "
        "SearchDocument is planned (scrud-django issue #67)."
    )


def test_the_check_warns_while_the_processor_is_configured():
    with override_settings(HAYSTACK_SIGNAL_PROCESSOR=PROCESSOR_PATH):
        (found,) = check_haystack_adapter(None)
    assert found.id == "scrud_django.W020"
    assert found.msg == search.deprecation_message(PROCESSOR_PATH)
    assert "SILENCED_SYSTEM_CHECKS" in found.hint
    assert "Search (deprecated)" in found.hint


def test_the_check_is_quiet_when_unset_or_another_processor():
    assert check_haystack_adapter(None) == []
    with override_settings(
        HAYSTACK_SIGNAL_PROCESSOR="haystack.signals.RealtimeSignalProcessor"
    ):
        assert check_haystack_adapter(None) == []


def test_the_check_module_imports_no_haystack():
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['haystack'] = None; "
        "import scrud_django.search_deprecation, scrud_django.checks"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
