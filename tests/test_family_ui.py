"""The UI and embeds serve a family type: its list and item pages render in
the API version the UI binds to, authorized by the core; an embed of a family
route renders that resource; a version that does not serve the type is a 404."""

import pytest
from django.test import RequestFactory, override_settings

from scrud_django import families as public
from scrud_django.ui.embed import api_url, embed_for

from .fixtures import isolate_code_families  # noqa: F401
from .test_family_router import (
    PREFIX,
    THING,
    define,
    logged_in,
)

SLUG = "family-t8-thing"
FAMILY_URLS = pytest.mark.urls("tests.family_urls")
VERSIONED_UI = pytest.mark.urls("tests.family_ui_versioned_urls")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)


def created(client, base="/api/", slug=SLUG, name="first"):
    response = client.post(f"{base}{slug}/", {"name": name}, format="json")
    assert response.status_code == 201, response.content
    return response["Location"]


@pytest.mark.django_db
@FAMILY_URLS
def test_the_list_and_item_pages_of_a_family_type_render():
    client = logged_in(THING)
    define(client, slug=SLUG)
    item = created(client)
    pk = item.rstrip("/").rsplit("/", 1)[1]
    page = client.get(f"/{SLUG}/")
    assert page.status_code == 200, page.content
    assert b"first" in page.content
    assert f"/{SLUG}/{pk}/".encode() in page.content
    page = client.get(f"/{SLUG}/{pk}/")
    assert page.status_code == 200, page.content
    assert b"first" in page.content


@pytest.mark.django_db
@FAMILY_URLS
def test_a_reader_without_grants_is_refused_by_the_core():
    client = logged_in(THING)
    define(client, slug=SLUG)
    created(client)
    stranger = logged_in()
    assert stranger.get(f"/{SLUG}/").status_code == 403


@pytest.mark.django_db
@FAMILY_URLS
def test_an_unknown_slug_is_no_ui_page():
    assert logged_in(THING).get("/family-t8-nothing/").status_code == 404


@pytest.mark.django_db
@FAMILY_URLS
def test_a_family_type_can_be_written_through_its_page():
    client = logged_in(THING)
    define(client, slug=SLUG)
    created_page = client.post(
        f"/{SLUG}/", {"name": "via ui"}, content_type="application/json"
    )
    assert created_page.status_code == 201, created_page.content


@pytest.mark.django_db
@VERSIONED_UI
@override_settings(SCRUD_UI={"API_VERSION": "fui1"})
def test_a_version_that_does_not_serve_the_type_has_no_page():
    client = logged_in(THING)
    define(client, base="/fui1/", slug=SLUG, served={"fui2": "latest"})
    created(client, base="/fui2/")
    # The UI binds to fui1, which does not serve it: never through fui2.
    assert client.get(f"/{SLUG}/").status_code == 404


@pytest.mark.django_db
@VERSIONED_UI
@override_settings(SCRUD_UI={"API_VERSION": "fui2"})
def test_the_bound_version_serves_the_type_page_and_links_within_it():
    client = logged_in(THING)
    define(client, base="/fui1/", slug=SLUG, served={"fui2": "latest"})
    item = created(client, base="/fui2/")
    page = client.get(f"/{SLUG}/")
    assert page.status_code == 200, page.content
    pk = item.rstrip("/").rsplit("/", 1)[1]
    assert f"/{SLUG}/{pk}/".encode() in page.content
    assert b"/fui1/" not in page.content


@pytest.mark.django_db
@FAMILY_URLS
def test_an_embed_of_a_family_route_renders_its_resource():
    client = logged_in(THING)
    define(client, slug=SLUG)
    item = created(client, name="embedded one")
    path = item.replace("http://testserver", "")
    request = RequestFactory().get("/x/")
    request.user = _user_of(client)
    html = str(embed_for(request)(path))
    assert "embedded one" in html, html
    listed = str(embed_for(request)(f"/api/{SLUG}/"))
    assert "embedded one" in listed, listed
    assert api_url(SLUG, None) == f"/api/{SLUG}/"
    assert api_url(SLUG, "7") == f"/api/{SLUG}/7/"


def _user_of(client):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.get(pk=client.session["_auth_user_id"])


@pytest.mark.django_db
@FAMILY_URLS
def test_a_family_list_page_reads_its_type_row_a_bounded_number_of_times(monkeypatch):
    """The family type's row is read by the UI's decision (`served`) once per
    request, and by the family route's own path converter; never again for
    the page's checks. Pinned against a code type's page."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    import scrud_django.core.families as core_families

    from .family_urls import PARITY, PARITY_SLUG
    from .test_family_router import PARITY_URI

    PARITY.register()
    client = logged_in(THING, PARITY_URI)
    define(client, slug=SLUG)
    created(client)
    created(client, slug=PARITY_SLUG)
    calls = []
    real = core_families.served_family_type

    def spy(slug, **kwargs):
        calls.append(slug)
        return real(slug, **kwargs)

    monkeypatch.setattr(core_families, "served_family_type", spy)
    with CaptureQueriesContext(connection) as code:
        assert client.get(f"/{PARITY_SLUG}/").status_code == 200
    assert calls == [], calls  # a code type's page never looks for a family
    with CaptureQueriesContext(connection) as family:
        assert client.get(f"/{SLUG}/").status_code == 200
    # The UI's decision (its routes, its type, its computed check) reads the
    # row once; the page's checks read none. The rest is the family route's
    # converter and definition reads (the API's own).
    assert calls == [SLUG], calls
    assert len(family) <= len(code) + 24, (len(family), len(code))
