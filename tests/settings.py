"""Single source of test/dev settings.

Used as ``settings.configure(**SETTINGS)`` by both ``tests/conftest.py`` and
``manage.py``.

The databases are in-memory SQLite, unless ``SCRUD_TEST_PG_HOST`` names a
PostgreSQL server (the CI job ``test-postgres``) or ``SCRUD_TEST_MYSQL_HOST``
a MySQL or MariaDB server (``test-mysql``): both aliases then use it, with
``SCRUD_TEST_PG_PORT`` (5432), ``SCRUD_TEST_PG_USER`` (postgres),
``SCRUD_TEST_PG_PASSWORD`` (none) and ``SCRUD_TEST_PG_NAME`` (scrud; the
"other" alias appends ``_other``), or the ``SCRUD_TEST_MYSQL_`` ones
(port 3306, user root, the same defaults otherwise). MySQL connections use
utf8mb4 and READ COMMITTED, as scrud-django requires there; its driver,
mysqlclient, is not a dev dependency (it builds against the MySQL client
library): add it with ``uv run --with mysqlclient==2.3.0``. pytest-django
creates and drops the test databases (``test_`` and those names), in the
server's default character set and collation.

With ``SCRUD_TEST_NO_DRF=1`` (the suite without DRF, CI's ``test-no-drf``,
where ``tests/conftest.py`` blocks DRF's imports) they are
`without_drf`'s: no ``rest_framework*`` apps, no ``REST_FRAMEWORK``, and
the URLconf ``tests.no_drf_urls`` (the test types' ninja routes where
``tests.urls`` has their DRF routes, and ``scrud_django.urls``).
"""

import atexit
import os
import shutil
import tempfile
from typing import Any

# The search index of this process alone (HAYSTACK_CONNECTIONS, below).
WHOOSH_INDEX = tempfile.mkdtemp(prefix="scrud-whoosh-")
atexit.register(shutil.rmtree, WHOOSH_INDEX, ignore_errors=True)


def database(alias):
    """The settings of database `alias` ("default" or "other")."""
    pg_host = os.environ.get("SCRUD_TEST_PG_HOST")
    mysql_host = os.environ.get("SCRUD_TEST_MYSQL_HOST")
    if pg_host and mysql_host:
        raise RuntimeError("Set SCRUD_TEST_PG_HOST or SCRUD_TEST_MYSQL_HOST, not both.")
    if mysql_host:
        name = os.environ.get("SCRUD_TEST_MYSQL_NAME", "scrud")
        return {
            "ENGINE": "django.db.backends.mysql",
            "HOST": mysql_host,
            "PORT": os.environ.get("SCRUD_TEST_MYSQL_PORT", "3306"),
            "USER": os.environ.get("SCRUD_TEST_MYSQL_USER", "root"),
            "PASSWORD": os.environ.get("SCRUD_TEST_MYSQL_PASSWORD", ""),
            "NAME": name if alias == "default" else f"{name}_{alias}",
            "OPTIONS": {"charset": "utf8mb4", "isolation_level": "read committed"},
        }
    if not pg_host:
        return {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    name = os.environ.get("SCRUD_TEST_PG_NAME", "scrud")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": pg_host,
        "PORT": os.environ.get("SCRUD_TEST_PG_PORT", "5432"),
        "USER": os.environ.get("SCRUD_TEST_PG_USER", "postgres"),
        "PASSWORD": os.environ.get("SCRUD_TEST_PG_PASSWORD", ""),
        "NAME": name if alias == "default" else f"{name}_{alias}",
    }


