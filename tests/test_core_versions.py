"""The version registry, the serving label and full-namespace discovery."""

from datetime import UTC, date, datetime

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory
from django.urls import resolve

from scrud_django.core import urls as core_urls
from scrud_django.core import versions as versions_module
from scrud_django.core.versions import (
    ApiVersion,
    audit_as,
    audit_label,
    explicit_audit_label,
    register_version,
    serving_as,
    serving_label,
    version_for_namespace,
    versions,
)


@pytest.fixture
def clean_registry(monkeypatch):
    monkeypatch.setattr(versions_module, "_versions", {})


def test_a_deprecated_versions_headers():
    v = ApiVersion(
        "v1",
        "scrud-v1",
        deprecated=datetime(2027, 1, 1, tzinfo=UTC),
        sunset=datetime(2027, 6, 30, tzinfo=UTC),
        deprecation_link="https://example.org/deprecation",
    )
    assert v.headers() == [
        ("Deprecation", "@1798761600"),
        ("Sunset", "Wed, 30 Jun 2027 00:00:00 GMT"),
        (
            "Link",
            '<https://example.org/deprecation>; rel="deprecation"; type="text/html"',
        ),
    ]


def test_a_sunset_link_follows_the_deprecation_link():
    v = ApiVersion(
        "v1",
        "scrud-v1",
        deprecated=datetime(2027, 1, 1, tzinfo=UTC),
        sunset=datetime(2027, 6, 30, tzinfo=UTC),
        deprecation_link="https://example.org/d",
        sunset_link="https://example.org/s",
    )
    assert [h for h in v.headers() if h[0] == "Link"] == [
        ("Link", '<https://example.org/d>; rel="deprecation"; type="text/html"'),
        ("Link", '<https://example.org/s>; rel="sunset"; type="text/html"'),
    ]


def test_a_version_not_deprecated_has_no_headers():
    assert ApiVersion("v1", "scrud-v1").headers() == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"deprecated": datetime(2027, 1, 1)},  # naive
        {"sunset": datetime(2027, 1, 1, tzinfo=UTC)},  # sunset alone
        {
            "deprecated": datetime(2027, 2, 1, tzinfo=UTC),
            "sunset": datetime(2027, 1, 1, tzinfo=UTC),
        },
        {
            "sunset_link": "https://example.org/s",
            "deprecated": datetime(2027, 1, 1, tzinfo=UTC),
        },
        {"deprecation_link": "https://example.org/d"},
    ],
)
def test_a_misconfigured_version_is_refused(kwargs):
    with pytest.raises(ImproperlyConfigured):
        ApiVersion("v1", "scrud-v1", **kwargs)


@pytest.mark.parametrize("label", ["", "V1", "-v1", "v 1", "v/1"])
def test_a_bad_label_is_refused(label):
    with pytest.raises(ImproperlyConfigured):
        ApiVersion(label, "scrud-v1")


@pytest.mark.parametrize("name", ["deprecated", "sunset"])
def test_a_date_that_is_no_datetime_is_refused(name):
    # A ``date`` has no ``utcoffset``: refused as misconfigured, not an
    # AttributeError.
    kwargs = {"deprecated": datetime(2027, 1, 1, tzinfo=UTC), name: date(2027, 6, 30)}
    with pytest.raises(ImproperlyConfigured, match=f"{name} must be a datetime"):
        ApiVersion("v1", "scrud-v1", **kwargs)


def test_a_label_is_at_most_64_characters():
    # The outbox records the label in a 64-character column.
    assert ApiVersion("v" * versions_module.MAX_LABEL_LENGTH, "n").label
    with pytest.raises(ImproperlyConfigured, match="at most 64 characters"):
        ApiVersion("v" * (versions_module.MAX_LABEL_LENGTH + 1), "n")


def test_an_api_label_is_checked():
    assert versions_module.MAX_LABEL_LENGTH == 64
    versions_module.check_api_label("v" * 64)
    versions_module.check_api_label("anything goes but its length: V0 /")
    for label in ("v" * 65, 0, b"v0", ""):
        with pytest.raises(ValueError, match="api_label"):
            versions_module.check_api_label(label)


