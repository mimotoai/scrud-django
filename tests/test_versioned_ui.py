"""The UI binds to one API version, ``SCRUD_UI["API_VERSION"]``
(`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/`` under the outer
namespace ``x``, a plain ``NinjaAPI`` at ``/v0/``, and the UI at ``/``):
its pages read through the version and link into it alone, its embeds
resolve in it alone, and a published branch reads no branch at any scrud
API's URLs. Several scrud APIs with no ``API_VERSION``, an ``API_VERSION``
that is not routed, or a version that does not serve the UI's types are
``scrud_django_ui.E003``; one unversioned API needs no setting. A link
reversed with no API serving the request never falls back into a version."""

import re
from html import unescape

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch

from scrud_django.core.urls import absolute_reverse
from scrud_django.core.versions import serving_as
from scrud_django.registration import ResourceRegistration
from scrud_django.ui import embed
from scrud_django.ui.branches.checks import prefix_problems
from scrud_django.ui.branches.middleware import find_mount
from scrud_django.ui.checks import UI_API_VERSION_ID, check_ui_api_version
from scrud_django.ui.conf import ui_namespace

from .ui import UI_URLCONF

VERSIONED = pytest.mark.urls("tests.versioned_urls")
ON_V2 = override_settings(SCRUD_UI={"API_VERSION": "v2"})
#: Every mount of `tests.versioned_urls` an href could point into.
API_MOUNTS = ("/v0/", "/v1/", "/x/v2/")
HREF = re.compile(r'(?:href|src|hx-get|hx-put|hx-delete|hx-post)="([^"]*)"')


@pytest.fixture
def admin(client):
    client.force_login(
        User.objects.create(username="admin", is_staff=True, is_superuser=True)
    )
    return client


@pytest.fixture
def served(db):
    """`tests.versioned_urls` loaded, and every type its versions serve (the
    UI's included) registered in the test's transaction, each for its
    version (`tests.test_versioned_api.served`)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_specs:
            spec.register(version=api.scrud_version.label)


def _e003():
    return [
        found for found in check_ui_api_version(None) if found.id == UI_API_VERSION_ID
    ]


def _created(client, path, body):
    response = client.post(path, body, content_type="application/json")
    assert response.status_code == 201, (path, response.content)
    return response["Location"].removeprefix("http://testserver")


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_the_ui_reads_and_links_through_its_version(admin, served):
    item = _created(admin, "/x/v2/todo-items/", {"title": "Chores", "items": []})
    pk = item.rstrip("/").rpartition("/")[2]
    assert item == f"/x/v2/todo-items/{pk}/"
    assert ui_namespace() == "x:scrud-v2"

    page = admin.get("/todo-items/")
    assert page.status_code == 200, page.content
    assert page["Content-Type"].startswith("text/html")
    text = page.content.decode()
    hrefs = [
        unescape(href).removeprefix("http://testserver") for href in HREF.findall(text)
    ]
    assert hrefs
    into_api = [href for href in hrefs if any(m in href for m in API_MOUNTS)]
    assert all(href.startswith("/x/v2/") for href in into_api), into_api
    assert "/v1/" not in text and "/v0/" not in text
    # The item's link is v2's (its slug, todo-items), mapped from v2's base
    # to the UI's.
    assert f"/todo-items/{pk}/" in hrefs, hrefs
    # Its page answers too; v1's slug is no page of the UI bound to v2.
    assert admin.get(f"/todo-items/{pk}/").status_code == 200
    assert admin.get("/todo-lists/").status_code == 404


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_embeds_resolve_in_the_ui_version_only(admin, served):
    item = _created(admin, "/x/v2/todo-items/", {"title": "Chores", "items": []})
    pk = item.rstrip("/").rpartition("/")[2]

    assert embed._resolve(f"/v1/todo-lists/{pk}/") is None
    target = embed._resolve(f"/x/v2/todo-items/{pk}/")
    assert target is not None
    assert (target.slug, target.pk) == ("todo-items", pk)
    assert target.served == f"/x/v2/todo-items/{pk}/"
    assert embed.api_url("todo-items") == "/x/v2/todo-items/"
    assert embed.api_url("todo-items", pk) == f"/x/v2/todo-items/{pk}/"
    with pytest.raises(NoReverseMatch):
        embed.api_url("todo-lists")


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_a_published_branch_ignores_every_api_prefix(served):
    ResourceRegistration.register(
        {"name": "b", "rbac_context": "a", "parent": "main", "prefix": "/b/"},
        "ui-branches",
    )
    found = find_mount("/b/todo-items/")
    assert found is not None
    assert (found[0].prefix, found[1]) == ("/b/", "/todo-items/")

    for path in ("/v1/todo-lists/", "/x/v2/todo-items/", "/x/v2/"):
        with CaptureQueriesContext(connection) as captured:
            assert find_mount(path) is None
        assert len(captured) == 0, (path, captured.captured_queries)
    # A plain NinjaAPI is no scrud API (ruling R6): its URLs are looked up
    # as any other, and no branch claims them.
    with CaptureQueriesContext(connection) as captured:
        assert find_mount("/v0/posts/") is None
    assert len(captured) == 1


@pytest.mark.django_db
@VERSIONED
def test_several_apis_without_a_ui_version_is_e003(served):
    assert ui_namespace() is None
    [error] = _e003()
    assert "'scrud-v1'" in error.msg and "'x:scrud-v2'" in error.msg
    assert 'SCRUD_UI["API_VERSION"]' in error.hint
    with ON_V2:
        assert _e003() == []


@pytest.mark.django_db
@VERSIONED
@override_settings(SCRUD_UI={"API_VERSION": "v9"})
def test_a_ui_version_that_is_not_routed_is_e003(served):
    assert ui_namespace() is None
    [error] = _e003()
    assert "'v9'" in error.msg
    assert "'v1', 'v2'" in error.hint


@pytest.mark.django_db
@pytest.mark.urls("tests.version_no_ui_types_urls")
def test_a_ui_version_that_does_not_serve_the_ui_types_is_e003():
    assert ui_namespace() == "scrud-no-ui"
    [error] = _e003()
    assert "'no-ui'" in error.msg and "ui-components" in error.msg


@pytest.mark.django_db
@pytest.mark.urls(UI_URLCONF)
def test_a_single_unversioned_api_needs_no_setting():
    assert _e003() == []


@pytest.mark.django_db
@pytest.mark.urls("tests.ninja_ui_urls")
def test_the_one_unversioned_api_is_the_ui_api():
    assert ui_namespace() == "scrud-ninja"
    assert _e003() == []


@pytest.mark.django_db
@VERSIONED
def test_no_request_and_no_api_never_falls_back_into_a_version(served):
    """A link reversed with no API serving the request (a UI page's, or no
    request) and no version named is no version's: the last resort of
    trying each noted namespace skips versions, which reverse within
    themselves alone."""
    page = RequestFactory().get("/todo-items/")
    for request in (None, page):
        with pytest.raises(NoReverseMatch):
            absolute_reverse("todo-lists-detail", args=["7"], request=request)
        with pytest.raises(NoReverseMatch):
            absolute_reverse("folders-list", request=request)
    # Naming the version still reverses within it.
    assert absolute_reverse("folders-list", namespace="scrud-v1") == "/v1/folders/"
    # Run as a version (the UI's pages run as the version they bind to), a
    # request no API serves links into that version.
    with serving_as("v2"):
        assert absolute_reverse("todo-items-detail", args=["7"], request=page) == (
            "http://testserver/x/v2/todo-items/7/"
        )
        with pytest.raises(NoReverseMatch):
            absolute_reverse("todo-lists-detail", args=["7"], request=page)


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_a_prefix_under_any_api_is_refused(served):
    """A branch's prefix under any scrud API's URLs is refused, not only
    under the URLs of the API the UI binds to; a plain NinjaAPI's are no
    scrud API's (ruling R6)."""
    for prefix, api in (("/v1/b/", "/v1/"), ("/x/v2/b/", "/x/v2/")):
        [problem] = prefix_problems(prefix, [], "default")
        assert f"under the API's URLs ({api!r})" in problem, problem
    assert prefix_problems("/v0/b/", [], "default") == []


