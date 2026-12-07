"""The UI and embeds serve a family type: its list and item pages render in
the API version the UI binds to, authorized by the core; an embed of a family
route renders that resource; a version that does not serve the type is a 404."""

import logging

import pytest
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext

from scrud_django import collection_type_uri_for
from scrud_django import families as public
from scrud_django.ui.embed import api_url, embed_for

from .factories import user_with
from .fixtures import isolate_code_families  # noqa: F401
from .steps import PlainClient
from .test_family_router import (
    PREFIX,
    THING,
    define,
    errors_logged,
    family_reads,
    logged_in,
)

SLUG = "family-t8-thing"
FAMILY_URLS = pytest.mark.urls("tests.family_urls")
VERSIONED_UI = pytest.mark.urls("tests.family_ui_versioned_urls")
OFF_UI = pytest.mark.urls("tests.family_ui_off_urls")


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
def test_the_list_page_of_a_family_that_serves_no_get_withholds_its_rows():
    """A family whose ``methods`` are ``{"POST", "OPTIONS"}`` serves no GET
    on its list: the API's list is 405, and the UI's page, for a requester
    granted both the list and the type, is 200 with no rows (the page serves
    a requester who may create but not list, as an intake form). It used to
    list the rows the API refuses (follow-up ``ui-unserved-list``, settled by
    the owner: the page withholds them)."""
    from scrud_django.core.types import TypeOptions

    prefix = "https://family-t8-post-only.test/types/"
    public.type_family(
        prefix, options=TypeOptions(methods=frozenset({"POST", "OPTIONS"}))
    )
    client = logged_in(prefix + "Thing")
    define(client, type_uri=prefix + "Thing", slug="family-t8-post-only")
    created(client, slug="family-t8-post-only", name=MARKER)
    assert client.get("/api/family-t8-post-only/").status_code == 405
    page = client.get("/family-t8-post-only/")
    assert page.status_code == 200, page.content
    assert "Allow" not in page.headers
    assert MARKER.encode() not in page.content
    assert "ETag" not in page.headers
    assert "Last-Modified" not in page.headers
    assert b"scrud-count" not in page.content


@pytest.mark.django_db
@FAMILY_URLS
def test_the_list_page_of_a_family_that_serves_neither_get_nor_post_is_405():
    from scrud_django.core.types import TypeOptions

    prefix = "https://family-t8-put-only.test/types/"
    public.type_family(
        prefix,
        options=TypeOptions(methods=frozenset({"PUT", "DELETE", "OPTIONS"})),
    )
    client = logged_in(prefix + "Thing")
    define(client, type_uri=prefix + "Thing", slug="family-t8-put-only")
    page = client.get("/family-t8-put-only/")
    assert page.status_code == 405, page.content


MARKER = "SECRET-MARKER-9f3a"


def intake(client, grants):
    """`client` has defined the type and stored a row holding `MARKER`;
    answers a client of a user holding `grants` on the type's URIs."""
    define(client, slug=SLUG)
    created(client, name=MARKER)
    lst = collection_type_uri_for(THING)
    spec = {
        method: [THING, lst] if method == "http.GET" else [THING] for method in grants
    }
    other = PlainClient()
    other.force_login(user_with((spec, "")))
    return other


@pytest.mark.django_db
@FAMILY_URLS
def test_a_requester_who_may_create_but_not_list_gets_the_page_without_rows():
    submitter = intake(logged_in(THING), ["http.POST"])
    page = submitter.get(f"/{SLUG}/")
    assert page.status_code == 200, page.content
    assert MARKER.encode() not in page.content
    assert b"scrud-count" not in page.content
    assert b"scrud-pager" not in page.content
    assert "ETag" not in page.headers
    assert "Last-Modified" not in page.headers
    head = submitter.head(f"/{SLUG}/")
    assert head.status_code == 200
    assert head.content == b""
    assert "ETag" not in head.headers
    # Nothing about the rows: not an out-of-range page, not a precondition.
    far = submitter.get(f"/{SLUG}/?page=99")
    assert far.status_code == 200, far.content
    assert MARKER.encode() not in far.content
    star = submitter.get(f"/{SLUG}/", HTTP_IF_NONE_MATCH="*")
    assert star.status_code == 200, star.content
    assert MARKER.encode() not in star.content