def test_a_label_keeps_its_namespace(clean_registry):
    register_version(ApiVersion("v1", "scrud-v1"))
    replacement = ApiVersion(
        "v1", "scrud-v1", deprecated=datetime(2027, 1, 1, tzinfo=UTC)
    )
    register_version(replacement)
    assert versions()["v1"] is replacement
    assert version_for_namespace("scrud-v1") is replacement
    assert version_for_namespace("nope") is None
    with pytest.raises(ImproperlyConfigured, match="scrud-v1.*other|other.*scrud-v1"):
        register_version(ApiVersion("v1", "other"))


def test_versions_keep_registration_order(clean_registry):
    register_version(ApiVersion("v2", "n2"))
    register_version(ApiVersion("v1", "n1"))
    assert list(versions()) == ["v2", "v1"]


def test_serving_as_nests_and_restores():
    assert serving_label() is None
    with serving_as("v1"):
        assert serving_label() == "v1"
        with serving_as("v2"):
            assert serving_label() == "v2"
        assert serving_label() == "v1"
    assert serving_label() is None


def test_serving_as_restores_after_an_error():
    with pytest.raises(RuntimeError):
        with serving_as("v1"):
            raise RuntimeError
    assert serving_label() is None


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_api_urls")
def test_a_nested_namespace_is_found_in_full():
    assert core_urls.known_full_namespace("inner") == "inner"
    assert core_urls.full_namespace("inner") == "a:b:inner"
    assert core_urls.known_full_namespace("inner") == "a:b:inner"


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_api_urls")
def test_an_unknown_namespace_is_refused():
    with pytest.raises(ImproperlyConfigured):
        core_urls.full_namespace("nowhere")


@pytest.mark.django_db
@pytest.mark.urls("tests.two_ninja_apis_urls")
def test_the_answer_follows_the_urlconf_in_use():
    assert core_urls.full_namespace("ninja-a") == "ninja-a"
    assert core_urls.known_full_namespace("inner") == "inner"


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_api_urls")
def test_a_nested_unversioned_api_is_recognised_as_serving():
    core_urls.full_namespace("inner")  # builds the URLconf, noting the API
    request = RequestFactory().get("/a/b/api/services/")
    request.resolver_match = resolve("/a/b/api/services/")
    assert request.resolver_match.namespace == "a:b:inner"
    assert core_urls.serving_api_namespace(request) == "inner"


def test_a_call_while_the_urlconf_imports_answers_the_short_name(monkeypatch):
    import sys
    import types

    partial = types.ModuleType("tests._importing_urls")  # no urlpatterns yet
    monkeypatch.setitem(sys.modules, "tests._importing_urls", partial)
    resolver = types.SimpleNamespace(urlconf_name="tests._importing_urls")
    monkeypatch.setattr(core_urls, "get_resolver", lambda *a: resolver)
    monkeypatch.setattr(core_urls, "_full_cache", None)
    assert core_urls.full_namespace("inner") == "inner"
    assert core_urls._full_cache is None


@pytest.mark.parametrize("namespace", ["", "a:scrud-v1", ":", None, 1])
def test_a_namespace_that_is_empty_or_qualified_is_refused(namespace):
    # A version's namespace is a short name: an empty one names no
    # namespace, and a ":" would split it where `full_namespace` parses an
    # outer include's (``rpartition(":")``).
    with pytest.raises(ImproperlyConfigured, match="urls_namespace"):
        ApiVersion("v1", namespace)


