"""The test run indexes nothing: the settings configure haystack's simple
backend and no signal processor, so no test writes an index on disk. The
adapter's own tests connect its processor (`tests/conftest.py`'s ``indexed``).

The adapter is deprecated: the processor and `ResourceIndex` each warn
(`DeprecationWarning`) once a process, at the line that builds them. Two
system checks report it: ``scrud_django.W020`` while
``HAYSTACK_SIGNAL_PROCESSOR`` names the processor, and ``scrud_django.W021``
while haystack is installed and a ``HAYSTACK_CONNECTIONS`` entry does not
exclude ``ResourceIndex``. Neither imports haystack.
"""

import warnings

import pytest
from django.apps import apps
from django.conf import settings
from django.test import override_settings
from haystack import connection_router, connections
from haystack.backends.simple_backend import SimpleSearchBackend
from haystack.signals import BaseSignalProcessor

from scrud_django import search
from scrud_django.checks import check_haystack_adapter, check_haystack_index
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
    processors = []
    try:
        with pytest.warns(DeprecationWarning, match=PROCESSOR) as caught:
            processors.append(OnCommitSignalProcessor(connections, connection_router))
        (w,) = caught
        assert w.filename == __file__
        assert str(w.message) == search.deprecation_message(PROCESSOR_PATH)
    finally:
        for processor in processors:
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


def test_the_processor_warns_before_it_connects_anything(monkeypatch):
    """``setup`` calls ``warn_deprecated`` first, so a warning turned into an
    error leaves nothing connected: at the call, no receiver is added yet."""
    from django.db.models.signals import post_delete, post_save

    before = (len(post_save.receivers), len(post_delete.receivers))
    seen = []

    def warn_deprecated(path, stacklevel=2):
        seen.append((len(post_save.receivers), len(post_delete.receivers)))
        raise DeprecationWarning(path)

    monkeypatch.setattr(search, "warn_deprecated", warn_deprecated)
    with pytest.raises(DeprecationWarning):
        OnCommitSignalProcessor(connections, connection_router)
    assert seen == [before]
    assert (len(post_save.receivers), len(post_delete.receivers)) == before


def test_ignoring_the_deprecation_restores_the_once_a_process_flags(monkeypatch):
    from .fixtures import ignoring_search_deprecation

    snapshot = {PROCESSOR_PATH}
    monkeypatch.setattr(search, "_WARNED", set(snapshot))
    with ignoring_search_deprecation():
        ResourceIndex()
        assert INDEX_PATH in search._WARNED
    assert search._WARNED == snapshot
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        with pytest.raises(DeprecationWarning, match=INDEX):
            ResourceIndex()


def test_ignoring_the_deprecation_ignores_only_the_adapters_warning(monkeypatch):
    from .fixtures import ignoring_search_deprecation

    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match="something else") as caught:
        with ignoring_search_deprecation():
            warnings.warn(
                "something else is deprecated", DeprecationWarning, stacklevel=2
            )
            ResourceIndex()
    assert [str(w.message) for w in caught] == ["something else is deprecated"]


def test_haystack_honours_the_exclusion_of_the_index(monkeypatch):
    from haystack.exceptions import NotHandled
    from haystack.utils.loading import UnifiedIndex

    from scrud_django.models import Resource

    monkeypatch.setattr(search, "_WARNED", set())
    with pytest.warns(DeprecationWarning, match=INDEX):
        unified = UnifiedIndex()
        assert isinstance(unified.get_index(Resource), ResourceIndex)

    monkeypatch.setattr(search, "_WARNED", set())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        unified = UnifiedIndex(excluded_indexes=[INDEX_PATH])
        with pytest.raises(NotHandled):
            unified.get_index(Resource)
    assert not [w for w in caught if str(w.message).startswith(INDEX_PATH)]


def test_the_message_names_the_removal_and_what_to_do():
    assert search.deprecation_message(PROCESSOR_PATH) == (
        f"{PROCESSOR_PATH} is deprecated and will be removed in scrud-django "
        "0.24.0: scrud never queries its index. Remove HAYSTACK_SIGNAL_PROCESSOR, "
        "or point it at haystack's RealtimeSignalProcessor (or your own) if "
        "your own models need signal indexing, as scrud's processor indexes "
        "every model with an index; if you query resources through haystack, "
        'copy the adapter first (README "Search (deprecated)"); a '
        "database-backed SearchDocument is planned (scrud-django issue #67)."
    )