@pytest.mark.django_db
@FAMILY_URLS
def test_the_withheld_page_reads_no_row(monkeypatch):
    submitter = intake(logged_in(THING), ["http.POST"])
    from scrud_django.core import lists

    def forbidden(*args, **kwargs):
        raise AssertionError("a withheld page reads the rows")

    for name in ("list_queryset", "listed_rows", "readable_queryset"):
        monkeypatch.setattr(lists, name, forbidden)
    monkeypatch.setattr(lists, "requested_page", forbidden)
    monkeypatch.setattr(lists, "list_validators", forbidden)
    assert submitter.get(f"/{SLUG}/").status_code == 200


@pytest.mark.django_db
@FAMILY_URLS
def test_the_embed_of_a_list_withholds_its_rows_from_a_requester_who_may_only_create():
    submitter = intake(logged_in(THING), ["http.POST"])
    request = RequestFactory().get("/x/")
    request.user = _user_of(submitter)
    html = str(embed_for(request)(f"/api/{SLUG}/"))
    assert MARKER not in html, html
    assert "scrud-collection" in html, html
    assert "scrud-count" not in html, html


@pytest.mark.django_db
@FAMILY_URLS
def test_a_requester_who_may_create_but_not_list_creates_through_the_page():
    submitter = intake(logged_in(THING), ["http.POST"])
    page = submitter.post(
        f"/{SLUG}/", {"name": "from intake"}, content_type="application/json"
    )
    assert page.status_code == 201, page.content


@pytest.mark.django_db
@FAMILY_URLS
def test_a_requester_who_may_list_and_create_gets_the_rows_as_before():
    both = intake(logged_in(THING), ["http.GET", "http.POST"])
    page = both.get(f"/{SLUG}/")
    assert page.status_code == 200, page.content
    assert MARKER.encode() in page.content
    assert b"scrud-count" in page.content
    assert "ETag" in page.headers


@pytest.mark.django_db
@FAMILY_URLS
def test_a_requester_with_no_grants_is_still_refused_the_list_page():
    nobody = intake(logged_in(THING), [])
    assert nobody.get(f"/{SLUG}/").status_code == 403


@pytest.mark.django_db
@FAMILY_URLS
def test_a_stored_collection_wrapper_is_told_whether_the_page_lists(monkeypatch):
    from . import test_ui_render
    from .test_ui_render import make_component, make_stylesheet

    # The page's URLconf routes no UI type of its own (the helpers reverse a
    # route to register them): the types are registered all the same.
    monkeypatch.setattr(test_ui_render, "reverse", lambda *args, **kwargs: "")

    submitter = intake(logged_in(THING), ["http.POST"])
    lister = PlainClient()
    lister.force_login(
        user_with(
            (
                {
                    "http.GET": [THING, collection_type_uri_for(THING)],
                    "http.POST": [THING],
                },
                "",
            )
        )
    )
    make_component(
        "intake-wrapper",
        "<p>listed={{ listed }} count={{ count }}</p>{{ children|length }}",
    )
    make_stylesheet("intake", [(collection_type_uri_for(THING), "intake-wrapper")])
    withheld = submitter.get(f"/{SLUG}/")
    assert withheld.status_code == 200, withheld.content
    assert b"listed=False count=None" in withheld.content
    listed = lister.get(f"/{SLUG}/")
    assert b"listed=True count=1" in listed.content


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
@OFF_UI
def test_the_ui_bound_to_an_api_without_families_reads_no_family(caplog):
    """The UI bound to a version built with ``families=False`` (``fuo1``)
    looks no family type up: the page of a type a family serves everywhere
    is a 404, with no ERROR logged for a link it cannot reverse and no
    family read; bound to the version beside it (``fuo2``), it renders."""
    client = logged_in(THING)
    define(client, base="/fuo2/", slug=SLUG)
    with override_settings(SCRUD_UI={"API_VERSION": "fuo1"}):
        with caplog.at_level(logging.ERROR, logger="scrud_django.urls"):
            with CaptureQueriesContext(connection) as queries:
                page = client.get(f"/{SLUG}/")
    assert page.status_code == 404, page.content
    assert errors_logged(caplog) == []
    assert family_reads(queries.captured_queries) == []
    with override_settings(SCRUD_UI={"API_VERSION": "fuo2"}):
        page = client.get(f"/{SLUG}/")
    assert page.status_code == 200, page.content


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
        # The UI's decision names the database it reads (`using`); the path
        # converter, now in this module too, does not: only the UI's reads
        # are counted.
        if "using" in kwargs:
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


