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
from collections.abc import Mapping
from html import unescape

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core import checks
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, resolve

from scrud_django.core.urls import absolute_reverse
from scrud_django.core.versions import serving_as
from scrud_django.registration import ResourceRegistration
from scrud_django.ui import embed
from scrud_django.ui.branches.checks import prefix_problems
from scrud_django.ui.branches.middleware import find_mount
from scrud_django.ui.checks import UI_API_VERSION_ID, check_ui_api_version
from scrud_django.ui.conf import ui_namespace

from .resource_types import TODO_LIST_TYPE_URI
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
            spec.register(label=api.scrud_version.label)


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
        spec.register(label="beside")
    assert ui_namespace() == "scrud-beside"
    named = {
        found.obj for found in check_unrouted_types(None) if found.id == UNROUTED_ID
    }
    assert "partner-profiles" in named
    assert "folders" not in named


BESIDE_URLS = pytest.mark.urls("tests.version_beside_unversioned_urls")


@pytest.fixture
def beside_served(db):
    """`tests.version_beside_unversioned_urls` loaded, and its types
    registered: ``partner-profiles`` for the unversioned API at
    ``/plain/``, ``folders`` and the UI's for the version ``beside``."""
    from tests.version_beside_unversioned_urls import BESIDE, partner_profiles_spec

    partner_profiles_spec.register()
    for spec in BESIDE.scrud_specs:
        spec.register(label="beside")


