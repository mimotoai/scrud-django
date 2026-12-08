"""Grant conditions read the operation's facts (#60, spec Part 2 §1):
``requester``, ``action``, ``stored``, ``proposed``, ``prior_states`` and
``transition``, through scoped-rbac's ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook
(`scrud_django.core.facts.request_fields`), on both front ends.

The facts describe the operation, not the check: in every check of one
write, the post-save check included, ``stored`` is the content before the
write and ``proposed`` what it writes. A body cannot set one."""

import json

import pytest
from django.conf import settings
from django.core import checks
from django.test import Client, RequestFactory, override_settings
from django.utils.http import quote_etag
from scoped_rbac import access, iris
from scoped_rbac.policy import Permission, RequestResource

from scrud_django import collection_type_uri_for
from scrud_django.core import facts
from scrud_django.models import Resource
from scrud_django.registration import ResourceRegistration

from .fixtures import ui_alice_login, user_with  # noqa: F401 (a fixture)
from .front_ends import api_url
from .rbac_defaults import TYPE_URI_LIST_PARTNER_PROFILES, TYPE_URI_PARTNER_PROFILES

PP = TYPE_URI_PARTNER_PROFILES
PP_LIST = TYPE_URI_LIST_PARTNER_PROFILES

OWNS = "stored.owner == requester.iri"

# A GET's or a DELETE's request check, asked before the lookup, reads no
# ``stored``: a grant conditioned on it alone cannot be decided there, and
# scoped-rbac refuses it, as it refuses one conditioned on the content
# (`tests.test_object_checks.conditional_client`). The same permission,
# unconditional in a context holding no resource, passes that check and
# reaches none of them: the object checks decide.
ELSEWHERE = "o"
# Task 2's form of an owner's PUT (ledger ruling T2): an item PUT's request
# check runs before the lookup, where ``stored`` is null, so the plain form
# needs Task 3's deferral. This one is decided in every check.
OWNS_OR_UNLOOKED = "stored == null || stored.owner == requester.iri"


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


def detail(front_end, resource):
    return api_url(front_end, "partner-profiles-detail", args=[resource.pk])


def put(client, front_end, resource, body):
    return client.put(
        detail(front_end, resource),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(resource.etag),
        HTTP_ACCEPT="application/json",
    )


def listed_names(client, front_end):
    response = client.get(api_url(front_end, "partner-profiles-list"))
    assert response.status_code == 200, response.content
    return {entry["content"]["name"] for entry in response.json()["content"]}


@pytest.mark.django_db
def test_get_reads_requester_and_stored(front_end):
    other = user_with()
    condition = f'{OWNS} && action == "http.GET"'
    me = user_with(
        ({"http.GET": [PP_LIST]}, "q"),
        ({"http.GET": {PP: cel(condition)}}, "q"),
        ({"http.GET": [PP]}, ELSEWHERE),
    )
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    theirs = profile(
        front_end, {"name": "theirs", "owner": iri_of(other), "rbac_context": "q"}
    )
    client = client_for(me)
    response = client.get(detail(front_end, mine))
    assert response.status_code == 200, response.content
    assert response.json() == mine.content
    assert client.get(detail(front_end, theirs)).status_code == 404
    assert listed_names(client, front_end) == {"mine"}


@pytest.mark.django_db
def test_put_hands_over_ownership(front_end):
    other = user_with()
    me = user_with(
        ({"http.GET": [PP], "http.PUT": {PP: cel(OWNS_OR_UNLOOKED)}}, "q"),
    )
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    body = {"name": "mine", "owner": iri_of(other), "rbac_context": "q"}
    client = client_for(me)
    response = put(client, front_end, mine, body)
    # The post-save check reads the saved content's owner (the other user)
    # nowhere: its ``stored`` is the content before the write, still mine.
    assert response.status_code == 200, response.content
    handed = Resource.objects.get(pk=mine.pk)
    assert handed.content == body
    # Handed over: my next PUT reads the stored owner, the other user's.
    response = put(client, front_end, handed, dict(body, display_name="again"))
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=mine.pk).content == body