@pytest.mark.parametrize("name", ["deprecation_link", "sunset_link"])
@pytest.mark.parametrize(
    "link",
    [
        "https://example.org/d\r\nX-Injected: 1",
        "https://example.org/d\nnext",
        "https://example.org/d\rnext",
        "https://example.org/d>; rel=\"other\", <https://evil.example",
        "<https://example.org/d",
    ],
)
def test_a_link_that_would_break_its_header_is_refused(name, link):
    # A Link target is written between "<" and ">" in a header: a CR or LF
    # would fail every response of the version (BadHeaderError), an angle
    # bracket would end the target early.
    kwargs = {
        "deprecated": datetime(2027, 1, 1, tzinfo=UTC),
        "sunset": datetime(2027, 6, 30, tzinfo=UTC),
        name: link,
    }
    with pytest.raises(ImproperlyConfigured, match=name):
        ApiVersion("v1", "scrud-v1", **kwargs)


@pytest.mark.parametrize("name", ["deprecation_link", "sunset_link"])
@pytest.mark.parametrize(
    "link", ["https://example.org/dépréciation", "https://exämple.org/d"]
)
def test_a_link_that_is_not_ascii_is_refused(name, link):
    # A header value is sent as Latin-1 at best: a link is percent-encoded
    # (its host in punycode) before it is written in one.
    kwargs = {
        "deprecated": datetime(2027, 1, 1, tzinfo=UTC),
        "sunset": datetime(2027, 6, 30, tzinfo=UTC),
        name: link,
    }
    with pytest.raises(ImproperlyConfigured, match=f"{name}.*percent-encode"):
        ApiVersion("v1", "scrud-v1", **kwargs)
    encoded = "https://example.org/d%C3%A9pr%C3%A9ciation"
    assert getattr(ApiVersion("v1", "scrud-v1", **{**kwargs, name: encoded}), name)


def test_two_labels_may_not_share_a_namespace(clean_registry):
    # Each namespace names one version: the second label's routes would be
    # reversed in, and its requests served as, the first's.
    register_version(ApiVersion("v1", "shared"))
    with pytest.raises(ImproperlyConfigured, match="'shared'.*'v1'"):
        register_version(ApiVersion("v2", "shared"))
    assert list(versions()) == ["v1"]
    # The same label again (a URLconf imported twice) still replaces.
    register_version(ApiVersion("v1", "shared"))
    assert version_for_namespace("shared").label == "v1"


@pytest.mark.parametrize("label", ["V1", "v 1", "", "v/1", 1, "v" * 65])
def test_serving_as_refuses_a_label_no_version_could_have(label):
    with pytest.raises(ValueError, match="serving"):
        with serving_as(label):
            pass
    assert serving_label() is None


def test_the_audit_label_is_apart_from_the_serving_label():
    # The label a write records (``api_label``) falls back to the serving
    # label; an explicit one (``ModelWorkflow.write(api_label=...)``) is
    # recorded without changing the label lookups read.
    assert audit_label() is None
    with serving_as("v1"):
        assert audit_label() == "v1"
        assert explicit_audit_label() is None
        with audit_as("legacy V0"):
            assert audit_label() == "legacy V0"
            assert explicit_audit_label() == "legacy V0"
            assert serving_label() == "v1"
            with serving_as("v2"):
                assert serving_label() == "v2"
                assert audit_label() == "legacy V0"
        assert audit_label() == "v1"
    with audit_as("v0"):
        assert serving_label() is None
        assert audit_label() == "v0"
        with audit_as(None):
            assert audit_label() is None
    assert audit_label() is None and explicit_audit_label() is None


@pytest.mark.parametrize("label", ["v" * 65, "", 0])
def test_audit_as_refuses_a_label_the_outbox_cannot_record(label):
    with pytest.raises(ValueError, match="api_label"):
        with audit_as(label):
            pass
    assert audit_label() is None


def test_a_versioned_context_names_its_namespace():
    from scrud_django.ninja.versions import ApiContext

    with pytest.raises(ImproperlyConfigured, match="urls_namespace"):
        ApiContext(version="v1", urls_namespace=None)
    with pytest.raises(ImproperlyConfigured, match="urls_namespace"):
        ApiContext(version="v1", urls_namespace="")
    # Unversioned, None is a router built outside any API.
    assert ApiContext(version=None, urls_namespace=None).urls_namespace is None
    assert ApiContext(version="v1", urls_namespace="scrud-v1").version == "v1"
