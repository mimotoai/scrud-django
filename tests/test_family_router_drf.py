"""The family router on DRF (``scrud_django.drf.families.family_urls``): a
type defined through the API is served by DRF's routes and answers as a
code-declared DRF type does; every other path falls through to what the
URLconf mounts after them."""

import pytest
from django.test import override_settings
from django.urls import Resolver404, resolve, reverse

from scrud_django import families as public
from scrud_django.core.types import TypeOptions

from .fixtures import (  # noqa: F401
    isolate_code_families,
    isolate_representations,
)
from .front_ends import split_links
from .test_family_router import (
    answer,
    define,
    exchanges,
    logged_in,
    put,
    store,
    store_bare,
)

# As `tests.family_drf_urls` declares its code type (not imported here: its
# import registers the type, which writes the database).
PARITY_URI = "tests://FamilyDrfParity"
PARITY_SLUG = "family-drf-parity"

PREFIX = "https://family-drf.test/types/"
THING = PREFIX + "Thing"
SLUG = "family-drf-thing"
DRF_URLS = pytest.mark.urls("tests.family_drf_urls")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)


@pytest.fixture
def parity():
    """`tests.family_drf_urls`' code-declared type, its row stored: the
    first test to import the URLconf stored it, and that test's rollback
    removed it."""
    from .family_drf_urls import PARITY

    PARITY.register()


def defined(client, type_uri=THING, slug=SLUG, **extra):
    """`define` through DRF's definitions route; the definition's
    response."""
    return define(client, base="/api/", type_uri=type_uri, slug=slug, **extra)


# --- answers as a code-declared type's -------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_a_defined_type_answers_as_a_code_type_does(parity):
    client = logged_in(THING, PARITY_URI)
    defined(client)
    family_answers = exchanges(client, f"/api/{SLUG}/")
    code_answers = exchanges(client, f"/api/{PARITY_SLUG}/")
    assert [name for name, _ in family_answers] == [name for name, _ in code_answers]
    for (name, ours), (_, theirs) in zip(family_answers, code_answers, strict=True):
        assert answer(ours, SLUG, THING) == answer(theirs, PARITY_SLUG, PARITY_URI), (
            name
        )
    statuses = [response.status_code for _, response in family_answers]
    assert statuses == [201, 200, 200, 204, 200, 200, 204, 405, 200, 204, 404, 404]
    assert statuses == [response.status_code for _, response in code_answers]


@pytest.mark.django_db
@DRF_URLS
def test_links_name_the_family_route():
    """The Location, each list item's ``href`` and the item's Link are the
    family routes' (``family-detail``, ``family-list``, reversed with
    ``type_slug``), never the foreign route named ``<slug>-detail``
    mounted after them."""
    client = logged_in(THING)
    defined(client)
    created = client.post(f"/api/{SLUG}/", {"name": "a"}, format="json")
    assert created.status_code == 201, created.content
    location = created["Location"]
    assert location.startswith(f"http://testserver/api/{SLUG}/"), location
    assert "/api/foreign/" not in location
    item_path = location.removeprefix("http://testserver")
    match = resolve(item_path)
    assert match.url_name == "family-detail"
    assert item_path == reverse(
        "family-detail", kwargs={"type_slug": SLUG, "slug": match.kwargs["slug"]}
    )
    assert reverse("family-list", kwargs={"type_slug": SLUG}) == f"/api/{SLUG}/"
    listed = client.get(f"/api/{SLUG}/")
    assert listed.status_code == 200, listed.content
    item = listed.json()["content"][0]
    assert item["href"] == location
    assert "/api/foreign/" not in item["link"], item["link"]
    read = client.get(location)
    assert read.status_code == 200, read.content
    assert "/api/foreign/" not in read["Link"], read["Link"]
    assert "/api/json-schema/" in read["Link"], read["Link"]
    assert f"/api/collections-json-schema/{SLUG}/" in listed["Link"], listed["Link"]


@pytest.mark.django_db
@DRF_URLS
def test_conditional_requests(parity):
    client = logged_in(THING, PARITY_URI)
    defined(client)
    for slug in (SLUG, PARITY_SLUG):
        created = client.post(f"/api/{slug}/", {"name": "first"}, format="json")
        assert created.status_code == 201, created.content
        item = created["Location"]
        etag = created["ETag"]
        assert client.get(item, HTTP_IF_NONE_MATCH=etag).status_code == 304, slug
        stale = client.put(
            item, {"name": "x"}, format="json", HTTP_IF_MATCH='"not-the-etag"'
        )
        assert stale.status_code == 412, (slug, stale.content)
        missing = client.put(item, {"name": "x"}, format="json")
        assert missing.status_code == 428, (slug, missing.content)
        listed = client.get(f"/api/{slug}/")
        again = client.get(f"/api/{slug}/", HTTP_IF_NONE_MATCH=listed["ETag"])
        assert again.status_code == 304, slug
        assert client.get(item).json() == {"name": "first"}


