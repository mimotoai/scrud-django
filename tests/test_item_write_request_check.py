"""An item route's request check defers what it cannot decide (#60, spec
``2026-12-06-requester-grant-conditions-design``, "Left to the builder").

The request check of an item's GET, HEAD, PUT, PATCH or DELETE runs before
the lookup, where ``stored`` is ``null``: a grant conditioned on it (or on a
field a PUT's body does not carry) is undetermined there. It passes then, as
scoped-rbac passes a list's, because the checks that follow decide, each of
which must allow: the object check (which reads ``stored``), and for a PUT
the workflow and post-save checks. A create (a POST to the list) and a
list do not change. None of these tests grants anything in another
context to get past the request check (as `tests.test_object_checks`'s
``conditional_client`` must)."""

import json

import pytest
from django.db.models.signals import post_save
from django.test import Client, RequestFactory
from django.utils.http import quote_etag
from scoped_rbac import iris

from scrud_django.models import Resource
from scrud_django.registration import ResourceRegistration

from .fixtures import TYPE_URI_TODO_LIST, UI_TYPE_URIS, register_test_types, user_with
from .front_ends import api_url
from .rbac_defaults import TYPE_URI_LIST_PARTNER_PROFILES, TYPE_URI_PARTNER_PROFILES

PP = TYPE_URI_PARTNER_PROFILES
PP_LIST = TYPE_URI_LIST_PARTNER_PROFILES
TODO = TYPE_URI_TODO_LIST

OWNS = "stored.owner == requester.iri"


def cel(condition):
    """A grant's condition: the CEL expression `condition`."""
    return {"condition": condition}


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    return iris.user_iri(RequestFactory().get("/"), user)


def client_for(user):
    client = Client()
    client.force_login(user)
    return client


def profile(front_end, content):
    api_url(front_end, "partner-profiles-list")
    return ResourceRegistration.register(dict(content), "partner-profiles")


def todo_list_in(front_end, content):
    api_url(front_end, "todo-lists-list")
    return ResourceRegistration.register(dict(content), "todo-lists")


def detail(front_end, resource_or_pk, slug="partner-profiles"):
    pk = getattr(resource_or_pk, "pk", resource_or_pk)
    return api_url(front_end, f"{slug}-detail", args=[pk])


def put(client, front_end, resource, body, slug="partner-profiles"):
    return client.put(
        detail(front_end, resource, slug),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(resource.etag),
        HTTP_ACCEPT="application/json",
    )


def delete(client, front_end, resource):
    return client.delete(
        detail(front_end, resource),
        HTTP_IF_MATCH=quote_etag(resource.etag),
        HTTP_ACCEPT="application/json",
    )


def exchange(response):
    """`response`'s status, headers but ``Date``, and body: a hidden item's
    answer must be a missing one's, byte for byte."""
    headers = {k: v for k, v in response.items() if k.lower() != "date"}
    return response.status_code, headers, response.content


def owned_pair(front_end, me):
    """A profile `me` owns and one another user owns, both in "q"."""
    other = user_with()
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    theirs = profile(
        front_end, {"name": "theirs", "owner": iri_of(other), "rbac_context": "q"}
    )
    return mine, theirs


@pytest.mark.django_db
def test_a_stored_condition_decides_a_put(front_end):
    me = user_with(({"http.GET": [PP], "http.PUT": {PP: cel(OWNS)}}, "q"))
    mine, theirs = owned_pair(front_end, me)
    client = client_for(me)
    body = {
        "name": "mine",
        "owner": iri_of(me),
        "rbac_context": "q",
        "display_name": "x",
    }
    response = put(client, front_end, mine, body)
    assert response.status_code == 200, response.content
    assert Resource.objects.get(pk=mine.pk).content == body
    # Another's, which I may read: refused by its object check, not hidden.
    response = put(client, front_end, theirs, dict(theirs.content, display_name="x"))
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=theirs.pk).content == theirs.content