@pytest.mark.django_db
@VERSIONED_UI
@override_settings(SCRUD_UI={"API_VERSION": "fui1"})
def test_an_embed_of_a_family_route_in_a_version_the_ui_is_not_bound_to_is_refused(
    caplog,
):
    """The type is served by both versions; the UI binds to fui1, so an
    embed of fui2's family route is refused (`_in_ui_api`: not a resource
    view of the UI's API), while fui1's renders."""
    import logging

    client = logged_in(THING)
    define(client, base="/fui1/", slug=SLUG)
    item = created(client, base="/fui2/", name="in fui2")
    request = RequestFactory().get("/x/")
    request.user = _user_of(client)
    path = item.replace("http://testserver", "")
    assert path.startswith(f"/fui2/{SLUG}/"), path
    with caplog.at_level(logging.WARNING, logger="scrud_django.ui.embed"):
        refused = str(embed_for(request)(path))
        listed = str(embed_for(request)(f"/fui2/{SLUG}/"))
    for html in (refused, listed):
        assert "This embed was refused." in html, html
        assert "in fui2" not in html
    reasons = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert len(reasons) == 2, reasons
    assert all(reason.endswith("not a resource view") for reason in reasons), reasons
    rendered = str(embed_for(request)(path.replace("/fui2/", "/fui1/", 1)))
    assert "in fui2" in rendered, rendered


@pytest.mark.parametrize(
    ("url_name", "kwargs", "pk"),
    [("family-list", {}, None), ("family-detail", {"pk": 3}, "3")],
)
def test_a_code_type_slugged_family_is_not_read_as_a_family_route(
    monkeypatch, url_name, kwargs, pk
):
    """A code type whose slug is ``family`` has routes named
    ``family-list`` and ``family-detail``: an embed reads it as that type's
    route (no ``type_slug`` kwarg), not as the family router's."""
    from types import SimpleNamespace

    from scrud_django.ui import embed, pages

    asked = []
    match = SimpleNamespace(
        namespaces=[], namespace="", url_name=url_name, kwargs=kwargs
    )
    monkeypatch.setattr(embed, "resolve", lambda path: match)
    monkeypatch.setattr(embed, "_in_ui_api", lambda found: True)
    monkeypatch.setattr(embed, "get_script_prefix", lambda: "/")
    monkeypatch.setattr("scrud_django.ui.is_enabled", lambda: False)
    monkeypatch.setattr(pages, "is_computed", lambda slug: False)
    monkeypatch.setattr(pages, "served", lambda slug: asked.append(slug))
    assert embed._resolved("/api/family/") is None
    assert asked == ["family"]


