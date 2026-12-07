"""Families in code (`type_family`) and the family lookups of the core."""

from types import SimpleNamespace

import pytest
from safetydance_django.test import *  # noqa: F403, F401

from scrud_django import families as public
from scrud_django.core import families
from scrud_django.core.families import Family, serves
from scrud_django.core.types import (
    TypeOptions,
    served_slug,
    slug_for,
    type_options,
    type_options_for_slug,
)
from scrud_django.core.versions import serving_as
from scrud_django.registration import store_type

from .fixtures import (  # noqa: F401
    isolate_code_families,
    isolate_representations,
    store_defined_type,
)
from .steps import *  # noqa: F403

PREFIX = "https://fam-core.test/types/"
OTHER = "https://fam-core-other.test/ns#"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)


def note_family_apis(monkeypatch, *labels):
    """Note an API serving each of the version `labels` (``None``:
    unversioned) as mounting a family router (`core.urls.note_family_api`),
    forgotten after the test: a lookup without a request looks a family
    type up only for a label some such API serves."""
    from scrud_django.core import urls as core_urls

    for label in labels:
        monkeypatch.setitem(
            core_urls._family_apis, f"fam-core-{label or 'unversioned'}", label
        )


@pytest.mark.parametrize(
    "prefix",
    ["relative/", "/types/", "https://fam-core.test/types", "", "no-scheme/x/"],
)
def test_type_family_refuses_a_prefix_that_is_not_an_absolute_iri_with_a_delimiter(
    prefix,
):
    with pytest.raises(ValueError):
        public.type_family(prefix)


def test_type_family_refuses_nested_and_overlapping_prefixes():
    public.type_family(PREFIX)
    with pytest.raises(ValueError):
        public.type_family(PREFIX + "sub/")
    with pytest.raises(ValueError):
        public.type_family("https://fam-core.test/")
    with pytest.raises(ValueError):
        public.type_family(PREFIX)
    public.type_family(OTHER)


@pytest.mark.django_db
def test_all_families_returns_code_families_without_the_stored_type():
    options = TypeOptions(content_filter=True)
    public.type_family(PREFIX, options=options)
    found = {f.prefix: f for f in families.all_families()}
    assert found[PREFIX] == Family(PREFIX, None, options)
    assert families.family_for(PREFIX + "a") == found[PREFIX]
    assert families.family_for("https://elsewhere.test/a") is None


def test_serves_truth_table():
    everywhere = Family(PREFIX, None)
    limited = Family(PREFIX, ("v1", "v2"))
    assert serves(everywhere, None)
    assert serves(everywhere, "v1")
    assert serves(limited, "v1")
    assert not serves(limited, "v3")
    assert not serves(limited, None)


@pytest.mark.django_db
def test_type_options_falls_back_to_the_family_in_a_version_and_unversioned():
    options = TypeOptions(content_filter=True)
    public.type_family(PREFIX, options=options)
    iri = PREFIX + "unregistered"
    with serving_as("v1"):
        assert type_options(iri) is options
    assert type_options(iri, label=None) is options
    with serving_as("v1"):
        with pytest.raises(LookupError):
            type_options("https://elsewhere.test/unregistered")


@pytest.mark.django_db
def test_slug_lookups_fall_back_to_the_stored_row_under_a_family(monkeypatch):
    note_family_apis(monkeypatch, "v1", None)
    options = TypeOptions(content_filter=True)
    public.type_family(PREFIX, options=options)
    iri = PREFIX + "fam-core-thing"
    row = store_defined_type(
        iri, "fam-core-thing", {"type": "object"}, {"@context": {}}
    )
    assert slug_for(iri, label="v1") == "fam-core-thing"
    assert slug_for(iri, label=None) == "fam-core-thing"
    assert served_slug(row, label="v1") == "fam-core-thing"
    assert type_options_for_slug("fam-core-thing", label="v1") is options
    assert families.served_family_type("fam-core-thing", label="v1").type_uri == iri
    assert families.served_family_type("no-such-slug-fc", label="v1") is None


@pytest.mark.django_db
def test_served_family_type_respects_versions_and_fixed_slugs(monkeypatch):
    from scrud_django.core import urls as core_urls

    # The slugs noted below are forgotten after the test.
    monkeypatch.setattr(
        core_urls,
        "_fixed_slugs",
        {key: set(slugs) for key, slugs in core_urls._fixed_slugs.items()},
    )
    public.type_family(PREFIX)
    store_defined_type(PREFIX + "fc-a", "fc-a", {"type": "object"}, {"@context": {}})
    store_defined_type(
        "https://fam-core.test/other/fc-b", "fc-b", {"type": "object"}, {"@context": {}}
    )
    assert families.served_family_type("fc-a", label=None) is not None
    assert families.served_family_type("fc-b", label=None) is None
    store_defined_type(
        PREFIX + "fc-fixed", "fc-fixed", {"type": "object"}, {"@context": {}}
    )
    assert families.served_family_type("fc-fixed", label=None) is not None
    core_urls.note_fixed_slugs("fam-core-api", ["fc-fixed"])
    assert families.served_family_type("fc-fixed", label=None) is None