SETTINGS: dict[str, Any] = dict(
    DEBUG_PROPAGATE_EXCEPTIONS=True,
    DATABASES={
        "default": database("default"),
        # Only for tests that route Resource writes to a second alias
        # (``@pytest.mark.django_db(databases=["default", "other"])``);
        # pytest-django creates it only for them.
        "other": database("other"),
    },
    SITE_ID=1,
    SECRET_KEY="not very secret in tests",
    USE_I18N=True,
    USE_TZ=True,
    DEFAULT_AUTO_FIELD="django.db.models.AutoField",
    STATIC_URL="/static/",
    ROOT_URLCONF="tests.urls",
    TEMPLATES=[
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "APP_DIRS": True,
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                    "django.contrib.messages.context_processors.messages",
                ],
            },
        }
    ],
    MIDDLEWARE=(
        "django.middleware.common.CommonMiddleware",
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "scrud_django.ui.branches.middleware.PublishedBranchMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ),
    INSTALLED_APPS=(
        "django.contrib.admin",
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.sessions",
        "django.contrib.sites",
        "django.contrib.messages",
        "django.contrib.staticfiles",
        "haystack",
        "rest_framework",
        "rest_framework.authtoken",
        "scoped_rbac",
        "scrud_django",
        # The outbox, with no SCRUD_OUTBOX: it records nothing (the outbox
        # tests list their types with override_settings), and W010, which
        # says so, is silenced below.
        "scrud_django.outbox",
        "scrud_django.ui",
        "scrud_django.ui.studio",
        "tests",
        "tests.apps.UILayerTestConfig",
        "reversion",
    ),
    # tests/test_outbox.py asserts W010 itself (check_outbox_types).
    SILENCED_SYSTEM_CHECKS=["scrud_django.W010"],
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    REST_FRAMEWORK={
        "EXCEPTION_HANDLER": "scrud_django.drf.exceptions.scrud_exception_handler",
        "DEFAULT_PERMISSION_CLASSES": [
            "scoped_rbac.permissions.IsAuthorized",
        ],
    },
    # The HTTP Schema Resource is built without a request: its relative links
    # resolve against BASE_URL (scrudful 0.10), the test client's host.
    SCRUDFUL={"BASE_URL": "http://testserver"},
    SCOPED_RBAC={
        "POLICY_FOR_UNAUTHENTICATED": "tests.rbac_defaults.policy_for_unauthenticated",
        "POLICY_FOR_STAFF": "tests.rbac_defaults.policy_for_staff",
        # The operation's facts (#60): requester, action, stored, proposed,
        # prior_states and transition.
        "REQUEST_FIELDS": "scrud_django.core.facts.request_fields",
    },
    SCRUD_WORKFLOW={
        "DEFAULT_WORKFLOW_POLICIES": "tests.workflow_defaults.workflow_policies",
    },
    # An index of the process's own, removed at exit: two runs from one
    # checkout, or a test running a pytest of its own, share no index on disk,
    # whose lock haystack's AsyncWriter waits on forever
    # (tests/test_search_index_isolation.py). Not haystack's "ram" storage:
    # Whoosh stages its writes in one fixed directory under the system's
    # temporary directory, which every process shares.
    HAYSTACK_CONNECTIONS={
        "default": {
            "ENGINE": "haystack.backends.whoosh_backend.WhooshEngine",
            "PATH": WHOOSH_INDEX,
        },
    },
    HAYSTACK_SIGNAL_PROCESSOR="scrud_django.search.OnCommitSignalProcessor",
    SCRUD_WORKFLOW_ACTIONS=["tests.workflow_actions.actions"],
    # The studio app without its UI layer (``studio:``), whose page component,
    # CSS and JS every page would link and every item listing would list. The
    # tests that need it turn it on with the ``studio_layer`` fixture.
    SCRUD_UI_STUDIO_LAYER=False,
)


#: The flag of the suite without DRF.
NO_DRF = os.environ.get("SCRUD_TEST_NO_DRF") == "1"


def without_drf(settings: dict[str, Any]) -> dict[str, Any]:
    """`settings` without DRF: no ``rest_framework*`` apps, no
    ``REST_FRAMEWORK``, and the URLconf ``tests.no_drf_urls`` (ninja)."""
    config = dict(settings)
    config["INSTALLED_APPS"] = tuple(
        app for app in config["INSTALLED_APPS"] if not app.startswith("rest_framework")
    )
    config.pop("REST_FRAMEWORK", None)
    config["ROOT_URLCONF"] = "tests.no_drf_urls"
    return config


if NO_DRF:
    SETTINGS = without_drf(SETTINGS)