@pytest.mark.django_db
def test_put_hands_over_ownership_plain(front_end):
    """`test_put_hands_over_ownership` with the plain condition: an item
    PUT's request check, where ``stored`` is null, defers it to the checks
    that follow (`tests.test_item_write_request_check`)."""
    other = user_with()
    me = user_with(({"http.GET": [PP], "http.PUT": {PP: cel(OWNS)}}, "q"))
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    body = {"name": "mine", "owner": iri_of(other), "rbac_context": "q"}
    client = client_for(me)
    response = put(client, front_end, mine, body)
    # Every check of the PUT, the post-save check included, reads the stored
    # owner (mine), not the saved one (the other user's).
    assert response.status_code == 200, response.content
    handed = Resource.objects.get(pk=mine.pk)
    assert handed.content == body
    response = put(client, front_end, handed, dict(body, display_name="again"))
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=mine.pk).content == body


@pytest.mark.django_db
def test_put_reads_proposed(front_end):
    me = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {PP: cel('proposed.display_name != "forbidden"')},
            },
            "q",
        ),
    )
    item = profile(front_end, {"name": "p", "display_name": "old", "rbac_context": "q"})
    client = client_for(me)
    forbidden = {"name": "p", "display_name": "forbidden", "rbac_context": "q"}
    response = put(client, front_end, item, forbidden)
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=item.pk).content == item.content
    fine = dict(forbidden, display_name="fine")
    response = put(client, front_end, item, fine)
    assert response.status_code == 200, response.content
    assert Resource.objects.get(pk=item.pk).content == fine


@pytest.mark.django_db
def test_delete_reads_stored(front_end):
    other = user_with()
    me = user_with(
        ({"http.GET": [PP], "http.DELETE": {PP: cel(OWNS)}}, "q"),
        ({"http.DELETE": [PP]}, ELSEWHERE),
    )
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    theirs = profile(
        front_end, {"name": "theirs", "owner": iri_of(other), "rbac_context": "q"}
    )
    client = client_for(me)
    response = client.delete(
        detail(front_end, theirs), HTTP_IF_MATCH=quote_etag(theirs.etag)
    )
    # Readable (the GET grant): refused, not hidden.
    assert response.status_code == 403, response.content
    assert Resource.objects.filter(pk=theirs.pk).exists()
    response = client.delete(
        detail(front_end, mine), HTTP_IF_MATCH=quote_etag(mine.etag)
    )
    assert response.status_code == 204, response.content
    assert not Resource.objects.filter(pk=mine.pk).exists()


@pytest.mark.django_db
def test_a_body_cannot_set_a_fact(front_end):
    other = user_with()
    condition = (
        f"({OWNS_OR_UNLOOKED}) && proposed.display_name != \"forbidden\""
        ' && action == "http.PUT" && transition == null && prior_states == []'
    )
    me = user_with(
        (
            {
                "http.GET": {PP: cel(f'{OWNS} && action == "http.GET"')},
                "http.PUT": {PP: cel(condition)},
            },
            "q",
        ),
        ({"http.GET": [PP_LIST]}, "q"),
        ({"http.GET": [PP]}, ELSEWHERE),
    )
    forged = {
        "stored": {"owner": iri_of(me), "rbac_context": "q"},
        "requester": {"iri": iri_of(other)},
        "proposed": {"display_name": "fine"},
        "prior_states": ["forged"],
        "transition": "forged",
        "action": "forged",
    }
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    # Stored with the facts' names among its fields: they are shadowed.
    theirs = profile(
        front_end,
        {
            "name": "theirs",
            "owner": iri_of(other),
            "rbac_context": "q",
            **{k: v for k, v in forged.items() if k != "proposed"},
        },
    )
    client = client_for(me)
    assert client.get(detail(front_end, theirs)).status_code == 404
    assert listed_names(client, front_end) == {"mine"}
    # Another's resource, with a body naming me as the stored owner and as
    # the requester: hidden, whatever the body says.
    body = {
        "name": "theirs",
        "owner": iri_of(me),
        "rbac_context": "q",
        **forged,
        "display_name": "fine",
    }
    response = put(client, front_end, theirs, body)
    assert response.status_code == 404, response.content
    assert Resource.objects.get(pk=theirs.pk).content == theirs.content
    # My own, with a forbidden display name and a body proposing another.
    body = {
        "name": "mine",
        "owner": iri_of(me),
        "rbac_context": "q",
        **forged,
        "display_name": "forbidden",
    }
    response = put(client, front_end, mine, body)
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=mine.pk).content == mine.content
    # The same with an allowed display name: the forged transition,
    # prior_states and action change nothing either.
    body["display_name"] = "fine"
    response = put(client, front_end, mine, body)
    assert response.status_code == 200, response.content
    assert Resource.objects.get(pk=mine.pk).content == body