@pytest.mark.django_db
@VERSIONED
def test_unbound_the_ui_reads_through_no_version(served):
    """Several scrud APIs, versions among them, and no ``API_VERSION``
    (``scrud_django_ui.E003``, which no WSGI or ASGI start-up runs): the UI
    finds no API rather than whichever version reverses first."""
    from scrud_django.core.urls import api_reverse, api_route_name
    from scrud_django.ui.branches.selection import api_base

    assert ui_namespace() is None
    for slug in ("folders", "todo-lists", "ui-components"):
        assert api_route_name(slug, "list") is None, slug
        with pytest.raises(NoReverseMatch):
            api_reverse(slug, "list")
    with pytest.raises(NoReverseMatch):
        api_base()
    assert embed._resolve("/v1/folders/") is None
    assert embed._resolve("/x/v2/folders/") is None
    with pytest.raises(NoReverseMatch):
        embed.api_url("folders")


@pytest.mark.django_db
@pytest.mark.urls("tests.version_beside_unversioned_urls")
@override_settings(SCRUD_UI={"API_VERSION": "beside"})
def test_a_type_only_another_api_serves_is_w004():
    """Bound to the version ``beside``, the UI does not serve
    ``partner-profiles``, which only the unversioned API beside it routes:
    ``scrud_django_ui.W004`` names it; ``folders``, which the version
    serves, is not named."""
    from scrud_django.ui.checks import UNROUTED_ID, check_unrouted_types
    from tests.version_beside_unversioned_urls import BESIDE, partner_profiles_spec

    partner_profiles_spec.register()
    for spec in BESIDE.scrud_specs:
        spec.register(version="beside")
    assert ui_namespace() == "scrud-beside"
    named = {
        found.obj for found in check_unrouted_types(None) if found.id == UNROUTED_ID
    }
    assert "partner-profiles" in named
    assert "folders" not in named