# --- every other path falls through ------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_other_paths_fall_through():
    client = logged_in(THING)
    defined(client)
    # A family type is served, so the family routes are tried first.
    assert client.get(f"/api/{SLUG}/").status_code == 200
    assert resolve(f"/api/{SLUG}/").url_name == "family-list"
    # The plain view mounted after them answers.
    response = client.get("/api/family-drf-plain/")
    assert (response.status_code, response.json()) == (200, {"plain": "list"})
    # A slug that is no type is Django's 404: no pattern matches it.
    assert client.get("/api/nothing-here/").status_code == 404
    for path in ("/api/nothing-here/", "/api/nothing-here/1/"):
        with pytest.raises(Resolver404):
            resolve(path)


@pytest.mark.django_db
@DRF_URLS
def test_types_outside_a_family_or_without_a_definition_are_not_served():
    outside = "https://nofamily-drf.test/types/Thing"
    store(outside, "nofamily-drf-thing")
    store_bare(PREFIX + "Bare", "family-drf-bare")
    client = logged_in(outside, PREFIX + "Bare")
    for slug in ("nofamily-drf-thing", "family-drf-bare"):
        assert client.get(f"/api/{slug}/").status_code == 404, slug
        for path in (f"/api/{slug}/", f"/api/{slug}/1/"):
            with pytest.raises(Resolver404):
                resolve(path)
    # Under the family, a type stored alike is served.
    store(PREFIX + "Stored", "family-drf-stored")
    assert resolve("/api/family-drf-stored/").url_name == "family-list"


@pytest.mark.django_db
@DRF_URLS
def test_a_code_claimed_iri_is_not_served(monkeypatch):
    """The code-declared type wins: once code claims the IRI of a type
    defined under a family, the family routes no longer serve it."""
    from scrud_django import registration

    isolate_representations(monkeypatch)
    claimed = PREFIX + "Claimed"
    store(claimed, "family-drf-claimed")
    assert resolve("/api/family-drf-claimed/").url_name == "family-list"
    registration.json_resource_type_spec(
        claimed, "family-drf-claimed", schema_func=lambda: {"type": "object"}
    ).register()
    for path in ("/api/family-drf-claimed/", "/api/family-drf-claimed/1/"):
        with pytest.raises(Resolver404):
            resolve(path)


# --- fixed routes always win ------------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_a_slug_shadowing_a_later_drf_route_is_refused():
    """The plain view mounted after DRF's routes keeps its path: a
    definition whose slug the family route would shadow there is refused
    (400, naming the route), and nothing is stored."""
    from scrud_django.models import ResourceType

    client = logged_in()
    response = client.post(
        "/api/type-definitions/",
        dict(
            type_uri=THING,
            slug="family-drf-plain",
            schema={"type": "object"},
            context={"@context": {}},
        ),
        format="json",
    )
    assert response.status_code == 400, response.content
    text = response.content.decode()
    assert "type-definition-invalid" in text, text
    assert "/api/family-drf-plain/" in text, text
    assert not ResourceType.objects.filter(type_uri=THING).exists()
    assert client.get("/api/family-drf-plain/").json() == {"plain": "list"}


# --- hooks -----------------------------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_code_family_hooks_run():
    """A code family's write hooks run on DRF's family routes, as on
    ninja's: a create, a replace and a destroy call each once."""
    prefix = "https://family-drf-hooked.test/types/"
    calls = []

    def prepare_write(request, resource_type, body, *, instance, using):
        calls.append(("prepare_write", resource_type.slug, instance is None))
        body["prepared"] = True
        return body

    def after_write(request, resource_type, saved, *, created, using):
        calls.append(("after_write", resource_type.slug, created))

    def before_destroy(request, resource_type, instance, *, using):
        calls.append(("before_destroy", resource_type.slug, instance.pk))

    public.type_family(
        prefix,
        options=TypeOptions(
            prepare_write=prepare_write,
            after_write=after_write,
            before_destroy=before_destroy,
        ),
    )
    slug = "family-drf-hooked"
    client = logged_in(prefix + "Thing")
    defined(
        client,
        type_uri=prefix + "Thing",
        slug=slug,
        schema={
            "type": "object",
            "properties": {"name": {"type": "string"}, "prepared": {}},
        },
    )
    created = client.post(f"/api/{slug}/", {"name": "a"}, format="json")
    assert created.status_code == 201, created.content
    assert created.json() == {"name": "a", "prepared": True}
    assert calls == [
        ("prepare_write", slug, True),
        ("after_write", slug, True),
    ]
    del calls[:]
    item = created["Location"]
    replaced = client.put(
        item, {"name": "b"}, format="json", HTTP_IF_MATCH=created["ETag"]
    )
    assert replaced.status_code == 200, replaced.content
    assert replaced.json() == {"name": "b", "prepared": True}
    assert calls == [
        ("prepare_write", slug, False),
        ("after_write", slug, False),
    ]
    del calls[:]
    key = int(resolve(item.removeprefix("http://testserver")).kwargs["slug"])
    destroyed = client.delete(item, HTTP_IF_MATCH=replaced["ETag"])
    assert destroyed.status_code == 204, destroyed.content
    assert calls == [("before_destroy", slug, key)]