@pytest.mark.django_db
def test_moving_out_of_a_context_reads_it_there(front_end):
    condition = f'stored.rbac_context == "a" && {OWNS}'
    grants = (
        ({"http.GET": [PP], "http.PUT": {PP: cel(condition)}}, "a"),
        ({"http.PUT": [PP]}, "b"),
    )
    owner, other = user_with(*grants), user_with(*grants)
    first = profile(
        front_end, {"name": "1", "owner": iri_of(owner), "rbac_context": "a"}
    )
    second = profile(
        front_end, {"name": "2", "owner": iri_of(owner), "rbac_context": "a"}
    )
    moved = {"name": "1", "owner": iri_of(owner), "rbac_context": "b"}
    response = put(client_for(owner), front_end, first, moved)
    assert response.status_code == 200, response.content
    assert Resource.objects.get(pk=first.pk).content == moved
    response = put(client_for(other), front_end, second, dict(moved, name="2"))
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=second.pk).content == second.content


@pytest.mark.django_db
def test_each_context_of_a_multi_context_resource(front_end):
    reader = user_with(
        ({"http.GET": {PP: cel('stored.rbac_context == "b"')}}, "b"),
        ({"http.GET": [PP]}, ELSEWHERE),
    )
    both = profile(front_end, {"name": "both", "rbac_context": ["a", "b"]})
    only_a = profile(front_end, {"name": "a", "rbac_context": ["a", "c"]})
    client = client_for(reader)
    response = client.get(detail(front_end, both))
    assert response.status_code == 200, response.content
    assert client.get(detail(front_end, only_a)).status_code == 404


TODO = "tests://ToDo"
TODO_LIST_OF = collection_type_uri_for(TODO)
A_TODO = {
    "title": "Buy milk",
    "priority": "medium",
    "assignee": "http://somewhere.example/someone",
    "rbac_context": "q",
}


@pytest.mark.django_db
def test_prior_states_name_the_states_stored_is_in(front_end):
    """``prior_states``: the states of the context's workflow policy (the
    settings default for ToDo) the stored content is in."""
    reader = user_with(
        ({"http.GET": {TODO: cel('prior_states == ["done"]')}}, "q"),
        ({"http.GET": [TODO]}, ELSEWHERE),
    )
    api_url(front_end, "todos-list")
    done = ResourceRegistration.register(dict(A_TODO, status="done"), "todos")
    open_ = ResourceRegistration.register(dict(A_TODO, status="not started"), "todos")
    client = client_for(reader)
    url = api_url(front_end, "todos-detail", args=[done.pk])
    assert client.get(url).status_code == 200
    url = api_url(front_end, "todos-detail", args=[open_.pk])
    assert client.get(url).status_code == 404


@pytest.mark.django_db
def test_prior_states_are_computed_only_for_a_policy_reading_them(
    front_end, monkeypatch
):
    """An allowed request does not pay for ``prior_states`` (a workflow
    policy lookup) unless its requester's grants mention it."""
    from scrud_django import workflow

    looked_up = []
    lookup = workflow.workflow_policy_for

    def counting(resource_type, context):
        looked_up.append((resource_type, context))
        return lookup(resource_type, context)

    monkeypatch.setattr(workflow, "workflow_policy_for", counting)
    api_url(front_end, "todos-list")
    todo = ResourceRegistration.register(dict(A_TODO, status="done"), "todos")
    url = api_url(front_end, "todos-detail", args=[todo.pk])
    plain = user_with(
        ({"http.GET": {TODO: cel('stored.status == "done"')}}, "q"),
        ({"http.GET": [TODO]}, ELSEWHERE),
    )
    assert client_for(plain).get(url).status_code == 200
    assert looked_up == []
    reading = user_with(
        ({"http.GET": {TODO: cel('"done" in prior_states')}}, "q"),
        ({"http.GET": [TODO]}, ELSEWHERE),
    )
    assert client_for(reading).get(url).status_code == 200
    assert (TODO, "q") in looked_up