def test_the_index_message_says_to_exclude_it_not_to_drop_the_processor():
    message = search.deprecation_message(INDEX_PATH)
    assert message.startswith(
        f"{INDEX_PATH} is deprecated and will be removed in scrud-django 0.24.0: "
        "scrud never queries its index."
    )
    assert f'"EXCLUDED_INDEXES": ["{INDEX_PATH}"]' in message
    assert "HAYSTACK_CONNECTIONS" in message
    assert "remove haystack if nothing else uses it" in message
    assert "copy the adapter into your project first" in message
    assert "scrud-django issue #67" in message
    assert "HAYSTACK_SIGNAL_PROCESSOR" not in message


def test_the_check_warns_while_the_processor_is_configured():
    with override_settings(HAYSTACK_SIGNAL_PROCESSOR=PROCESSOR_PATH):
        (found,) = check_haystack_adapter(None)
    assert found.id == "scrud_django.W020"
    assert found.msg == search.deprecation_message(PROCESSOR_PATH)
    assert "SILENCED_SYSTEM_CHECKS" in found.hint
    assert "Search (deprecated)" in found.hint
    assert "RealtimeSignalProcessor" in found.hint
    assert "copy the adapter first" in found.hint


def test_the_check_is_quiet_when_unset_or_another_processor():
    assert check_haystack_adapter(None) == []
    with override_settings(
        HAYSTACK_SIGNAL_PROCESSOR="haystack.signals.RealtimeSignalProcessor"
    ):
        assert check_haystack_adapter(None) == []


HAYSTACK_APPS = [*settings.INSTALLED_APPS]
CONNECTION = {"ENGINE": "haystack.backends.simple_backend.SimpleEngine"}
EXCLUDING = {**CONNECTION, "EXCLUDED_INDEXES": [INDEX_PATH]}


def test_the_index_check_warns_when_a_connection_does_not_exclude_it():
    with override_settings(HAYSTACK_CONNECTIONS={"default": CONNECTION}):
        (found,) = check_haystack_index(None)
    assert found.id == "scrud_django.W021"
    assert found.msg == search.deprecation_message(INDEX_PATH)
    assert "'default'" in found.hint
    assert f'"EXCLUDED_INDEXES": ["{INDEX_PATH}"]' in found.hint
    assert "copy the adapter into your project first" in found.hint
    assert "or remove haystack if nothing else uses it" in found.hint
    assert 'SILENCED_SYSTEM_CHECKS = ["scrud_django.W021"]' in found.hint
    assert "Search (deprecated)" in found.hint


def test_the_index_check_is_quiet_when_every_connection_excludes_it():
    with override_settings(
        HAYSTACK_CONNECTIONS={"default": EXCLUDING, "other": EXCLUDING}
    ):
        assert check_haystack_index(None) == []


def test_the_index_check_names_the_connections_that_do_not_exclude_it():
    with override_settings(
        HAYSTACK_CONNECTIONS={"default": EXCLUDING, "other": CONNECTION}
    ):
        (found,) = check_haystack_index(None)
    assert "'other'" in found.hint
    assert "'default'" not in found.hint


def test_the_index_check_warns_when_another_index_is_the_only_one_excluded():
    other = {**CONNECTION, "EXCLUDED_INDEXES": ["myapp.search_indexes.OtherIndex"]}
    with override_settings(HAYSTACK_CONNECTIONS={"default": other}):
        (found,) = check_haystack_index(None)
    assert found.id == "scrud_django.W021"
    assert "'default'" in found.hint


def test_the_index_check_matches_the_exact_path_not_the_class_name():
    same_name = {
        **CONNECTION,
        "EXCLUDED_INDEXES": ["myapp.search_indexes.ResourceIndex"],
    }
    with override_settings(HAYSTACK_CONNECTIONS={"default": same_name}):
        (found,) = check_haystack_index(None)
    assert found.id == "scrud_django.W021"
    assert "'default'" in found.hint


@pytest.mark.parametrize("excluded", [None, []], ids=["none", "empty"])
def test_the_index_check_warns_when_nothing_is_excluded(excluded):
    connection = {**CONNECTION, "EXCLUDED_INDEXES": excluded}
    with override_settings(HAYSTACK_CONNECTIONS={"default": connection}):
        (found,) = check_haystack_index(None)
    assert found.id == "scrud_django.W021"
    assert "'default'" in found.hint