@pytest.mark.django_db
@override_settings(ROOT_URLCONF="tests.family_drf_and_ninja_urls")
@pytest.mark.parametrize("mount", ["/drf/", "/ninja/"])
def test_prepare_write_may_return_another_body(mount):
    """A code family's ``prepare_write`` is given a copy of the body and
    returns the body validated and saved (`TypeOptions`): one returning a
    new ``dict`` is a 201 (and a 200) on DRF's family routes as on ninja's,
    the body saved and answered its own, the copy it was given left as the
    request sent it."""
    prefix = "https://family-drf-prepared.test/types/"
    given = []

    def prepare_write(request, resource_type, body, *, instance, using):
        given.append(dict(body))
        return {**body, "prepared": "create" if instance is None else "update"}

    public.type_family(prefix, options=TypeOptions(prepare_write=prepare_write))
    slug = "family-drf-prepared"
    client = logged_in(prefix + "Thing")
    define(
        client,
        base=mount,
        type_uri=prefix + "Thing",
        slug=slug,
        schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "prepared": {"enum": ["create", "update"]},
            },
            "required": ["prepared"],
        },
    )
    created = client.post(f"{mount}{slug}/", {"name": "a"}, format="json")
    assert created.status_code == 201, created.content
    assert created.json() == {"name": "a", "prepared": "create"}
    item = created["Location"]
    assert client.get(item).json() == {"name": "a", "prepared": "create"}
    replaced = client.put(
        item, {"name": "b"}, format="json", HTTP_IF_MATCH=created["ETag"]
    )
    assert replaced.status_code == 200, replaced.content
    assert replaced.json() == {"name": "b", "prepared": "update"}
    assert given == [{"name": "a"}, {"name": "b"}]


# --- describe mode and route marks -------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_describe_mode_does_not_raise():
    """scrudful's HTTP Schema Resources of the family routes, built without
    a request (no type), render; the routes' OPTIONS link to them."""
    client = logged_in(THING)
    defined(client)
    for name in ("family-list", "family-detail"):
        response = client.get(f"/api/_hsr/{name}")
        assert response.status_code == 200, (name, response.content)
        assert isinstance(response.json(), dict)
    response = client.options(f"/api/{SLUG}/")
    assert "/api/_hsr/family-list" in response["Link"], response["Link"]


@pytest.mark.django_db
@DRF_URLS
def test_the_family_routes_are_marked_as_scruds_own():
    """The family routes' views are marked as scrud's own viewsets' are
    (`mark_route`): nothing of them authorizes beyond the core's checks,
    and no fixed slug is recorded."""
    from scrud_django.core.types import route_authorization, route_slug

    client = logged_in(THING)
    defined(client)
    for path in (f"/api/{SLUG}/", f"/api/{SLUG}/1/"):
        view = resolve(path).func
        assert route_authorization(view) is None, path
        assert route_slug(view) is None, path