@pytest.fixture
def seen_records(settings):
    """The write facts recorded on the request each time the hook is
    called (`facts.recorded_write`), the hook being scrud's."""
    seen = []

    def spying(request, **kwargs):
        seen.append(facts.recorded_write(request))
        return facts.request_fields(request, **kwargs)

    spying.extends = True
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": spying}
    return seen


@pytest.mark.django_db
def test_facts_are_cleared_after_a_write(front_end, seen_records):
    me = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {PP: cel('proposed.display_name != "forbidden"')},
            },
            "q",
        ),
    )
    item = profile(front_end, {"name": "p", "rbac_context": "q"})
    body = {"name": "p", "display_name": "fine", "rbac_context": "q"}
    response = put(client_for(me), front_end, item, body)
    assert response.status_code == 200, response.content
    # Recorded while the write was checked, cleared once it ended.
    assert any(seen is not None and seen.proposed == body for seen in seen_records), (
        seen_records
    )
    assert facts.recorded_write(response.wsgi_request) is None


@pytest.mark.django_db
def test_facts_are_cleared_after_a_write_refused_after_its_save(
    front_end, seen_records
):
    """Stored in "p" and "q", written to "q" alone: the request check reads
    the body in "q" before the lookup (``stored`` is null there), the object
    check any one stored context ("p", unconditional), and the post-save
    check every context of the saved resource, "q", where ``stored`` is the
    content before the write, stored there too: refused."""
    writer = user_with(
        ({"http.GET": [PP], "http.PUT": [PP]}, "p"),
        ({"http.PUT": {PP: cel("stored == null")}}, "q"),
    )
    item = profile(front_end, {"name": "p", "rbac_context": ["p", "q"]})
    body = {"name": "p", "display_name": "moved", "rbac_context": "q"}
    response = put(client_for(writer), front_end, item, body)
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=item.pk).content == item.content
    # The post-save check read the write's facts.
    assert any(
        seen is not None and seen.proposed == body and seen.stored == item.content
        for seen in seen_records
    ), seen_records
    assert facts.recorded_write(response.wsgi_request) is None


def hook_extending_scruds(request, **kwargs):
    return {**facts.request_fields(request, **kwargs), "tenant": None}


hook_extending_scruds.extends = True


def hook_of_its_own(request, **kwargs):
    return {"requester": None}


def without_request_fields(request_fields=None):
    """``SCOPED_RBAC`` as the tests' settings have it, without
    ``REQUEST_FIELDS``, or with `request_fields` as it."""
    rbac = {k: v for k, v in settings.SCOPED_RBAC.items() if k != "REQUEST_FIELDS"}
    if request_fields is not None:
        rbac["REQUEST_FIELDS"] = request_fields
    return override_settings(SCOPED_RBAC=rbac)


def hook_messages_of(request_fields):
    """The system-check messages about `request_fields` as the hook."""
    with without_request_fields(request_fields):
        return [
            m
            for m in checks.run_checks()
            if m.id in ("scrud_django.E020", "scrud_django.W014")
        ]


@pytest.mark.django_db
def test_an_unconfigured_hook_is_scruds():
    """Without ``SCOPED_RBAC["REQUEST_FIELDS"]`` scoped-rbac resolves the
    hook to scrud's (installed when the app is ready): every install gets
    the facts (spec Part 2 §1, "to every condition"), and nothing is
    reported."""
    from scoped_rbac.conf import request_fields_hook

    with without_request_fields():
        assert request_fields_hook() is facts.request_fields
    assert hook_messages_of(None) == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hook",
    [
        hook_of_its_own,
        "tests.test_request_facts.hook_of_its_own",
        "scoped_rbac.access.default_request_fields",
    ],
)
def test_a_hook_not_extending_scruds_is_an_error(hook):
    """A configured hook that is neither scrud's nor marked as extending it
    is an Error (``scrud_django.E020``): conditions would read none of the
    facts, and a body's field named like one would be read in its place."""
    found = hook_messages_of(hook)
    assert len(found) == 1, found
    assert found[0].id == "scrud_django.E020"
    assert isinstance(found[0], checks.Error)
    assert found[0].level == checks.ERROR


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hook",
    [
        "scrud_django.core.facts.request_fields",
        facts.request_fields,
        hook_extending_scruds,
        "tests.test_request_facts.hook_extending_scruds",
    ],
)
def test_scruds_hook_or_one_extending_it_passes_the_check(hook):
    """scrud's hook, or one that declares ``extends = True`` (trusted to
    call scrud's), passes."""
    assert hook_messages_of(hook) == []