@pytest.mark.django_db
@BESIDE_URLS
@override_settings(SCRUD_UI={"API_VERSION": "bseide"})
def test_a_mistyped_ui_version_serves_no_api(admin, beside_served):
    """``API_VERSION`` mistyped (``bseide`` for ``beside``) binds the UI to
    no API, never to the unversioned one beside the version: its pages
    404, writes included, its embeds refuse, it has no API base, and
    ``scrud_django_ui.E003`` names the label."""
    from scrud_django.ui.branches.selection import api_base
    from scrud_django.ui.conf import ui_version

    assert ui_namespace() is None
    assert ui_version() is None
    for path in ("/partner-profiles/", "/partner-profiles/7/", "/folders/"):
        assert admin.get(path).status_code == 404, path
    response = admin.post(
        "/partner-profiles/",
        {"name": "n"},
        content_type="application/json",
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 404, response.content
    assert embed._resolve("/plain/partner-profiles/7/") is None
    assert embed._resolve("/beside/folders/7/") is None
    for slug in ("partner-profiles", "folders"):
        with pytest.raises(NoReverseMatch):
            embed.api_url(slug)
    with pytest.raises(NoReverseMatch):
        api_base()
    [error] = _e003()
    assert "'bseide'" in error.msg, error.msg
    assert "'beside'" in error.hint, error.hint
    # Spelled right, the UI reads through the version, and still not the
    # unversioned API beside it.
    with override_settings(SCRUD_UI={"API_VERSION": "beside"}):
        assert ui_namespace() == "scrud-beside"
        assert admin.get("/folders/").status_code == 200
        assert admin.get("/partner-profiles/").status_code == 404
        assert _e003() == []


#: The studio's pages of a type, by path.
STUDIO_TYPE_PAGES = (
    "/studio/types/{slug}/",
    "/studio/types/{slug}/strip",
    "/studio/types/{slug}/sample",
    "/studio/types/{slug}/preview",
    "/studio/types/{slug}/explain",
    "/studio/types/{slug}/new-component/options",
)


@pytest.mark.django_db
@BESIDE_URLS
@override_settings(SCRUD_UI={"API_VERSION": "bseide"})
def test_a_mistyped_ui_version_serves_no_studio(client, beside_served):
    """Bound to no API (``API_VERSION`` mistyped), the studio answers 404,
    as the UI's pages do: its type pages, for the version's types and the
    unversioned API's alike, its type browser and its writes. It reads
    through no API, never the unversioned one beside the version. A user
    who is no superuser, as every user sees every type in the studio."""
    client.force_login(User.objects.create(username="author"))
    for slug in ("partner-profiles", "folders"):
        for page in STUDIO_TYPE_PAGES:
            path = page.format(slug=slug)
            response = client.get(path)
            assert response.status_code == 404, (path, response.content)
    assert client.get("/studio/").status_code == 404
    response = client.get("/studio/item?kind=ui-components&name=x")
    assert response.status_code == 404, response.content
    for path in (
        "/studio/live-preview",
        "/studio/new-component",
        "/studio/save-item",
        "/studio/revert-item",
        "/studio/pull",
        "/studio/push",
    ):
        response = client.post(path, {}, content_type="application/json")
        assert response.status_code == 404, (path, response.content)
    # Anonymous, the studio refuses as before: authentication comes first.
    client.logout()
    assert client.get("/studio/types/folders/").status_code == 401
    # Spelled right, the studio serves the version's type.
    client.force_login(User.objects.get(username="author"))
    with override_settings(SCRUD_UI={"API_VERSION": "beside"}):
        assert client.get("/studio/").status_code == 200
        for page in STUDIO_TYPE_PAGES:
            path = page.format(slug="folders")
            assert client.get(path).status_code == 200, path


@pytest.mark.django_db
@BESIDE_URLS
@override_settings(SCRUD_UI={"API_VERSION": "beside"})
def test_a_bound_studio_serves_only_its_versions_types(client, beside_served):
    """Bound to the version ``beside``, the studio reads through it alone,
    as the UI's pages do: a type only the unversioned API beside it serves
    (``partner-profiles``) has no studio page (404), and the version's own
    (``folders``) has. A user who is no superuser."""
    client.force_login(User.objects.create(username="author"))
    for page in STUDIO_TYPE_PAGES:
        path = page.format(slug="partner-profiles")
        response = client.get(path)
        assert response.status_code == 404, (path, response.content)
        path = page.format(slug="folders")
        assert client.get(path).status_code == 200, path
    assert client.get("/partner-profiles/").status_code == 404
    # Its type browser lists the version's types alone, a page each (the
    # htmx list too).
    for headers in ({}, {"HTTP_HX_REQUEST": "true"}):
        response = client.get("/studio/", **headers)
        assert response.status_code == 200
        listed = {t["slug"] for t in response.context["types"]}
        assert "folders" in listed, listed
        assert "partner-profiles" not in listed, listed
        assert "/studio/types/partner-profiles/" not in response.content.decode()
        for slug in listed:
            path = f"/studio/types/{slug}/"
            assert client.get(path).status_code == 200, path


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "setting", ["v2", ["v2"], ("API_VERSION", "v2"), [], "", 0, False]
)
def test_a_scrud_ui_that_is_not_a_mapping_is_e003(admin, served, setting):
    """A ``SCRUD_UI`` that is not a mapping is never ignored: it is
    ``scrud_django_ui.E003``, and the UI binds to no API."""
    from scrud_django.ui.conf import ui_version

    with override_settings(SCRUD_UI=setting):
        assert ui_namespace() is None
        assert ui_version() is None
        [error] = _e003()
        assert "SCRUD_UI" in error.msg and "mapping" in error.msg, error.msg
        assert '"API_VERSION"' in error.hint, error.hint
        assert admin.get("/todo-items/").status_code == 404
        assert admin.get("/todo-lists/").status_code == 404
        with pytest.raises(NoReverseMatch):
            embed.api_url("folders")


@pytest.mark.django_db
@pytest.mark.urls("tests.ninja_ui_urls")
@pytest.mark.parametrize("setting", ["v2", ["v2"], [], "", 0, False])
def test_a_scrud_ui_that_is_not_a_mapping_binds_to_no_api_even_beside_one_api(
    setting,
):
    """On a URLconf with one unversioned API, where an undecided UI would
    bind to it, a ``SCRUD_UI`` that is not a mapping is still `UNBOUND`
    (E003), never "undecided"."""
    from scrud_django.ui.conf import UNBOUND, ui_api

    assert ui_namespace() == "scrud-ninja"
    with override_settings(SCRUD_UI=setting):
        assert ui_api() is UNBOUND
        assert ui_namespace() is None
        assert [found.id for found in _e003()] == [UI_API_VERSION_ID]


@pytest.mark.django_db
@pytest.mark.urls("tests.ninja_ui_urls")
@pytest.mark.parametrize(
    "tags", [[checks.Tags.urls], None], ids=["urls-tag", "all-checks"]
)
def test_e003_is_registered_with_the_system_checks(tags):
    """E003 is reported by Django's check run (tagged ``urls``), not only by
    calling `check_ui_api_version`."""
    with override_settings(SCRUD_UI="v2"):
        ran = checks.run_checks(tags=tags)
    assert UI_API_VERSION_ID in {found.id for found in ran}, ran
    with override_settings(SCRUD_UI={}):
        ran = checks.run_checks(tags=tags)
    assert UI_API_VERSION_ID not in {found.id for found in ran}, ran


