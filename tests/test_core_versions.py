"""The version registry, the serving label and full-namespace discovery."""

import unicodedata
from datetime import UTC, date, datetime, timedelta, timezone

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

#: Characters no label, namespace or link holds: control characters (Unicode
#: Cc, C0 and C1, NEL included), line and paragraph separators and a lone
#: surrogate (which passes a ``str`` check, then fails an insert encoding it).
UNICODE_REFUSED = ["\x85", "\x9b", "\x80", "\u2028", "\u2029", "\ud800"]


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
        "https://example.org/d>x",
        "",
    ],
)
def test_a_link_that_would_break_its_header_is_refused(name, link):
    # A Link target is written between "<" and ">" in a header: a CR or LF
    # would fail every response of the version (BadHeaderError), an angle
    # bracket would end the target early (a ">" alone too), and an empty
    # one names nothing ("<>": the response's own URL).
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
        ApiContext(label="v1", urls_namespace=None)
    with pytest.raises(ImproperlyConfigured, match="urls_namespace"):
        ApiContext(label="v1", urls_namespace="")
    # Unversioned, None is a router built outside any API.
    assert ApiContext(label=None, urls_namespace=None).urls_namespace is None
    assert ApiContext(label="v1", urls_namespace="scrud-v1").label == "v1"


class _LyingStr(str):
    """A ``str`` subclass whose equality and hash lie: a registry keyed by
    it would answer for another label (`types.md` M1)."""

    def __eq__(self, other):
        return True

    def __hash__(self):
        return 1


@pytest.mark.parametrize("label", ["v1\n", "v1\r", "v1\x00", "v\t1", "\nv1"])
def test_a_label_with_a_control_character_is_refused_where_it_enters(label):
    # `types.md` I1: ``LABEL_PATTERN.match`` let "v1\n" through (``$``
    # matches before a final newline), so ``api(label="v1\n")`` and
    # ``api(label="v1")`` were two versions.
    with pytest.raises(ImproperlyConfigured, match="label"):
        ApiVersion(label, "scrud-v1")
    with pytest.raises(ValueError, match="serving"):
        with serving_as(label):
            pass
    with pytest.raises(ValueError, match="api_label"):
        versions_module.check_api_label(label)
    with pytest.raises(ValueError, match="api_label"):
        with audit_as(label):
            pass
    assert serving_label() is None and audit_label() is None


@pytest.mark.parametrize("label", ["v1", "2024-01", "beta.2", "v" * 64])
def test_an_ordinary_label_is_accepted_where_it_enters(label):
    assert ApiVersion(label, f"scrud-{label}").label == label
    with serving_as(label):
        assert serving_label() == label
    versions_module.check_api_label(label)
    with audit_as(label):
        assert audit_label() == label


def test_a_label_or_namespace_that_is_a_str_subclass_is_refused():
    # `types.md` M1: a subclass's ``__eq__``/``__hash__`` could make
    # ``versions().get`` miss a version ``version_for_namespace`` finds.
    with pytest.raises(ImproperlyConfigured, match="label"):
        ApiVersion(_LyingStr("v1"), "scrud-v1")
    with pytest.raises(ImproperlyConfigured, match="urls_namespace"):
        ApiVersion("v1", _LyingStr("scrud-v1"))
    with pytest.raises(ValueError, match="serving"):
        with serving_as(_LyingStr("v1")):
            pass
    with pytest.raises(ValueError, match="api_label"):
        versions_module.check_api_label(_LyingStr("v0"))


@pytest.mark.parametrize(
    "namespace",
    [
        "scrud-v1\n",
        "a b",
        "a\tb",
        "a\x00",
        *(f"a{character}" for character in UNICODE_REFUSED),
    ],
)
def test_a_namespace_with_whitespace_or_a_control_character_is_refused(namespace):
    with pytest.raises(ImproperlyConfigured, match="urls_namespace"):
        ApiVersion("v1", namespace)


def test_a_date_whose_header_cannot_be_written_is_refused_when_declared():
    # `types.md` M2: a sunset in the last hours of 9999 west of UTC is in
    # the year 10000 in GMT, which ``http_date`` cannot write: a bare
    # ValueError on every response, were it not refused here.
    with pytest.raises(ImproperlyConfigured, match="sunset"):
        ApiVersion(
            "v1",
            "scrud-v1",
            deprecated=datetime(2027, 1, 1, tzinfo=UTC),
            sunset=datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-5))),
        )
    # The last moment it can write is kept.
    assert ApiVersion(
        "v1",
        "scrud-v1",
        deprecated=datetime(2027, 1, 1, tzinfo=UTC),
        sunset=datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC),
    ).headers()[1] == ("Sunset", "Fri, 31 Dec 9999 23:59:59 GMT")