def test_the_index_check_warns_when_haystack_is_listed_by_its_app_config():
    listed = [
        "haystack.apps.HaystackConfig" if app == "haystack" else app
        for app in HAYSTACK_APPS
    ]
    assert listed != HAYSTACK_APPS
    with override_settings(
        INSTALLED_APPS=listed, HAYSTACK_CONNECTIONS={"default": CONNECTION}
    ):
        (found,) = check_haystack_index(None)
    assert found.id == "scrud_django.W021"


def test_the_index_check_is_quiet_without_haystack_installed():
    apps_without = [app for app in HAYSTACK_APPS if app != "haystack"]
    with override_settings(
        INSTALLED_APPS=apps_without, HAYSTACK_CONNECTIONS={"default": CONNECTION}
    ):
        assert check_haystack_index(None) == []


def test_the_index_check_is_quiet_without_connections():
    with override_settings():
        del settings.HAYSTACK_CONNECTIONS
        assert check_haystack_index(None) == []


def test_the_two_checks_are_independent():
    with override_settings(
        HAYSTACK_SIGNAL_PROCESSOR=PROCESSOR_PATH,
        HAYSTACK_CONNECTIONS={"default": CONNECTION},
    ):
        found = check_haystack_adapter(None) + check_haystack_index(None)
    assert [f.id for f in found] == ["scrud_django.W020", "scrud_django.W021"]


def _run(code):
    import subprocess
    import sys
    from pathlib import Path

    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return done


def test_the_check_module_imports_no_haystack():
    _run(
        "import sys; sys.modules['haystack'] = None; "
        "import scrud_django.search_deprecation, scrud_django.checks"
    )


# The startup child below configures the test SETTINGS, which with
# SCRUD_TEST_PG_HOST or SCRUD_TEST_MYSQL_HOST set name a real server's
# non-test database; running the checks registers resource types there. It
# uses in-memory SQLite for every alias the settings define.
IN_MEMORY_DATABASES = """
from tests.settings import SETTINGS

SETTINGS = {
    **SETTINGS,
    "DATABASES": {
        alias: {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
        for alias in SETTINGS["DATABASES"]
    },
}
"""


def test_the_checks_run_without_haystack():
    """With haystack unimportable the checks still answer: a lazy import of
    ``scrud_django.search`` inside one would crash every project that lacks
    the ``search`` extra."""
    _run(
        f"""
import sys
sys.modules["haystack"] = None
import django
from django.conf import settings

settings.configure(
    INSTALLED_APPS=["django.contrib.contenttypes"],
    HAYSTACK_CONNECTIONS={{"default": {{}}}},
)
django.setup()
from scrud_django.checks import check_haystack_adapter, check_haystack_index

assert check_haystack_adapter(None) == []
assert check_haystack_index(None) == []
settings.HAYSTACK_SIGNAL_PROCESSOR = {PROCESSOR_PATH!r}
(found,) = check_haystack_adapter(None)
assert found.id == "scrud_django.W020", found
assert check_haystack_index(None) == []
"""
    )


def test_starting_django_with_the_processor_warns_once_and_the_check_runs():
    _run(
        f"""
{IN_MEMORY_DATABASES}
import warnings
import django
from django.conf import settings

settings.configure(
    **SETTINGS, HAYSTACK_SIGNAL_PROCESSOR={PROCESSOR_PATH!r}
)
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    django.setup()
mine = [
    w for w in caught
    if issubclass(w.category, DeprecationWarning)
    and str(w.message).startswith({PROCESSOR_PATH!r})
]
assert len(mine) == 1, [str(w.message) for w in caught]

from django.db import connections

for alias in connections:
    database = connections[alias].settings_dict
    assert database["ENGINE"] == "django.db.backends.sqlite3", (alias, database)
    assert database["NAME"] == ":memory:", (alias, database)

from django.apps import apps
from django.core.checks import run_checks
from scrud_django.search import OnCommitSignalProcessor

processor = apps.get_app_config("haystack").signal_processor
assert type(processor) is OnCommitSignalProcessor, processor
ids = [m.id for m in run_checks()]
assert "scrud_django.W020" in ids, ids
assert "scrud_django.W021" in ids, ids
"""
    )