def test_only_an_unset_scrud_ui_is_an_empty_mapping():
    """``ui_settings`` maps an absent or ``None`` ``SCRUD_UI`` to ``{}``, and
    returns any other value as set (a falsy non-mapping is not "unset")."""
    from scrud_django.ui.conf import ui_settings

    with override_settings(SCRUD_UI=None):
        assert ui_settings() == {}
    with override_settings():
        del settings.SCRUD_UI
        assert ui_settings() == {}
    for setting in ([], "", 0, False):
        with override_settings(SCRUD_UI=setting):
            assert ui_settings() == setting
            assert not isinstance(ui_settings(), Mapping)


@pytest.mark.django_db
@pytest.mark.urls("tests.version_twice_ui_urls")
def test_a_ui_version_routed_under_two_namespaces_points_at_e014(admin):
    """A version routed under two namespaces (``scrud_django.E014``) is no
    API the UI can bind to, named or not: `ui_version` and `ui_namespace`
    agree (both ``None``), its pages 404, and ``scrud_django_ui.E003``
    points at E014, not at ``API_VERSION``, which cannot help."""
    from scrud_django.ui.conf import ui_version
    from tests.version_twice_ui_urls import TWICE

    for spec in TWICE.scrud_specs:
        spec.register(label="ui-twice")
    for setting in ({}, {"API_VERSION": "ui-twice"}):
        with override_settings(SCRUD_UI=setting):
            assert ui_version() is None, setting
            assert ui_namespace() is None, setting
            assert admin.get("/folders/").status_code == 404, setting
            [error] = _e003()
            assert "'ui-twice'" in error.msg, error.msg
            assert "'a:scrud-ui-twice'" in error.msg, error.msg
            assert "'b:scrud-ui-twice'" in error.msg, error.msg
            assert "scrud_django.E014" in error.hint, error.hint
            assert "API_VERSION" not in error.hint, error.hint


@pytest.fixture
def received():
    """Every ``scrud_post_save`` sent while the test runs, as keyword
    dicts."""
    from scrud_django.core.signals import scrud_post_save

    sent = []

    def receiver(sender, **kwargs):
        sent.append(kwargs)

    scrud_post_save.connect(receiver, weak=False, dispatch_uid="test-ui-api-label")
    yield sent
    scrud_post_save.disconnect(dispatch_uid="test-ui-api-label")


@pytest.mark.django_db
@VERSIONED
@override_settings(
    SCRUD_UI={"API_VERSION": "v2"}, SCRUD_OUTBOX={"TYPES": [TODO_LIST_TYPE_URI]}
)
def test_ui_writes_carry_the_ui_version(admin, served, received):
    """A write through the UI bound to ``v2`` (a page's, the studio's) is
    v2's: its decision and its outbox event carry the label ``v2``, and the
    studio's reverses (`scrud_django.ui.conf.ui_reverse`) land in v2's routes,
    at v2's slug."""
    from scrud_django.outbox.models import OutboxEvent
    from scrud_django.ui.conf import ui_serving
    from scrud_django.ui.studio import answers

    body = {"title": "Chores", "items": []}
    response = admin.post(
        "/todo-items/", body, content_type="application/json", HTTP_HX_REQUEST="true"
    )
    assert response.status_code == 201, response.content
    pk = response["Location"].rstrip("/").rpartition("/")[2]
    (sent,) = received
    assert sent["api_label"] == "v2"
    assert sent["decision"].api_label == "v2"

    request = RequestFactory().post("/studio/")
    request.user = User.objects.get(username="admin")
    internal = answers._internal(request, "todo-items", "PUT", pk, body, None)
    assert internal.path == f"/x/v2/todo-items/{pk}/"
    assert answers._internal(request, "todo-items", "POST", None, body, None).path == (
        "/x/v2/todo-items/"
    )
    received.clear()
    with ui_serving():
        answer = answers.write(request, "todo-items", "POST", body=body)
    assert answer.status == 201, answer.body
    assert "/x/v2/todo-items/" in answer.location, answer.location
    (sent,) = received
    assert sent["api_label"] == "v2"
    assert sent["decision"].api_label == "v2"
    labels = list(
        OutboxEvent.objects.order_by("pk").values_list("api_label", flat=True)
    )
    assert labels == ["v2", "v2"]