@pytest.mark.django_db
@DRF_URLS
def test_a_fixed_route_mounted_after_the_family_routes_resolves_without_a_query(
    parity,
):
    """The family converter refuses a fixed route's slug (a DRF type's,
    noted when its routes were built) before it reads the database, so
    DRF's types mounted after ``scrud_django.drf.urls`` cost no query (nor
    savepoint) to resolve."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        list_match = resolve(f"/api/{PARITY_SLUG}/")
        item_match = resolve(f"/api/{PARITY_SLUG}/1/")
    assert (list_match.url_name, item_match.url_name) == (
        f"{PARITY_SLUG}-list",
        f"{PARITY_SLUG}-detail",
    )
    assert queries.captured_queries == []


# --- refusals: fail closed as a code type does -----------------------------


def refusals(client, list_url, item):
    """The answers to every method on the type at `list_url` (its item
    `item`), asked by `client`, who may not."""
    return [
        ("list", client.get(list_url)),
        ("list head", client.head(list_url)),
        ("create", client.post(list_url, {"name": "x"}, format="json")),
        ("read", client.get(item)),
        ("read head", client.head(item)),
        ("replace", client.put(item, {"name": "x"}, format="json")),
        ("destroy", client.delete(item)),
    ]


@pytest.mark.django_db
@DRF_URLS
def test_a_requester_without_grants_is_refused_as_on_a_code_type(parity):
    """Fail closed: a user granted nothing on the type, and the anonymous
    requester, are refused every method of a family type's routes (403,
    401), as a code-declared DRF type's routes refuse them, alike."""
    from .steps import PlainClient

    writer = logged_in(THING, PARITY_URI)
    defined(writer)
    items = {}
    for slug in (SLUG, PARITY_SLUG):
        created = writer.post(f"/api/{slug}/", {"name": "first"}, format="json")
        assert created.status_code == 201, created.content
        items[slug] = created["Location"]
    for requester, status in ((logged_in(), 403), (PlainClient(), 401)):
        family_answers = refusals(requester, f"/api/{SLUG}/", items[SLUG])
        code_answers = refusals(requester, f"/api/{PARITY_SLUG}/", items[PARITY_SLUG])
        for (name, ours), (_, theirs) in zip(family_answers, code_answers, strict=True):
            assert ours.status_code == status, (name, ours.status_code, ours.content)
            assert answer(ours, SLUG, THING) == answer(
                theirs, PARITY_SLUG, PARITY_URI
            ), name
    # Nothing was written.
    assert writer.get(items[SLUG]).json() == {"name": "first"}


# --- widening a definition -------------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_widening_served_may_not_shadow_a_later_drf_view():
    """A definition DRF's (unversioned) API did not serve (``served`` names
    ``fa1`` alone) may take the slug of the plain view mounted after DRF's
    routes; widening its ``served`` to every API is refused (400, naming
    the route), and the plain view keeps its path."""
    client = logged_in()
    created = defined(client, slug="family-drf-plain", served={"fa1": "latest"})
    assert client.get("/api/family-drf-plain/").json() == {"plain": "list"}
    response = put(client, created["Location"], served={"*": "latest"})
    assert response.status_code == 400, response.content
    text = response.content.decode()
    assert "type-definition-invalid" in text and "/api/family-drf-plain/" in text, text
    assert client.get(created["Location"]).json()["served"] == {"fa1": "latest"}
    assert client.get("/api/family-drf-plain/").json() == {"plain": "list"}
    # A change of served that shadows nothing is accepted.
    response = put(
        client, created["Location"], served={"fa1": "latest", "fa2": "latest"}
    )
    assert response.status_code == 200, response.content
    assert client.get("/api/family-drf-plain/").json() == {"plain": "list"}


# --- the services catalog --------------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_the_services_catalog_lists_family_types_on_drf(parity):
    """DRF's ``services/`` lists a family type at its ``family-list`` route,
    beside the code types it lists, and its ETag is the served catalog's
    hash."""
    from scrud_django import services

    client = logged_in(THING)
    defined(client)
    response = client.get("/api/services/")
    assert response.status_code == 200, response.content
    catalog = response.json()
    family_list = reverse("family-list", kwargs={"type_slug": SLUG})
    assert catalog[THING] == f"http://testserver{family_list}", catalog
    assert catalog[THING] == f"http://testserver/api/{SLUG}/"
    assert catalog[PARITY_URI] == f"http://testserver/api/{PARITY_SLUG}/"
    assert response["ETag"].strip('"') == services.etag_of(catalog)
    assert client.get(catalog[THING]).status_code == 200


# --- ASGI ------------------------------------------------------------------