def test_is_resource_view_reads_a_family_route_by_its_type_slug(monkeypatch):
    """`is_resource_view` takes a view with no slug of its own for the
    family route of `slug` only when the match carries the ``type_slug``
    kwarg, not by its route name alone."""
    from types import SimpleNamespace

    from scrud_django.core import types as core_types
    from scrud_django.ui.branches import middleware

    monkeypatch.setattr(core_types, "route_authorization", lambda view: "core")
    monkeypatch.setattr(core_types, "route_slug", lambda view: None)
    family = SimpleNamespace(url_name="family-list", kwargs={"type_slug": "a"})
    named_alike = SimpleNamespace(url_name="family-list", kwargs={"slug": "a"})
    assert middleware.is_resource_view(object(), "a", family)
    assert not middleware.is_resource_view(object(), "a", named_alike)
    assert not middleware.is_resource_view(object(), "b", family)


# The UI over DRF: `tests.mounted_urls` serves DRF's routes (`tests.urls`,
# its family routes included) under ``/api/`` and the UI at ``/``, as the UI
# serves DRF-routed code types (`tests.test_ui_drf_only_authorization`).
DRF_UI = pytest.mark.urls("tests.mounted_urls")


@pytest.mark.django_db
@pytest.mark.drf
@DRF_UI
def test_the_pages_and_embeds_of_a_family_type_served_by_drf_render():
    """The UI bound to DRF's (un-namespaced) API serves a family type DRF's
    family routes serve: its list and item pages render, linking to its
    pages; an embed of its DRF family route renders the resource; a reader
    without grants is refused by the core."""
    from django.urls import resolve

    client = logged_in(THING)
    define(client, slug=SLUG)
    item = created(client, name="on drf")
    path = item.replace("http://testserver", "")
    assert resolve(path).url_name == "family-detail"
    assert resolve(path).namespace == ""
    pk = item.rstrip("/").rsplit("/", 1)[1]
    page = client.get(f"/{SLUG}/")
    assert page.status_code == 200, page.content
    assert b"on drf" in page.content
    assert f"/{SLUG}/{pk}/".encode() in page.content
    page = client.get(f"/{SLUG}/{pk}/")
    assert page.status_code == 200, page.content
    assert b"on drf" in page.content
    request = RequestFactory().get("/x/")
    request.user = _user_of(client)
    html = str(embed_for(request)(path))
    assert "on drf" in html, html
    listed = str(embed_for(request)(f"/api/{SLUG}/"))
    assert "on drf" in listed, listed
    assert api_url(SLUG, None) == f"/api/{SLUG}/"
    assert api_url(SLUG, pk) == f"/api/{SLUG}/{pk}/"
    assert logged_in().get(f"/{SLUG}/").status_code == 403


def intake_family(prefix, slug, grants, options):
    """As `intake`, for a family under `prefix` with `options`; answers a
    client of a user holding `grants`, and the one that defined the type."""
    from scrud_django.core.types import TypeOptions

    public.type_family(prefix, options=TypeOptions(**options))
    type_uri = prefix + "Thing"
    client = logged_in(type_uri)
    define(client, type_uri=type_uri, slug=slug)
    created(client, slug=slug, name=MARKER)
    spec = {
        method: (
            [type_uri, collection_type_uri_for(type_uri)]
            if method == "http.GET"
            else [type_uri]
        )
        for method in grants
    }
    other = PlainClient()
    other.force_login(user_with((spec, "")))
    return other, client


@pytest.mark.django_db
@FAMILY_URLS
def test_a_content_filter_query_never_reaches_the_withheld_page():
    prefix = "https://family-t8-filtered.test/types/"
    slug = "family-t8-filtered"
    options = {"content_filter": True}
    submitter, definer = intake_family(prefix, slug, ["http.POST"], options)
    # The query a lister's page answers 400 (not a content key) ...
    assert definer.get(f"/{slug}/?1=x").status_code == 400
    # ... the withheld page does not read it.
    bad = submitter.get(f"/{slug}/?1=x")
    assert bad.status_code == 200, bad.content
    assert MARKER.encode() not in bad.content
    # A query that would filter the rows out (or in) changes nothing.
    for query in ("?name=first", f"?name={MARKER}", "?nosuch=1"):
        page = submitter.get(f"/{slug}/{query}")
        assert page.status_code == 200, (query, page.content)
        assert MARKER.encode() not in page.content