@pytest.mark.django_db
def test_a_type_row_with_no_definition_is_not_served():
    """R10: only definitions under a family are served (spec Goal 4); a
    row a server wrote under a family's prefix, with no ``TypeDefinition``,
    is not."""
    public.type_family(PREFIX)
    store_type(
        PREFIX + "fc-bare",
        "fc-bare",
        1,
        {"type": "object"},
        {"@context": {}},
        using="default",
    )
    assert families.served_family_type("fc-bare", label=None) is None
    assert families.served_family_type("fc-bare", label="v1") is None
    assert families.served_family_types(label=None) == []
    with pytest.raises(LookupError):
        slug_for(PREFIX + "fc-bare", label="v1")


@pytest.mark.django_db
def test_a_code_claimed_iri_under_a_family_is_not_served(monkeypatch):
    """The code-declared type wins (spec section 2): a stored definition of
    an IRI code claims is not served by the family router."""
    from scrud_django import registration

    isolate_representations(monkeypatch)
    public.type_family(PREFIX)
    iri = PREFIX + "fc-claimed"
    store_defined_type(iri, "fc-claimed", {"type": "object"}, {"@context": {}})
    assert families.served_family_type("fc-claimed", label=None) is not None
    registration.json_resource_type_spec(
        iri, "fc-claimed", schema_func=lambda: {"type": "object"}
    ).register()
    assert registration.code_claimed(iri)
    assert families.served_family_type("fc-claimed", label=None) is None
    assert families.served_family_type("fc-claimed", label="v1") is None


@pytest.mark.django_db
def test_the_slug_matches_exactly():
    """A slug matches its type's alone, whatever the column's collation (a
    MySQL or MariaDB default ignores case)."""
    public.type_family(PREFIX)
    store_defined_type(
        PREFIX + "fc-case", "fc-case", {"type": "object"}, {"@context": {}}
    )
    assert families.served_family_type("fc-case", label=None) is not None
    assert families.served_family_type("FC-CASE", label=None) is None
    assert families.served_family_type("fc-Case", label=None) is None


@pytest.mark.django_db
def test_type_options_for_an_unregistered_iri_reads_no_database(
    django_assert_num_queries,
):
    options = TypeOptions(content_filter=True)
    public.type_family(PREFIX, options=options)
    with django_assert_num_queries(0):
        assert type_options(PREFIX + "x", label=None) is options
        assert type_options("https://elsewhere.test/x", label=None) == TypeOptions()
        with serving_as("v1"):
            assert type_options(PREFIX + "x") is options


@pytest.mark.django_db
def test_a_database_error_falls_back_as_before(monkeypatch):
    from django.db import OperationalError

    def broken(*args, **kwargs):
        raise OperationalError("no such table")

    monkeypatch.setattr(families, "family_for", broken)
    monkeypatch.setattr(families, "served_family_type", broken)
    monkeypatch.setattr(families, "_types_db", lambda using: "default")
    with serving_as("v1"):
        with pytest.raises(LookupError):
            type_options("https://elsewhere.test/unregistered")
    assert type_options_for_slug("fam-core-none", label="v1") == TypeOptions()
    with pytest.raises(LookupError):
        slug_for("https://elsewhere.test/unregistered", label="v1")


@pytest.mark.django_db
def test_serving_family_type_reads_the_serving_versions_family_type(monkeypatch):
    from django.db import OperationalError

    public.type_family(PREFIX)
    iri = PREFIX + "fc-serving"
    store_defined_type(
        iri, "fc-serving", {"type": "object"}, {"@context": {}}, served={"v1": "latest"}
    )
    from scrud_django.core import urls as core_urls

    # No API mounts a family router (the process's noted ones set aside):
    # nothing is looked up.
    monkeypatch.setattr(core_urls, "_family_apis", {})
    with serving_as("v1"):
        assert families.serving_family_type("fc-serving") is None
    note_family_apis(monkeypatch, "v1", "v2", None)
    assert families.serving_family_type("fc-serving") is None
    with serving_as("v1"):
        assert families.serving_family_type("fc-serving").type_uri == iri
        assert families.serving_family_type("fc-no-such") is None
    with serving_as("v2"):
        assert families.serving_family_type("fc-serving") is None

    def broken(*args, **kwargs):
        raise OperationalError("no such table")

    monkeypatch.setattr(families, "served_family_type", broken)
    with serving_as("v1"):
        assert families.serving_family_type("fc-serving") is None