@pytest.mark.django_db
@DRF_URLS
def test_under_asgi_drf_paths_answer_as_without_families(parity, monkeypatch, caplog):
    """R11 on DRF's mount (follow-up ``family-asgi``): under ASGI the family
    converter's database read raises ``SynchronousOnlyOperation`` on the
    event loop, so it matches nothing. A defined family type's paths, which
    answer through the sync handler, are Django's 404 there, as an unknown
    path is; the plain view after DRF's routes, the foreign route and a
    code type's routes answer as without families; the converter logs a
    warning once per process."""
    import logging

    from asgiref.sync import async_to_sync
    from django.test import AsyncClient

    from scrud_django.core import families as core_families

    sync = logged_in(THING, PARITY_URI)
    defined(sync)
    created = sync.post(f"/api/{SLUG}/", {"name": "a"}, format="json")
    assert created.status_code == 201, created.content
    item = created["Location"].removeprefix("http://testserver")
    code = sync.post(f"/api/{PARITY_SLUG}/", {"name": "b"}, format="json")
    assert code.status_code == 201, code.content
    code_item = code["Location"].removeprefix("http://testserver")
    for path in (f"/api/{SLUG}/", item, f"/api/{PARITY_SLUG}/", code_item):
        assert sync.get(path).status_code == 200, path

    monkeypatch.setattr(core_families, "_event_loop_warned", False)
    client = AsyncClient(raise_request_exception=False)
    client.cookies = sync.cookies  # the same session: the same user
    with caplog.at_level(logging.WARNING, logger="scrud_django.urls"):
        family_list = async_to_sync(client.get)(f"/api/{SLUG}/")
        family_item = async_to_sync(client.get)(item)
        unknown = async_to_sync(client.get)("/api/no-such-drf-asgi/")
        later = async_to_sync(client.get)("/api/family-drf-plain/")
        foreign = async_to_sync(client.get)("/api/foreign/k2/")
        code_list = async_to_sync(client.get)(f"/api/{PARITY_SLUG}/")
        code_read = async_to_sync(client.get)(code_item)
    for response in (family_list, family_item, unknown):
        assert response.status_code == 404, (response, response.content)
    assert (later.status_code, later.json()) == (200, {"plain": "list"})
    assert (foreign.status_code, foreign.json()) == (200, {"plain": "k2"})
    assert code_list.status_code == 200, code_list.content
    assert [entry["href"] for entry in code_list.json()["content"]] == [
        code["Location"]
    ]
    assert (code_read.status_code, code_read.json()) == (200, {"name": "b"})
    warnings = [
        record
        for record in caplog.records
        if record.name == "scrud_django.urls" and "event loop" in record.getMessage()
    ]
    assert len(warnings) == 1, warnings
    assert warnings[0].levelno == logging.WARNING


# --- both front ends in one project ----------------------------------------


#: Each front end's mount in `tests.family_drf_and_ninja_urls`, and the
#: namespace its routes resolve in.
MIXED = {"/drf/": "", "/ninja/": "family-mixed"}


def _link_targets(response):
    return [link[1 : link.index(">")] for link in split_links(response.get("Link", ""))]


def _assert_within(mount, urls):
    """Every one of `urls` is under `mount` and resolves to a route of the
    front end mounted there."""
    base = f"http://testserver{mount}"
    for url in urls:
        assert url.startswith(base), (mount, url)
        match = resolve(url.removeprefix("http://testserver").split("?")[0])
        assert match.namespace == MIXED[mount], (mount, url, match.namespace)


@pytest.mark.django_db
@override_settings(ROOT_URLCONF="tests.family_drf_and_ninja_urls")
@pytest.mark.parametrize("mount", sorted(MIXED))
def test_each_front_end_links_within_itself(mount):
    """DRF (un-namespaced, at ``/drf/``, its HTTP Schema Resources too) and
    a ninja API (``family-mixed``, at ``/ninja/``) both serve a family
    type: what a request through one links to (the definition's and the
    created item's Location and Link, the list's hrefs and Link, the
    item's Link, an OPTIONS' HSR) is under that front end's mount alone,
    and resolves to its routes. ``override_settings`` (not the ``urls``
    mark) sends ``setting_changed``, so scrudful forgets the HSRs built
    here."""
    (other,) = set(MIXED) - {mount}
    client = logged_in(THING)
    definition = define(client, base=mount, type_uri=THING, slug=SLUG)
    created = client.post(f"{mount}{SLUG}/", {"name": "a"}, format="json")
    assert created.status_code == 201, created.content
    location = created["Location"]
    assert location.startswith(f"http://testserver{mount}{SLUG}/"), location
    listed = client.get(f"{mount}{SLUG}/")
    assert listed.status_code == 200, listed.content
    hrefs = [item["href"] for item in listed.json()["content"]]
    assert hrefs == [location]
    read = client.get(location)
    assert read.status_code == 200, read.content
    options = client.options(location)
    links = [
        target
        for response in (definition, created, listed, read, options)
        for target in _link_targets(response)
    ]
    assert links
    _assert_within(mount, [definition["Location"], location, *hrefs, *links])
    # The other front end serves the same item, and links under its own mount.
    key = location.rstrip("/").rsplit("/", 1)[1]
    there = client.get(f"{other}{SLUG}/{key}/")
    assert there.status_code == 200, there.content
    _assert_within(other, _link_targets(there))