@pytest.mark.parametrize("name", ["deprecation_link", "sunset_link"])
@pytest.mark.parametrize(
    "link",
    [
        'https://example.org/a b"; rel="evil',
        "https://example.org/a b",
        'https://example.org/a"b',
        "https://example.org/a\tb",
        "https://example.org/a\x00",
        "https://example.org/a\x7f",
        "https://example.org/a\\b",
        "https://example.org/{a}",
        "https://example.org/a|b",
        "https://example.org/a^b",
        "https://example.org/a`b",
        "https://example.org/a%zz",
        "https://example.org/a%4",
        "https://example.org/a%",
        *(f"https://example.org/a{character}" for character in UNICODE_REFUSED),
    ],
)
def test_a_link_with_a_character_a_uri_does_not_hold_is_refused(name, link):
    # `types.md` M3: a space or '"' let a link add parameters to its Link
    # header. A link holds only what a URI holds unencoded (RFC 3986), so
    # it is percent-encoded, as the docstring says.
    kwargs = {
        "deprecated": datetime(2027, 1, 1, tzinfo=UTC),
        "sunset": datetime(2027, 6, 30, tzinfo=UTC),
        name: link,
    }
    with pytest.raises(ImproperlyConfigured, match=f"{name}.*percent-encode"):
        ApiVersion("v1", "scrud-v1", **kwargs)


@pytest.mark.parametrize("name", ["deprecation_link", "sunset_link"])
def test_a_link_with_a_query_and_a_fragment_is_accepted(name):
    link = "https://example.org/d/v1?x=1&y=a%20b;z=(c),d+e&k=~'!*@$:#notes-[1]"
    v = ApiVersion(
        "v1",
        "scrud-v1",
        deprecated=datetime(2027, 1, 1, tzinfo=UTC),
        sunset=datetime(2027, 6, 30, tzinfo=UTC),
        **{name: link},
    )
    assert f"<{link}>" in dict(v.headers())["Link"]


@pytest.mark.parametrize(
    "label, namespace",
    [
        ("Bad Label!", "scrud-bad"),
        ("v1\n", "scrud-v1"),
        (5, "scrud-5"),
        (_LyingStr("v1"), "scrud-v1"),
        ("v" * 65, "scrud-long"),
        ("v1", "a:b"),
        ("v1", "scrud-v1\n"),
        ("v1", 5),
        ("v1", _LyingStr("scrud-v1")),
        ("v1", "a\x80"),
        ("v1", "a\x9b"),
        ("v1", "a\u2028"),
        ("v1", "a\ud800"),
        (None, 5),
        (None, _LyingStr("scrud")),
    ],
)
def test_a_context_with_a_label_or_namespace_no_api_has_is_refused(label, namespace):
    # `types.md` M4 (hardening: ``api()`` and ``routers.api_context`` build
    # consistent ones).
    from scrud_django.ninja.versions import ApiContext

    with pytest.raises(ImproperlyConfigured, match="ApiContext"):
        ApiContext(label=label, urls_namespace=namespace)


def test_an_unversioned_context_keeps_the_namespaces_it_took():
    # An unversioned router's ``urls_namespace`` names the namespace its
    # links are reversed in, as before versions: a full one included.
    from scrud_django.ninja.versions import ApiContext

    for namespace in (None, "scrud", "outer:scrud"):
        assert ApiContext(label=None, urls_namespace=namespace).urls_namespace == (
            namespace
        )


@pytest.mark.parametrize(
    "label",
    [
        "v0\n",
        "legacy V0\n",
        "v\x000",
        "a\tb",
        "a\rb",
        "\x1fv0",
        "v0\x7f",
        *(f"v0{character}" for character in UNICODE_REFUSED),
    ],
)
def test_an_audit_label_with_a_control_character_is_refused(label):
    # An audit label is free text (it names no scrud version), but a
    # control character (Unicode Cc: C0, DEL and C1, a trailing newline
    # included), a line or paragraph separator, or a lone surrogate is
    # refused.
    with pytest.raises(ValueError, match="api_label"):
        versions_module.check_api_label(label)
    with pytest.raises(ValueError, match="api_label"):
        with audit_as(label):
            pass
    assert audit_label() is None


def test_an_audit_label_that_is_a_str_subclass_is_refused():
    for label in (_LyingStr("v0"), _LyingStr("legacy V0")):
        with pytest.raises(ValueError, match="api_label"):
            versions_module.check_api_label(label)
        with pytest.raises(ValueError, match="api_label"):
            with audit_as(label):
                pass


@pytest.mark.parametrize(
    "label",
    [
        "legacy V0",
        "anything goes but its length: V0 /",
        "V0",
        "v" * 64,
        "légacy V0",
        "legacy\xa0V0",
    ],
)
def test_an_audit_label_is_free_text(label):
    # A hand-written route's label need not match ``LABEL_PATTERN``.
    versions_module.check_api_label(label)
    with audit_as(label):
        assert audit_label() == label


def test_check_api_labels_doc_holds_no_control_character():
    # A docstring naming ``\x00`` is a raw string: the escape is shown, not
    # a NUL put into ``__doc__``.
    for documented in (
        versions_module.check_api_label,
        versions_module.check_version_label,
        versions_module.audit_as,
        versions_module.ApiVersion,
    ):
        assert not any(
            unicodedata.category(character) == "Cc" and character != "\n"
            for character in documented.__doc__
        ), documented