@pytest.mark.django_db
def test_mounts_family_router_by_request_and_label(django_assert_num_queries):
    """Whether the API serving a request mounts a family router: by the API
    a request was resolved in, else by the version label alone; it reads
    no database."""
    from django.test import RequestFactory
    from django.urls import resolve

    from scrud_django.core.urls import mounts_family_router

    from . import family_off_urls, family_urls  # noqa: F401 (note both APIs)

    def resolved(path, urlconf):
        request = RequestFactory().get(path)
        request.resolver_match = resolve(path, urlconf=urlconf)
        return request

    off = resolved("/off/services/", "tests.family_off_urls")
    on = resolved("/api/services/", "tests.family_urls")
    unresolved = RequestFactory().get("/elsewhere/")
    with django_assert_num_queries(0):
        assert mounts_family_router(off, label=None) is False
        assert mounts_family_router(on, label=None) is True
        # No API serves it: by label, as without a request.
        assert mounts_family_router(unresolved, label=None) is True
        assert mounts_family_router(label=None) is True
        assert mounts_family_router(label="fam-core-no-such-label") is False


@pytest.mark.django_db
def test_a_lookup_on_the_event_loop_answers_as_without_families(monkeypatch, caplog):
    """R11: on the event loop (where ASGI resolves a path) the database
    cannot be read; a guarded family lookup answers its default and warns
    once per process."""
    import logging

    from asgiref.sync import async_to_sync

    public.type_family(PREFIX)
    store_defined_type(
        PREFIX + "fc-loop", "fc-loop", {"type": "object"}, {"@context": {}}
    )
    monkeypatch.setattr(families, "_event_loop_warned", False)

    async def on_the_loop():
        return [
            families.database_guarded(
                families.served_family_type, "default", "fc-loop", label=None
            )
            for _ in range(2)
        ]

    with caplog.at_level(logging.WARNING, logger="scrud_django.urls"):
        assert async_to_sync(on_the_loop)() == ["default", "default"]
    assert [r.levelno for r in caplog.records if r.name == "scrud_django.urls"] == [
        logging.WARNING
    ]
    assert (
        families.database_guarded(
            families.served_family_type, "default", "fc-loop", label=None
        ).slug
        == "fc-loop"
    )


def test_type_family_refuses_options_with_compute():
    """A family serves stored JSON types: options with a ``compute`` (a
    computed type's) are refused, and nothing is declared."""
    with pytest.raises(ValueError, match="compute"):
        public.type_family(PREFIX, options=TypeOptions(compute=lambda request, key: {}))
    assert PREFIX not in {family.prefix for family in families.code_families()}


def test_converter_is_importable_from_the_core():
    from scrud_django.core.families import (
        FamilySlug,
        FamilyTypeConverter,
        register_family_converter,
    )
    from scrud_django.ninja import families as ninja_families

    assert ninja_families.FamilyTypeConverter is FamilyTypeConverter
    assert ninja_families.FamilySlug is FamilySlug
    assert ninja_families.register_family_converter is register_family_converter


@pytest.mark.django_db
@pytest.mark.parametrize(
    "methods, item, allow",
    [
        ({"POST", "OPTIONS"}, False, ("POST", "OPTIONS")),
        ({"POST", "OPTIONS"}, True, ("OPTIONS",)),
        ({"GET"}, True, ("GET", "OPTIONS", "HEAD")),
        ({"HEAD", "POST", "OPTIONS"}, False, ("POST", "OPTIONS")),
        ({"HEAD", "POST", "OPTIONS"}, True, ("OPTIONS",)),
        (None, True, ("GET", "PUT", "DELETE", "OPTIONS", "HEAD")),
        (None, False, ("GET", "POST", "OPTIONS", "HEAD")),
    ],
)
def test_route_allow_lists_the_served_methods_in_allow_order(methods, item, allow):
    """The ``Allow`` of a 405: the route's served methods, ``OPTIONS``
    always and ``HEAD`` if and only if ``GET`` is served (a ``methods`` naming
    ``HEAD`` without ``GET`` does not list it), in ``ALLOW_ORDER`` (RFC 9110, section
    15.5.6)."""
    from scrud_django.core.resources import route_allow

    options = TypeOptions() if methods is None else TypeOptions(methods=methods)
    public.type_family(PREFIX, options=options)
    store_defined_type(
        PREFIX + "allow-thing", "allow-thing", {"type": "object"}, {"@context": {}}
    )
    resource_type = families.served_family_type("allow-thing", label=None)
    assert route_allow(resource_type, item=item) == allow