@pytest.mark.django_db
@FAMILY_URLS
def test_a_date_precondition_never_makes_the_withheld_page_a_304():
    submitter = intake(logged_in(THING), ["http.POST"])
    for date in ("Fri, 01 Jan 2100 00:00:00 GMT", "Mon, 01 Jan 1990 00:00:00 GMT"):
        page = submitter.get(f"/{SLUG}/", HTTP_IF_MODIFIED_SINCE=date)
        assert page.status_code == 200, (date, page.content)
        assert MARKER.encode() not in page.content
        assert "ETag" not in page.headers
        assert "Last-Modified" not in page.headers


@pytest.mark.django_db
@FAMILY_URLS
def test_the_withheld_page_of_a_far_page_or_a_star_match_has_no_validators():
    submitter = intake(logged_in(THING), ["http.POST"])
    far = submitter.get(f"/{SLUG}/?page=99")
    star = submitter.get(f"/{SLUG}/", HTTP_IF_NONE_MATCH="*")
    for page in (far, star):
        assert page.status_code == 200, page.content
        assert "ETag" not in page.headers
        assert "Last-Modified" not in page.headers


@pytest.mark.django_db
@FAMILY_URLS
def test_a_fault_of_the_list_check_is_not_a_withheld_page(monkeypatch):
    """Only an access refusal withholds the rows: a requester who may list
    and create, whose list check raises a database error, gets no 200 page
    (the fault propagates as the page answers errors; an empty page would pass it off as no rows)."""
    from django.db import DatabaseError

    from scrud_django.core import resources

    both = intake(logged_in(THING), ["http.GET", "http.POST"])
    real = resources.check_request

    def faulty(request, resource_type, requirement, **kwargs):
        if kwargs.get("list_route") and request.method == "GET":
            raise DatabaseError("boom")
        return real(request, resource_type, requirement, **kwargs)

    monkeypatch.setattr(resources, "check_request", faulty)
    with pytest.raises(DatabaseError):
        both.get(f"/{SLUG}/")


@pytest.mark.django_db
@FAMILY_URLS
def test_the_405_of_a_list_page_names_the_pages_methods():
    from scrud_django.core.types import TypeOptions

    prefix = "https://family-t8-put-allow.test/types/"
    public.type_family(
        prefix,
        options=TypeOptions(methods=frozenset({"PUT", "DELETE", "OPTIONS"})),
    )
    client = logged_in(prefix + "Thing")
    define(client, type_uri=prefix + "Thing", slug="family-t8-put-allow")
    api = client.get("/api/family-t8-put-allow/")
    page = client.get("/family-t8-put-allow/")
    assert api.status_code == page.status_code == 405
    assert api.headers["Allow"] == "OPTIONS"
    assert page.headers["Allow"] == ""


@pytest.mark.django_db
@FAMILY_URLS
def test_the_405s_of_a_list_page_that_answers_no_method_agree():
    from scrud_django.core.types import TypeOptions

    prefix = "https://family-t8-no-method.test/types/"
    public.type_family(
        prefix,
        options=TypeOptions(methods=frozenset({"PUT", "DELETE", "OPTIONS"})),
    )
    client = logged_in(prefix + "Thing")
    define(client, type_uri=prefix + "Thing", slug="family-t8-no-method")
    path = "/family-t8-no-method/"
    answers = [client.get(path), client.options(path), client.put(path)]
    assert [a.status_code for a in answers] == [405, 405, 405]
    assert [a.headers["Allow"] for a in answers] == ["", "", ""]