@pytest.mark.django_db
@BESIDE_URLS
def test_no_ui_version_among_versions_serves_no_api(admin, beside_served):
    """Several scrud APIs, one of them a version, and no ``API_VERSION``:
    the UI binds to no API, never guessing the unversioned one beside the
    version (``scrud_django_ui.E003`` reports it)."""
    from scrud_django.ui.branches.selection import api_base
    from scrud_django.ui.conf import UNBOUND, ui_api, ui_version

    assert ui_api() is UNBOUND
    assert ui_namespace() is None
    assert ui_version() is None
    for path in ("/partner-profiles/", "/partner-profiles/7/", "/folders/"):
        assert admin.get(path).status_code == 404, path
    assert embed._resolve("/plain/partner-profiles/7/") is None
    with pytest.raises(NoReverseMatch):
        embed.api_url("partner-profiles")
    with pytest.raises(NoReverseMatch):
        api_base()
    [error] = _e003()
    assert "'plain-beside'" in error.msg and "'scrud-beside'" in error.msg
    assert "binds to no API" in error.msg, error.msg
    assert "'beside'" in error.hint, error.hint


@pytest.mark.django_db
@pytest.mark.urls("tests.nested_ui_api_urls")
def test_an_unversioned_api_under_an_outer_namespace_embeds_its_own_paths():
    """The one unversioned API sits under an outer namespace: the UI binds
    to its full namespace, ``api_url`` reverses there, and the embed
    resolver accepts the paths it gives."""
    from scrud_django.ui.conf import ui_api

    assert ui_api() == ("outer:scrud-ninja", None)
    path = embed.api_url("ui-components")
    assert path == "/outer/api/ui-components/"
    target = embed._resolve(path)
    assert target is not None
    assert (target.slug, target.pk) == ("ui-components", None)
    assert target.served == path
    target = embed._resolve("/outer/api/ui-components/7/")
    assert target is not None
    assert (target.slug, target.pk) == ("ui-components", "7")


@pytest.mark.parametrize(
    ("namespaces", "accepted"),
    [([], True), (["outer", "scrud-ninja"], True), (["elsewhere"], False)],
)
def test_an_unversioned_binding_also_accepts_the_bare_routes(
    monkeypatch, namespaces, accepted
):
    """Bound to an unversioned API, the embed resolver still accepts a route
    outside any namespace, where `ui_reverse` looks first (a project whose
    type routes are mounted bare beside ``scrud_django.urls``, as the suite
    without DRF mounts them), besides the bound API's full namespace; a
    namespace no API notes stays refused."""
    from django.urls import ResolverMatch

    monkeypatch.setattr(embed, "ui_api", lambda: ("outer:scrud-ninja", None))
    match = ResolverMatch(lambda request: None, (), {}, namespaces=namespaces)
    assert embed._in_ui_api(match) is accepted


@pytest.mark.django_db
@pytest.mark.urls("tests.two_ninja_apis_urls")
def test_several_unversioned_apis_keep_the_first_that_reverses():
    """Several unversioned APIs and no version: no ``API_VERSION`` to name,
    so the UI keeps the lookup it had before versions."""
    from scrud_django.ui.conf import ui_api, ui_route_name

    assert ui_api() is None
    assert ui_route_name("partner-profiles", "list") == (
        "ninja-a:partner-profiles-list"
    )
    assert _e003() == []