@pytest.mark.parametrize("item", [True, False])
def test_route_allow_of_a_computed_type_is_read_only(item, monkeypatch):
    from types import SimpleNamespace

    from scrud_django.core import types
    from scrud_django.core.resources import route_allow

    iri = OTHER + "computed"
    monkeypatch.setitem(
        types._OPTIONS, iri, TypeOptions(compute=lambda request, key: {})
    )
    resource_type = SimpleNamespace(type_uri=iri)
    assert route_allow(resource_type, item=item) == ("GET", "OPTIONS", "HEAD")


def test_a_method_not_allowed_error_keeps_the_class_answer_headers_unshared():
    from scrud_django.exceptions import MethodNotAllowedError, ScrudException

    refused = MethodNotAllowedError("PUT", allow=("GET", "OPTIONS", "HEAD"))
    assert refused.answer_headers == {"Allow": "GET, OPTIONS, HEAD"}
    assert ScrudException.answer_headers == {}
    assert MethodNotAllowedError("PUT").answer_headers == {}


@pytest.mark.django_db
@pytest.mark.urls("tests.family_urls")
def test_family_type_memo_decides_a_type_once():
    """Inside `family_type_memo`, a stored family's type is decided once:
    two links cost the queries of one; outside it each link decides."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from scrud_django.core.urls import family_type_memo, type_reverse
    from scrud_django.registration import get_resource_type_for_iri

    from .test_family_router import family, logged_in

    iri = "https://fam-core-memo.test/types/Thing"
    client = logged_in(iri)
    family(client, "https://fam-core-memo.test/types/")
    store_defined_type(iri, "fc-memo", {"type": "object"}, {"@context": {}})
    resource_type = get_resource_type_for_iri(iri)

    def cost(calls, scoped):
        def run():
            for _ in range(calls):
                type_reverse(resource_type, "detail", key="1")

        with CaptureQueriesContext(connection) as queries:
            if scoped:
                with family_type_memo():
                    run()
            else:
                run()
        return len(queries.captured_queries)

    assert cost(2, scoped=True) == cost(1, scoped=True)
    assert cost(2, scoped=False) > cost(1, scoped=False)


class _Request:
    """A request resolved in the URL namespace `namespace`."""

    def __init__(self, namespace):
        self.resolver_match = SimpleNamespace(namespace=namespace)


@pytest.mark.django_db
def test_collection_type_for_slug_decides_each_kind_of_row(monkeypatch):
    from scrud_django import registration
    from scrud_django.core import urls as core_urls

    isolate_representations(monkeypatch)
    # Two APIs (`fcts-on`: version v1, `fcts-v2`: version v2) mount a family
    # router, `fcts-off` none; set aside after the test.
    monkeypatch.setattr(core_urls, "_family_apis", {"fcts-on": "v1", "fcts-v2": "v2"})
    monkeypatch.setattr(
        core_urls,
        "_api_routes",
        {name: {} for name in ("fcts-on", "fcts-v2", "fcts-off")},
    )
    on, v2, off = _Request("fcts-on"), _Request("fcts-v2"), _Request("fcts-off")
    public.type_family(PREFIX)

    def found(slug, request, label=None):
        with serving_as(label):
            row = families.collection_type_for_slug(slug, request=request)
        return None if row is None else row.slug

    # (Rows of the unversioned API; a version reads only what it registered.)
    # A type code declared, even under a family's prefix: its row.
    claimed = PREFIX + "fcts-code"
    store_defined_type(claimed, "fcts-code", {"type": "object"}, {"@context": {}})
    registration.json_resource_type_spec(
        claimed, "fcts-code", schema_func=lambda: {"type": "object"}
    ).register()
    assert found("fcts-code", on) == "fcts-code"
    assert found("fcts-code", off) == "fcts-code"
    # A stored row under no family: its row, in any API.
    store_type(
        "https://fam-core-none.test/Plain",
        "fcts-plain",
        1,
        {"type": "object"},
        {"@context": {}},
        using="default",
    )
    assert found("fcts-plain", on) == "fcts-plain"
    assert found("fcts-plain", off) == "fcts-plain"
    # A family type the serving API serves: its row.
    store_defined_type(
        PREFIX + "fcts-v1only",
        "fcts-v1only",
        {"type": "object"},
        {"@context": {}},
        served={"v1": "latest"},
    )
    assert found("fcts-v1only", on, label="v1") == "fcts-v1only"
    # One it does not serve (the family type is limited to another version).
    assert found("fcts-v1only", v2, label="v2") is None
    # A bare row under the family's prefix, with no definition.
    store_type(
        PREFIX + "fcts-bare",
        "fcts-bare",
        1,
        {"type": "object"},
        {"@context": {}},
        using="default",
    )
    assert found("fcts-bare", on) is None
    # An API that mounts no family router looks up no family type.
    assert found("fcts-v1only", off, label="v1") is None
    assert found("no-such-slug-fcts", on, label="v1") is None