@pytest.mark.django_db
def test_without_the_setting_a_post_body_cannot_set_proposed(front_end):
    """With ``SCOPED_RBAC["REQUEST_FIELDS"]`` unset, a plain CEL condition
    on a POST still reads the facts (scrud's hook, installed by default):
    ``proposed`` is what the POST writes, never a body field named
    ``proposed``."""
    other = user_with()
    me = user_with(
        (
            {
                "http.GET": [PP, PP_LIST],
                "http.POST": {PP: cel("proposed.owner == requester.iri")},
            },
            "q",
        )
    )
    client = client_for(me)
    url = api_url(front_end, "partner-profiles-list")
    with without_request_fields():
        forged = client.post(
            url,
            json.dumps(
                {
                    "name": "forged",
                    "owner": iri_of(other),
                    "rbac_context": "q",
                    "proposed": {"owner": iri_of(me)},
                }
            ),
            content_type="application/json",
        )
        mine = client.post(
            url,
            json.dumps({"name": "mine", "owner": iri_of(me), "rbac_context": "q"}),
            content_type="application/json",
        )
    assert forged.status_code == 403, forged.content
    assert mine.status_code == 201, mine.content
    assert not Resource.objects.filter(content__name="forged").exists()
    assert Resource.objects.filter(content__name="mine").exists()


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_own_model_reads_facts():
    from tests.workflow_defaults import ARTICLE

    from .models import Article

    condition = "stored == null || stored.title == requester.iri"
    grants = {
        "http.GET": [ARTICLE, f"{ARTICLE}/list"],
        "http.PUT": {ARTICLE: cel(condition)},
    }
    owner, other = user_with((grants, "a")), user_with((grants, "a"))
    from scrud_django.core import transitions

    with transitions.checked_save(Article):
        article = Article.objects.create(
            title=iri_of(owner), state="draft", rbac_context="a"
        )
    url = f"/api/articles/{article.pk}/"
    body = {"title": "renamed", "state": "draft", "rbac_context": "a"}
    response = client_for(other).put(url, body, content_type="application/json")
    assert response.status_code == 403, response.content
    assert Article.objects.get(pk=article.pk).title == iri_of(owner)
    response = client_for(owner).put(url, body, content_type="application/json")
    assert response.status_code == 200, response.content
    assert Article.objects.get(pk=article.pk).title == "renamed"


@pytest.mark.django_db
def test_a_record_reaches_only_its_own_writes_checks(front_end, settings):
    """A write's record applies to the checks of that write alone: those its
    own checks make (`facts.the_writes_checks`) of its action, type and
    item. During a request with a body, any other check reads null facts
    (fail closed: its resource may be the body), unless it is marked a
    check of a stored resource (`facts.reading_stored`), which reads it as
    a read does: ``stored`` its content, ``proposed`` null."""
    other = {"name": "another", "rbac_context": "q"}
    seen = {}

    def fields_of(request, permission, resource):
        return facts.request_fields(
            request, permission=permission, context="q", resource=resource
        )

    def spying(request, *, permission, context, resource):
        record = facts.recorded_write(request)
        if record is not None and record.stored is not None and not seen:
            another_row = Resource.objects.exclude(pk=record.pk).first()
            assert another_row is not None
            same = Permission("http.PUT", PP)
            seen["another type"] = fields_of(
                request, Permission("http.PUT", TODO), other
            )
            seen["another item"] = fields_of(
                request, same, RequestResource(another_row, other)
            )
            with facts.reading_stored(request):
                seen["marked stored"] = fields_of(request, same, other)
            seen["its own"] = fields_of(request, same, other)
        return facts.request_fields(
            request, permission=permission, context=context, resource=resource
        )

    spying.extends = True
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": spying}
    me = user_with(({"http.GET": [PP], "http.PUT": {PP: cel(OWNS_OR_UNLOOKED)}}, "q"))
    profile(front_end, {"name": "theirs", "owner": "someone", "rbac_context": "q"})
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    body = dict(mine.content, display_name="changed")
    response = put(client_for(me), front_end, mine, body)
    assert response.status_code == 200, response.content
    assert set(seen) == {"another type", "another item", "marked stored", "its own"}
    for name in ("another type", "another item"):
        assert seen[name]["stored"] is None, name
        assert seen[name]["proposed"] is None, name
    assert seen["marked stored"]["stored"] == other
    assert seen["marked stored"]["proposed"] is None
    assert seen["its own"]["stored"] == mine.content
    assert seen["its own"]["proposed"] == body