@pytest.mark.django_db
@FAMILY_URLS
def test_the_405_of_a_list_page_that_serves_post_names_get_head_and_post():
    from scrud_django.core.types import TypeOptions

    prefix = "https://family-t8-post-only.test/types/"
    public.type_family(
        prefix, options=TypeOptions(methods=frozenset({"POST", "OPTIONS"}))
    )
    client = logged_in(prefix + "Thing")
    define(client, type_uri=prefix + "Thing", slug="family-t8-post-only")
    page = client.options("/family-t8-post-only/")
    assert page.status_code == 405
    assert page.headers["Allow"] == "GET, HEAD, POST"


@pytest.mark.django_db
@FAMILY_URLS
def test_the_405s_of_an_item_page_that_serves_no_get_agree():
    from scrud_django.core.types import TypeOptions

    prefix = "https://family-t8-item-allow.test/types/"
    slug = "family-t8-item-allow"
    public.type_family(
        prefix,
        options=TypeOptions(methods=frozenset({"POST", "PUT", "DELETE", "OPTIONS"})),
    )
    client = logged_in(prefix + "Thing")
    define(client, type_uri=prefix + "Thing", slug=slug)
    location = created(client, slug=slug)
    pk = location.rstrip("/").rsplit("/", 1)[1]
    api = client.get(f"/api/{slug}/{pk}/")
    page = client.get(f"/{slug}/{pk}/")
    assert api.status_code == page.status_code == 405, page.content
    assert "GET" not in api.headers["Allow"]
    options = client.options(f"/{slug}/{pk}/")
    assert options.status_code == 405
    assert page.headers["Allow"] == options.headers["Allow"] == "PUT, DELETE"


STORED_PREFIX = "https://family-t8-stored.test/types/"


def _rows(client, count, slug):
    for number in range(count):
        created(client, slug=slug, name=f"row {number}")


def _queries_of(action) -> int:
    with CaptureQueriesContext(connection) as queries:
        action()
    return len(queries.captured_queries)


def _ui_list_cost(client, slug, rows) -> int:
    _rows(client, rows, slug)
    client.get(f"/{slug}/")  # warm the process caches
    return _queries_of(lambda: assert_ok(client.get(f"/{slug}/")))


def assert_ok(response):
    assert response.status_code == 200, response.content


@pytest.mark.django_db
@FAMILY_URLS
def test_a_ui_list_page_of_a_stored_familys_type_costs_the_same_for_2_and_12_rows():
    """The page decides once whether its type is a family's, not once per
    row (`family_type_memo`): the queries do not grow with the rows."""
    type_uri = STORED_PREFIX + "Thing"
    client = logged_in(type_uri)
    response = client.post(
        "/api/type-families/", dict(prefix=STORED_PREFIX), format="json"
    )
    assert response.status_code == 201, response.content
    define(client, type_uri=type_uri, slug="family-t8-stored")
    few = _ui_list_cost(client, "family-t8-stored", 2)
    many = _ui_list_cost(client, "family-t8-stored", 10)
    assert few == many


@pytest.mark.django_db
@FAMILY_URLS
def test_a_ui_list_page_of_a_code_familys_type_costs_the_same_for_2_and_12_rows():
    client = logged_in(THING)
    define(client, slug=SLUG)
    few = _ui_list_cost(client, SLUG, 2)
    many = _ui_list_cost(client, SLUG, 10)
    assert few == many


@pytest.mark.django_db
@FAMILY_URLS
def test_an_embed_of_a_stored_familys_list_costs_the_same_for_2_and_12_rows():
    type_uri = STORED_PREFIX + "Thing"
    client = logged_in(type_uri)
    client.post("/api/type-families/", dict(prefix=STORED_PREFIX), format="json")
    slug = "family-t8-stored"
    define(client, type_uri=type_uri, slug=slug)
    request = RequestFactory().get("/x/")
    request.user = _user_of(client)

    def embed_cost(rows):
        _rows(client, rows, slug)
        str(embed_for(request)(f"/api/{slug}/"))  # warm the process caches
        return _queries_of(lambda: str(embed_for(request)(f"/api/{slug}/")))

    assert embed_cost(2) == embed_cost(10)
