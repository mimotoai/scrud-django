"""Families in code (`type_family`) and the family lookups of the core."""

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

from .fixtures import isolate_code_families  # noqa: F401
from .steps import *  # noqa: F403

PREFIX = "https://fam-core.test/types/"
OTHER = "https://fam-core-other.test/ns#"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)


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
def test_slug_lookups_fall_back_to_the_stored_row_under_a_family():
    options = TypeOptions(content_filter=True)
    public.type_family(PREFIX, options=options)
    iri = PREFIX + "fam-core-thing"
    row = store_type(
        iri, "fam-core-thing", 1, {"type": "object"}, {"@context": {}}, using="default"
    )
    assert slug_for(iri, label="v1") == "fam-core-thing"
    assert slug_for(iri, label=None) == "fam-core-thing"
    assert served_slug(row, label="v1") == "fam-core-thing"
    assert type_options_for_slug("fam-core-thing", label="v1") is options
    assert families.served_family_type("fam-core-thing", label="v1").type_uri == iri
    assert families.served_family_type("no-such-slug-fc", label="v1") is None


@pytest.mark.django_db
def test_served_family_type_respects_versions_and_fixed_slugs():
    from scrud_django.core import urls as core_urls

    public.type_family(PREFIX)
    store_type(
        PREFIX + "fc-a",
        "fc-a",
        1,
        {"type": "object"},
        {"@context": {}},
        using="default",
    )
    store_type(
        "https://fam-core.test/other/fc-b",
        "fc-b",
        1,
        {"type": "object"},
        {"@context": {}},
        using="default",
    )
    assert families.served_family_type("fc-a", label=None) is not None
    assert families.served_family_type("fc-b", label=None) is None
    store_type(
        PREFIX + "fc-fixed",
        "fc-fixed",
        1,
        {"type": "object"},
        {"@context": {}},
        using="default",
    )
    assert families.served_family_type("fc-fixed", label=None) is not None
    core_urls.note_fixed_slugs("fam-core-api", ["fc-fixed"])
    assert families.served_family_type("fc-fixed", label=None) is None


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