def test_unbound_is_one_object_under_copy_and_pickle():
    """`types.md` M5: `UNBOUND` is compared by identity (``is UNBOUND``),
    so a copied or unpickled one (a cached answer, say) is the same
    object."""
    import copy
    import pickle

    from scrud_django.ui.conf import UNBOUND

    assert copy.copy(UNBOUND) is UNBOUND
    assert copy.deepcopy(UNBOUND) is UNBOUND
    assert copy.deepcopy({"bound": [UNBOUND]})["bound"][0] is UNBOUND
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert pickle.loads(pickle.dumps(UNBOUND, protocol)) is UNBOUND


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_every_studio_and_branch_file_view_runs_as_the_ui_version(
    admin, served, monkeypatch
):
    """Each studio route (`scrud_django.ui.studio.urls`) and the CSS and JS
    file routes run as the version the UI binds to (``serving_ui``), as its
    pages do: the label each reads, recorded where each view starts (the
    studio's authentication, the files' answer), is v2's."""
    from scrud_django.core.versions import serving_label
    from scrud_django.ui.branches import file_views
    from scrud_django.ui.studio import urls as studio_urls
    from scrud_django.ui.studio import views as studio_views
    from scrud_django.ui.urls import ui_urlpatterns

    read = []
    check_authenticated = studio_views.check_authenticated

    def recording(request):
        read.append(serving_label())
        return check_authenticated(request)

    def served_file(request, files, name, etag, content_type):
        read.append(serving_label())
        return HttpResponse(status=404)

    monkeypatch.setattr(studio_views, "check_authenticated", recording)
    monkeypatch.setattr(file_views, "_served", served_file)
    user = User.objects.get(username="admin")
    files = [p for p in ui_urlpatterns if p.name in ("ui-css-file", "ui-js-file")]
    patterns = [*studio_urls.urlpatterns, *files]
    assert len(files) == 2 and len(patterns) == len(studio_urls.urlpatterns) + 2
    for pattern in patterns:
        read.clear()
        request = RequestFactory().get("/studio/")
        request.user = user
        request.session = admin.session
        pattern.callback(request, **dict.fromkeys(pattern.pattern.converters, "x"))
        assert read == ["v2"], (str(pattern.pattern), read)
    # A slug only v2 serves (v1's to-do lists are v2's ``todo-items``) has
    # a studio page; bound to v1, it has none.
    assert admin.get("/studio/types/todo-items/").status_code == 200
    assert admin.get("/studio/types/todo-lists/").status_code == 404
    with override_settings(SCRUD_UI={"API_VERSION": "v1"}):
        assert admin.get("/studio/types/todo-items/").status_code == 404
        assert admin.get("/studio/types/todo-lists/").status_code == 200


@pytest.mark.django_db
@VERSIONED
@override_settings(SCRUD_UI={"API_VERSION": ["v1"]})
def test_an_api_version_that_is_no_str_binds_the_ui_to_no_api(served):
    # A list (unhashable) is no label: no API, not a TypeError.
    from scrud_django.ui.conf import UNBOUND, ui_api, ui_version

    assert ui_api() is UNBOUND
    assert ui_namespace() is None
    assert ui_version() is None
    assert [found.obj for found in _e003()], check_ui_api_version(None)


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_a_version_registered_after_the_urlconf_was_read_is_bound(served, monkeypatch):
    # The routed APIs are cached per URLconf and per registered versions:
    # one registered later (a URLconf importing another) is seen.
    from scrud_django.core import versions as versions_module
    from scrud_django.core.versions import register_version
    from scrud_django.ui.conf import UNBOUND, routed_apis, ui_api

    v2 = versions_module.versions()["v2"]
    without = {k: v for k, v in versions_module.versions().items() if k != "v2"}
    monkeypatch.setattr(versions_module, "_versions", without)
    assert ("x:scrud-v2", "v2") not in routed_apis()
    assert ui_api() is UNBOUND
    register_version(v2)
    assert ("x:scrud-v2", "v2") in routed_apis()
    assert ui_api() == ("x:scrud-v2", v2)


@pytest.mark.django_db
@BESIDE_URLS
@override_settings(SCRUD_UI={"API_VERSION": "bseide"})
def test_an_unbound_ui_reads_through_the_api_serving_the_request(beside_served):
    # Bound to no API, the UI finds no route of its own, but a request an
    # API serves still names that API's.
    from scrud_django.ui.conf import ui_route_name

    assert ui_route_name("partner-profiles", "list") is None
    request = RequestFactory().get("/plain/partner-profiles/")
    request.resolver_match = resolve(request.path)
    assert ui_route_name("partner-profiles", "list", request=request) == (
        "plain-beside:partner-profiles-list"
    )


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize(
    "version, own, other",
    [("v1", "todo-lists", "todo-items"), ("v2", "todo-items", "todo-lists")],
)
def test_a_bound_studio_serves_and_lists_a_type_under_its_versions_slug(
    admin, served, version, own, other
):
    """One type, one row (its slug v1's ``todo-lists``), served by v2 under
    ``todo-items``: bound to a version, the studio's type pages, strip and
    type browser name it by that version's slug, never the other's."""
    with override_settings(SCRUD_UI={"API_VERSION": version}):
        for page in STUDIO_TYPE_PAGES:
            path = page.format(slug=own)
            response = admin.get(path)
            assert response.status_code == 200, (path, response.content)
            path = page.format(slug=other)
            assert admin.get(path).status_code == 404, path
        for headers in ({}, {"HTTP_HX_REQUEST": "true"}):
            response = admin.get("/studio/", **headers)
            assert response.status_code == 200
            listed = {t["slug"]: t["type_uri"] for t in response.context["types"]}
            assert listed.get(own) == TODO_LIST_TYPE_URI, listed
            assert other not in listed, listed
            assert TODO_LIST_TYPE_URI in response.content.decode()
            assert f"/studio/types/{own}/" in response.content.decode()
            assert f"/studio/types/{other}/" not in response.content.decode()