@pytest.mark.django_db
def test_an_after_write_hooks_check_of_a_sibling_reads_no_facts(front_end):
    """A check an app's ``after_write`` hook makes, of another item of the
    written type with the write's action, is none of the write's: it reads
    null facts (its request carries a body), never the writer's."""
    from .test_workflow_decisions import todo_hooks

    seen = []
    sibling = dict(A_TODO, title="sibling")

    def check_sibling(request, resource_type, saved, **kwargs):
        seen.append(
            facts.request_fields(
                request,
                permission=Permission("http.PUT", TODO),
                context="q",
                resource=sibling,
            )
        )

    api_url(front_end, "todos-list")
    mine = ResourceRegistration.register(
        dict(A_TODO, title="mine", status="not started"), "todos"
    )
    writer = user_with(({"http.GET": [TODO], "http.PUT": [TODO]}, "q"))
    with todo_hooks(after_write=check_sibling):
        response = client_for(writer).put(
            api_url(front_end, "todos-detail", args=[mine.pk]),
            json.dumps(dict(mine.content, priority="high")),
            content_type="application/json",
            HTTP_IF_MATCH=quote_etag(mine.etag),
        )
    assert response.status_code == 200, response.content
    (fields,) = seen
    assert fields["stored"] is None
    assert fields["proposed"] is None