@pytest.mark.django_db
def test_the_post_save_check_is_final(front_end):
    # To-do lists require no field (a partner profile requires its name).
    me = user_with(({"http.GET": [TODO], "http.PUT": {TODO: cel('name == "ok"')}}, "q"))
    ok = todo_list_in(front_end, {"name": "ok", "title": "t", "rbac_context": "q"})
    client = client_for(me)
    saved = []

    def note(sender, instance, **kwargs):
        if instance.pk == ok.pk:
            saved.append(dict(instance.content))

    # The body omits ``name``: undetermined in the request check, allowed by
    # the object check (it reads the stored "ok"), and the row saved; then
    # the post-save check, which reads the saved content (no ``name``),
    # refuses it, and the save rolls back.
    body = {"title": "nameless", "rbac_context": "q"}
    post_save.connect(note, sender=Resource, weak=False)
    try:
        response = put(client, front_end, ok, body, slug="todo-lists")
    finally:
        post_save.disconnect(note, sender=Resource)
    assert response.status_code == 403, response.content
    assert saved == [body]
    assert Resource.objects.get(pk=ok.pk).content == ok.content
    # The same PUT naming "ok" passes every check.
    response = put(client, front_end, ok, dict(body, name="ok"), slug="todo-lists")
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_creates_do_not_defer(front_end):
    me = user_with(({"http.POST": {TODO: cel('name == "ok"')}}, "q"))
    client = client_for(me)
    url = api_url(front_end, "todo-lists-list")
    before = Resource.objects.count()
    # The body omits ``name``: undetermined in the request check, refused
    # there (a create defers nothing; the schema requires no field).
    response = client.post(
        url,
        json.dumps({"title": "nameless", "rbac_context": "q"}),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 403, response.content
    assert Resource.objects.count() == before
    response = client.post(
        url,
        json.dumps({"name": "ok", "title": "t", "rbac_context": "q"}),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 201, response.content


@pytest.mark.django_db
def test_a_get_conditioned_on_stored_alone(front_end):
    me = user_with(({"http.GET": {PP: cel(OWNS)}}, "q"))
    mine, theirs = owned_pair(front_end, me)
    client = client_for(me)
    response = client.get(detail(front_end, mine), HTTP_ACCEPT="application/json")
    assert response.status_code == 200, response.content
    assert response.json() == mine.content
    response = client.head(detail(front_end, mine), HTTP_ACCEPT="application/json")
    assert response.status_code == 200, response.content
    # Another's, which I may not read: hidden, answered as a missing item is.
    missing = theirs.pk + 1000
    for method in (client.get, client.head):
        hidden = method(detail(front_end, theirs), HTTP_ACCEPT="application/json")
        assert hidden.status_code == 404, (method, hidden.content)
        absent = method(detail(front_end, missing), HTTP_ACCEPT="application/json")
        assert exchange(hidden) == exchange(absent), method


@pytest.mark.django_db
def test_a_conditional_only_reader_reads_the_detail_route(front_end):
    """Follow-up ``conditional-only-detail-reads`` (resolved): a reader whose
    only ``http.GET`` of the type is conditional reads on the detail route
    what the list shows it."""
    me = user_with(
        ({"http.GET": [PP_LIST]}, "*"),
        ({"http.GET": {PP: cel('rbac_context != "x"')}}, "*"),
    )
    shown = profile(front_end, {"name": "shown", "rbac_context": "y"})
    hidden = profile(front_end, {"name": "hidden", "rbac_context": "x"})
    client = client_for(me)
    response = client.get(detail(front_end, shown), HTTP_ACCEPT="application/json")
    assert response.status_code == 200, response.content
    response = client.get(detail(front_end, hidden), HTTP_ACCEPT="application/json")
    assert response.status_code == 404, response.content


@pytest.mark.django_db
def test_a_delete_conditioned_on_stored_alone(front_end):
    me = user_with(({"http.GET": [PP], "http.DELETE": {PP: cel(OWNS)}}, "q"))
    mine, theirs = owned_pair(front_end, me)
    client = client_for(me)
    # Another's, which I may read: refused, not hidden.
    response = delete(client, front_end, theirs)
    assert response.status_code == 403, response.content
    assert Resource.objects.filter(pk=theirs.pk).exists()
    response = delete(client, front_end, mine)
    assert response.status_code == 204, response.content
    assert not Resource.objects.filter(pk=mine.pk).exists()


@pytest.mark.django_db
def test_a_refused_delete_of_what_i_may_not_read_is_hidden(front_end):
    me = user_with(({"http.DELETE": {PP: cel(OWNS)}}, "q"))
    mine, theirs = owned_pair(front_end, me)
    client = client_for(me)
    hidden = delete(client, front_end, theirs)
    assert hidden.status_code == 404, hidden.content
    assert Resource.objects.filter(pk=theirs.pk).exists()
    absent = client.delete(
        detail(front_end, theirs.pk + 1000),
        HTTP_IF_MATCH=quote_etag(theirs.etag),
        HTTP_ACCEPT="application/json",
    )
    assert exchange(hidden) == exchange(absent)
    response = delete(client, front_end, mine)
    assert response.status_code == 204, response.content


@pytest.mark.django_db
def test_allow_lists_what_the_owner_may_do(front_end):
    me = user_with(
        (
            {
                "http.GET": {PP: cel(OWNS)},
                "http.PUT": {PP: cel(OWNS)},
                "http.DELETE": {PP: cel(OWNS)},
            },
            "q",
        )
    )
    mine, theirs = owned_pair(front_end, me)
    client = client_for(me)
    response = client.options(detail(front_end, mine))
    assert response.status_code == 204, response.content
    allowed = {method.strip() for method in response["Allow"].split(",")}
    assert {"GET", "HEAD", "PUT", "DELETE", "OPTIONS"} <= allowed, allowed
    # Another's: hidden from the GET that loads it, as its GET is.
    assert client.options(detail(front_end, theirs)).status_code == 404


@pytest.mark.django_db
def test_an_operator_returning_undetermined_on_a_get_defers(front_end, settings):
    """Not only ``stored``: an item GET's request check passes any
    undetermined decision to the object check, which decides."""
    from django.test import override_settings

    def name_is_ok(resource, configuration):
        if resource is None:
            return None
        return resource.get("name") == "ok"

    me = user_with(({"http.GET": {PP: {"condition": {"operator": "name_is_ok"}}}}, "q"))
    ok = profile(front_end, {"name": "ok", "rbac_context": "q"})
    no = profile(front_end, {"name": "no", "rbac_context": "q"})
    client = client_for(me)
    with override_settings(
        SCOPED_RBAC=dict(settings.SCOPED_RBAC, OPERATORS={"name_is_ok": name_is_ok})
    ):
        response = client.get(detail(front_end, ok), HTTP_ACCEPT="application/json")
        assert response.status_code == 200, response.content
        response = client.get(detail(front_end, no), HTTP_ACCEPT="application/json")
        assert response.status_code == 404, response.content


@pytest.mark.drf
def test_drf_permission_class_is_still_trusted():
    """The scrud views' permission defers an item's undetermined request
    check, and the core still trusts it to ask the grants (`ViewLeaf`), as it
    trusts ``IsAuthorized``: it overrides neither ``has_context_permission``
    nor ``reads_each_context``."""
    from scoped_rbac.permissions import IsAuthorized

    from scrud_django.core.requirements import asks_grants, asks_grants_itself
    from scrud_django.drf.permissions import ItemRequestDefers
    from scrud_django.drf.requirements import ViewLeaf
    from scrud_django.drf.views import ResourceViewSet, ResourceViewSetGenericFilter

    assert issubclass(ItemRequestDefers, IsAuthorized)
    for name in ("has_context_permission", "has_object_permission", "contexts_for"):
        assert getattr(ItemRequestDefers, name) is getattr(IsAuthorized, name), name
    for viewset in (ResourceViewSet, ResourceViewSetGenericFilter):
        view = viewset()
        (permission,) = view.get_permissions()
        assert type(permission) is ItemRequestDefers, viewset
        leaf = ViewLeaf(permission, view)
        assert asks_grants([leaf]), viewset
        assert asks_grants_itself(leaf), viewset


@pytest.mark.django_db
def test_check_request_alone_does_not_defer(front_end):
    """The facade's `check_request` is strict: a hand-written route that
    asks it and then loads the row itself, without the object check, must
    not let an undetermined grant through. Only a caller whose object check
    follows defers (`checking_item_request`)."""
    from scoped_rbac import access

    from scrud_django.core.requirements import checking_item_request
    from scrud_django.core.resources import check_request
    from scrud_django.core.types import requirement_for
    from scrud_django.registration import get_resource_type_for

    me = user_with(({"http.GET": {PP: cel(OWNS)}, "http.DELETE": {PP: cel(OWNS)}}, "q"))
    profile(front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"})
    resource_type = get_resource_type_for("partner-profiles")
    requirement = requirement_for(resource_type, "partner-profiles")
    for method in ("get", "head", "delete"):
        request = getattr(RequestFactory(), method)("/")
        request.user = me
        with pytest.raises(access.AccessDenied):
            check_request(request, resource_type, requirement, list_route=False)
        with checking_item_request():
            check_request(request, resource_type, requirement, list_route=False)


class _Bypassing:
    """An adopter's ``retrieve`` and ``destroy`` that read and delete the row
    themselves, never asking ``get_object()`` (so no object check)."""

    def retrieve(self, request, slug):
        from rest_framework.response import Response

        return Response(Resource.objects.get(pk=slug).content)

    def destroy(self, request, slug):
        from rest_framework.response import Response

        Resource.objects.filter(pk=slug).delete()
        return Response(status=204)


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "head", "delete"])
def test_a_deferral_no_object_check_settles_is_refused(method):
    """`ItemRequestDefers` defers an item's undetermined request check to
    the object check: a view that answers without one (an override not
    calling ``get_object()``) is refused (``ImproperlyConfigured``, a 500),
    and what it wrote is rolled back, rather than answering what the grants
    never allowed."""
    from django.core.exceptions import ImproperlyConfigured
    from rest_framework.test import APIRequestFactory, force_authenticate

    from scrud_django.drf.views import ResourceViewSet

    bypassing = type("Bypassing", (_Bypassing, ResourceViewSet), {})
    grants = {f"http.{'GET' if method == 'head' else method.upper()}": {PP: cel(OWNS)}}
    me = user_with((grants, "q"))
    other = user_with()
    theirs = profile(
        "drf", {"name": "secret", "owner": iri_of(other), "rbac_context": "q"}
    )
    request = getattr(APIRequestFactory(), method)(
        f"/partner-profiles/{theirs.pk}/", HTTP_ACCEPT="application/json"
    )
    force_authenticate(request, user=me)
    action = {"get": "retrieve", "head": "retrieve", "delete": "destroy"}[method]
    view = bypassing.as_view(
        {method: action, **({"get": action} if method == "head" else {})},
        resource_type_name="partner-profiles",
    )
    with pytest.raises(ImproperlyConfigured, match="object check"):
        view(request, slug=str(theirs.pk))
    assert Resource.objects.get(pk=theirs.pk).content == theirs.content


@pytest.mark.drf
@pytest.mark.django_db
def test_a_decided_request_check_owes_no_object_check():
    """Only a deferred decision is owed an object check: a grant the request
    check decides (allowed outright) lets such an override answer, as
    before."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    from scrud_django.drf.views import ResourceViewSet

    bypassing = type("Bypassing", (_Bypassing, ResourceViewSet), {})
    me = user_with(({"http.GET": [PP]}, "q"))
    item = profile("drf", {"name": "open", "rbac_context": "q"})
    request = APIRequestFactory().get(
        f"/partner-profiles/{item.pk}/", HTTP_ACCEPT="application/json"
    )
    force_authenticate(request, user=me)
    view = bypassing.as_view({"get": "retrieve"}, resource_type_name="partner-profiles")
    response = view(request, slug=str(item.pk))
    assert response.status_code == 200
    assert response.data == item.content


# The UI's item pages ask the same request check.


@pytest.fixture
def ui_urlconf(settings):
    from .ui import UI_URLCONF

    settings.ROOT_URLCONF = UI_URLCONF


def todo_list(owner_iri):
    register_test_types()
    return ResourceRegistration.register(
        {"title": "Mine", "owner": owner_iri, "rbac_context": "project-a", "items": []},
        "todo-lists",
    )


@pytest.mark.django_db
def test_the_ui_item_page_defers(ui_urlconf):
    from django.urls import reverse

    from .ui import ui_url

    me = user_with(
        ({"http.GET": [*UI_TYPE_URIS]}, ""),
        (
            {
                "http.GET": {TYPE_URI_TODO_LIST: cel(OWNS)},
                "http.DELETE": {TYPE_URI_TODO_LIST: cel(OWNS)},
            },
            "project-a",
        ),
    )
    other = user_with()
    mine = todo_list(iri_of(me))
    theirs = todo_list(iri_of(other))

    def page(resource):
        return ui_url(reverse("todo-lists-detail", args=[resource.pk]))

    client = client_for(me)
    response = client.get(page(mine), HTTP_ACCEPT="text/html")
    assert response.status_code == 200, response.content
    assert "Mine" in response.content.decode()
    response = client.get(page(theirs), HTTP_ACCEPT="text/html")
    assert response.status_code == 404, response.content
    response = client.delete(
        page(theirs), HTTP_IF_MATCH=quote_etag(theirs.etag), HTTP_ACCEPT="text/html"
    )
    assert response.status_code == 404, response.content
    assert Resource.objects.filter(pk=theirs.pk).exists()
    response = client.delete(
        page(mine), HTTP_IF_MATCH=quote_etag(mine.etag), HTTP_ACCEPT="text/html"
    )
    assert response.status_code == 204, response.content
    assert not Resource.objects.filter(pk=mine.pk).exists()