@pytest.mark.django_db
@VERSIONED
def test_the_type_catalog_lists_the_serving_versions_types(admin, served):
    """``ui-type-catalog/all/`` (follow-up ``studio-catalog-under-version``):
    served by a version, its types alone, each under its slug there (v2
    adds ``tags`` and serves the to-do lists as ``todo-items``)."""
    from tests.versioned import TAG

    catalogs = {}
    for version, base in (("v1", "/v1/"), ("v2", "/x/v2/")):
        response = admin.get(f"{base}ui-type-catalog/all/")
        assert response.status_code == 200, response.content
        catalogs[version] = {t["slug"]: t["type_uri"] for t in response.json()["types"]}
    assert catalogs["v1"]["todo-lists"] == TODO_LIST_TYPE_URI
    assert "todo-items" not in catalogs["v1"]
    assert TAG not in catalogs["v1"].values()
    assert catalogs["v2"]["todo-items"] == TODO_LIST_TYPE_URI
    assert "todo-lists" not in catalogs["v2"]
    assert catalogs["v2"]["tags"] == TAG
    # Both list the built-in and UI types, under their own slugs.
    for listed in catalogs.values():
        assert "json-schema" in listed and "ui-branch-items" in listed, listed


@pytest.mark.django_db
@BESIDE_URLS
@pytest.mark.parametrize("bound", ["beside", "bseide"], ids=["bound", "unbound"])
def test_a_versions_type_catalog_leaves_out_an_unversioned_apis_type(
    admin, beside_served, bound
):
    """``partner-profiles``, which only the unversioned API beside the
    version serves (its unversioned registration gives it a slug), is in no
    catalog of the version, as it has no page there; the version's own types
    are. With the UI bound to no API (``bseide``), no UI filter applies: the
    version's catalog leaves it out by itself."""
    with override_settings(SCRUD_UI={"API_VERSION": bound}):
        response = admin.get("/beside/ui-type-catalog/all/")
        assert response.status_code == 200, response.content
        listed = {t["slug"] for t in response.json()["types"]}
        assert "partner-profiles" not in listed, listed
        assert {"folders", "json-schema", "ui-branch-items"} <= listed, listed
        assert admin.get("/beside/partner-profiles/").status_code == 404
        assert admin.get("/studio/types/partner-profiles/").status_code == 404


@pytest.mark.django_db
@VERSIONED
@ON_V2
def test_the_ui_versions_catalog_leaves_out_a_type_the_ui_refuses(
    admin, served, monkeypatch
):
    """Served by the version the UI binds to, the catalog the workbench's
    type picker embeds lists the types the studio has pages for: one the UI
    refuses (a custom ``viewset_class``'s, `pages.refusal`) is left out, as
    the type browser leaves it out. Another version's catalog keeps it."""
    from scrud_django.ui import pages

    refusal = pages.refusal
    monkeypatch.setattr(
        pages, "refusal", lambda slug: "refused" if slug == "folders" else refusal(slug)
    )
    assert admin.get("/studio/types/folders/").status_code == 404
    browsed = {t["slug"] for t in admin.get("/studio/").context["types"]}
    v2 = {t["slug"] for t in admin.get("/x/v2/ui-type-catalog/all/").json()["types"]}
    v1 = {t["slug"] for t in admin.get("/v1/ui-type-catalog/all/").json()["types"]}
    assert "folders" not in v2 and "folders" not in browsed
    assert v2 == browsed
    assert {"todo-items", "tags"} <= v2
    assert "folders" in v1