@pytest.mark.django_db
def test_a_nested_write_inside_a_marked_block_keeps_its_own_record(front_end, rf):
    """A mark is bound to its request's record: a write made inside another
    request's marked block (here, a request handled in it) reads its own
    record, not the outer request's mark."""
    outer = rf.put("/")
    me = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {
                    PP: cel(OWNS_OR_UNLOOKED + ' && proposed.display_name == "changed"')
                },
            },
            "q",
        )
    )
    mine = profile(
        front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"}
    )
    body = dict(mine.content, display_name="changed")
    with facts.reading_stored(outer):
        response = put(client_for(me), front_end, mine, body)
    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_a_branch_prefix_check_never_reads_the_body_as_stored(ui_alice_login):
    """Publishing a branch at a prefix needs PUT on UI branches in ""
    (`check_publisher`), asked of the POST's body: a check that is none of
    the write's, which reads null facts. A grant conditioned on ``stored``
    cannot be met by the body naming it."""
    from django.urls import reverse

    from scrud_django.ui.branches import UI_BRANCH_TYPE_URI

    from .test_ui_http import grant

    grant(
        ui_alice_login,
        {"http.PUT": {UI_BRANCH_TYPE_URI: cel('stored.name == "shop"')}},
        "",
    )
    response = client_for(ui_alice_login).post(
        reverse("ui-branches-list"),
        json.dumps(
            {
                "name": "shop",
                "rbac_context": "alice",
                "parent": None,
                "prefix": "/shop-x/",
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 403, response.content
    assert not Resource.objects.filter(content__name="shop").exists()


@pytest.mark.django_db
def test_facts_name_no_context_as_given(rf):
    """Ledger ruling R1: a check of the write (`facts.the_writes_checks`)
    naming no context (``SOME_CONTEXT``, or a placeholder for a value that
    is not a ``str``) reads ``stored`` and ``proposed`` as recorded, and no
    ``prior_states``."""
    from scoped_rbac.rbac_contexts import SOME_CONTEXT

    user = user_with(({"http.PUT": {TODO: cel('"done" in prior_states')}}, "q"))
    request = rf.put("/")
    request.user = user
    stored = dict(A_TODO, status="done")
    proposed = dict(A_TODO, status="done", rbac_context=["q", "r"])
    facts.record_write(request, proposed=proposed, stored=stored)
    permission = Permission("http.PUT", TODO)
    with facts.the_writes_checks(request):
        for context in (SOME_CONTEXT, access.context_name(5)):
            fields = facts.request_fields(
                request, permission=permission, context=context, resource=proposed
            )
            assert fields["stored"] == stored
            assert fields["proposed"] == proposed
            assert fields["prior_states"] == []
        # Named, the same record is read in the context, with its states.
        fields = facts.request_fields(
            request, permission=permission, context="q", resource=proposed
        )
        assert fields["stored"] == stored
        assert fields["proposed"] == dict(proposed, rbac_context="q")
        assert fields["prior_states"] == ["done"]


@pytest.mark.django_db
def test_a_workflow_policy_is_looked_up_once_per_context_of_a_request(
    front_end, monkeypatch
):
    """``prior_states`` reads the context's workflow policy once in a
    request, however many rows a list checks there."""
    from scrud_django import workflow

    looked_up = []
    lookup = workflow.workflow_policy_for

    def counting(resource_type, context):
        looked_up.append((resource_type, context))
        return lookup(resource_type, context)

    monkeypatch.setattr(workflow, "workflow_policy_for", counting)
    api_url(front_end, "todos-list")
    for title in ("a", "b", "c", "d"):
        ResourceRegistration.register(dict(A_TODO, title=title, status="done"), "todos")
    reader = user_with(
        ({"http.GET": {TODO: cel('"done" in prior_states')}}, "q"),
        ({"http.GET": [TODO_LIST_OF]}, "q"),
    )
    response = client_for(reader).get(api_url(front_end, "todos-list"))
    assert response.status_code == 200, response.content
    assert len(response.json()["content"]) == 4
    assert looked_up.count((TODO, "q")) == 1, looked_up


@pytest.mark.django_db
def test_the_ui_answer_to_a_put_offers_the_form_its_page_offers(settings):
    """The page answering a successful UI PUT decides what it offers on the
    resource as written, read as a GET of the page reads it: not on the
    write's facts, nor as a write scrud does not record."""
    from .fixtures import TYPE_URI_TODO_LIST, UI_TYPE_URIS, register_test_types
    from .ui import UI_URLCONF, ui_url

    settings.ROOT_URLCONF = UI_URLCONF
    register_test_types()
    condition = "(stored == null && proposed != null) || " + OWNS
    owner = user_with(
        (
            {
                "http.GET": [
                    TYPE_URI_TODO_LIST,
                    collection_type_uri_for(TYPE_URI_TODO_LIST),
                    *UI_TYPE_URIS,
                ],
                "http.PUT": {TYPE_URI_TODO_LIST: cel(condition)},
            },
            "project-a",
        )
    )
    stored = ResourceRegistration.register(
        {
            "title": "Groceries",
            "rbac_context": "project-a",
            "owner": iri_of(owner),
            "items": [],
        },
        "todo-lists",
    )
    from django.urls import reverse

    url = ui_url(reverse("todo-lists-detail", args=[stored.pk]))
    client = client_for(owner)
    response = client.get(url, HTTP_HX_REQUEST="true")
    assert response.status_code == 200, response.content
    assert "hx-put" in response.content.decode()
    response = client.put(
        url,
        json.dumps({**stored.content, "title": "Renamed"}),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200, response.content
    output = response.content.decode()
    assert "Renamed" in output
    assert "hx-put" in output


@pytest.mark.django_db
def test_a_conditional_create_reads_its_lists_rows_as_stored(front_end):
    """A GET check is of a stored resource, whatever the request: during a
    POST, the list a conditional create (``If-Match``) compares reads each
    row as stored, as the list's GET did, so both front ends create."""
    me = user_with(
        ({"http.GET": [PP_LIST], "http.POST": [PP]}, "q"),
        ({"http.GET": {PP: cel(OWNS)}}, "q"),
    )
    profile(front_end, {"name": "mine", "owner": iri_of(me), "rbac_context": "q"})
    client = client_for(me)
    url = api_url(front_end, "partner-profiles-list")
    listed = client.get(url)
    assert listed.status_code == 200, listed.content
    assert [entry["content"]["name"] for entry in listed.json()["content"]] == ["mine"]
    response = client.post(
        url,
        json.dumps({"name": "new", "owner": iri_of(me), "rbac_context": "q"}),
        content_type="application/json",
        HTTP_IF_MATCH=listed["ETag"],
    )
    assert response.status_code == 201, response.content


@pytest.mark.django_db
def test_stored_is_unknown_in_an_item_request_check_before_the_lookup(rf):
    """In an item route's deferring request check (`facts.before_the_lookup`)
    ``stored`` and ``prior_states`` are `facts.UNKNOWN`: a condition reading
    either is undetermined (deferred), not decided by a ``null`` ``stored``
    or ``[]``; one that does not read them decides as usual. The other facts
    are as without the mark, and a body still sets none."""
    from scoped_rbac.cel import compile_expression, evaluate

    user = user_with(({"http.PUT": {TODO: cel('"done" in prior_states')}}, "q"))
    request = rf.put("/")
    request.user = user
    body = dict(A_TODO, stored={"forged": True}, prior_states=["done"])
    facts.record_write(request, proposed=body)
    permission = Permission("http.PUT", TODO)
    with facts.the_writes_checks(request):
        outside = facts.request_fields(
            request, permission=permission, context="q", resource=body
        )
        with facts.before_the_lookup(request):
            fields = facts.request_fields(
                request, permission=permission, context="q", resource=body
            )
            # A check of a stored resource inside it reads it as stored.
            with facts.reading_stored(request):
                read = facts.request_fields(
                    request,
                    permission=Permission("http.GET", TODO),
                    context="q",
                    resource=A_TODO,
                )
    assert outside["stored"] is None and outside["prior_states"] == []
    assert fields["stored"] is facts.UNKNOWN
    assert fields["prior_states"] is facts.UNKNOWN
    for name in ("requester", "action", "proposed", "transition"):
        assert fields[name] == outside[name], name
    assert read["stored"] == A_TODO
    data = {**body, **fields}
    for expression, decision in (
        ("stored == null", None),
        ('"done" in prior_states', None),
        ("!changed(stored, proposed, ['title'])", None),
        ("true || stored.owner == requester.iri", True),
        ("false && stored.owner == requester.iri", False),
        ('action == "http.PUT"', True),
    ):
        assert evaluate(compile_expression(expression), data) is decision, expression


@pytest.mark.django_db
def test_reading_unstored_wins_over_before_the_lookup(rf):
    """Content that is not stored (`facts.reading_unstored`) reads null
    facts whatever mark a block inside it sets, `facts.before_the_lookup`
    included: ``stored`` null and ``prior_states`` ``[]``, not unknown."""
    user = user_with(({"http.PUT": {TODO: cel('"done" in prior_states')}}, "q"))
    request = rf.put("/")
    request.user = user
    permission = Permission("http.PUT", TODO)
    with facts.reading_unstored(request), facts.before_the_lookup(request):
        fields = facts.request_fields(
            request, permission=permission, context="q", resource=A_TODO
        )
    assert fields["stored"] is None
    assert fields["proposed"] is None
    assert fields["prior_states"] == []


@pytest.mark.drf
@pytest.mark.django_db
def test_a_per_context_check_of_its_own_reads_the_writes_facts():
    """On DRF, a view whose ``IsAuthorized`` has a ``has_context_permission``
    of its own (``ContextDenyingIsAuthorized``) asks the grants in each
    context in its object check (``check_grants_in_each_context``), and its
    type's object hooks after: both are the write's own checks, so they read
    the write's facts (``proposed`` the body), not the null facts a check
    outside the write reads during a PUT."""
    from django.urls import reverse

    me = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {PP: cel('proposed.display_name == "ok"')},
            },
            "q",
        )
    )
    item = profile("drf", {"name": "p", "display_name": "old", "rbac_context": "q"})
    url = reverse("denying-partner-profiles-detail", args=[item.pk])
    client = client_for(me)
    body = {"name": "p", "display_name": "ok", "rbac_context": "q"}
    response = client.put(
        url,
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(item.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 200, response.content
    assert Resource.objects.get(pk=item.pk).content == body
    refused = dict(body, display_name="not ok")
    response = client.put(
        url,
        json.dumps(refused),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(Resource.objects.get(pk=item.pk).etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 403, response.content
    assert Resource.objects.get(pk=item.pk).content == body
