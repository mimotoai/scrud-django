"""My work (#61, spec ``2026-12-08-may-act-and-my-work-design`` §2):
``my-work/mine/``, a computed type every API serving type families serves,
lists the instances of the served family types the requester may GET and
may move along (an exit answered yes or depends on their own grants), most
recently modified first, on ninja and DRF alike.

Each test runs on both front ends (the ``front_end`` fixture): a code
family (`PREFIX`) whose types are stored with their definitions, the
README's two-state checklist flow stored for each, and the README's
Participant grant (``when`` the requester is the assignee of the stored
state) in "org"."""

import datetime
from urllib.parse import quote
from uuid import uuid4

import pytest
from django.test import Client, RequestFactory
from scoped_rbac import iris

from scrud_django import collection_type_uri_for
from scrud_django import families as public
from scrud_django.core import moves
from scrud_django.core.moves import Answer
from scrud_django.models import Resource
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import isolate_code_families, store_defined_type, user_with
from .front_ends import api_url

PREFIX = "https://my-work.test/types/"
OTHER_PREFIX = "https://my-work-other.test/types/"
CHECKLIST = PREFIX + "Checklist"
CHECKLIST_SLUG = "my-work-checklists"
REPORT = PREFIX + "Report"
REPORT_SLUG = "my-work-reports"
SCHEMA = {"type": "object"}
CONTEXT = {"@context": {"state": "https://my-work.test/terms/state"}}

ASSIGNEE_ACTS = (
    "prior_states.exists(s, s in stored.assignees"
    " && stored.assignees[s] == requester.iri)"
)

#: The README's Participant's ``http.PUT`` grant on a type.
PARTICIPANT_PUT = {
    "condition": {
        "operator": "scrud_workflow",
        "authorized_transitions": ["__SAME_STATE__", "submit"],
        "when": ASSIGNEE_ACTS,
    }
}

T0 = datetime.datetime(2026, 12, 1, 9, 0, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def families(monkeypatch, front_end):
    """The code families `PREFIX` and `OTHER_PREFIX`, forgotten after the
    test; the URLconf of `front_end` serving them."""
    isolate_code_families(monkeypatch)
    public.type_family(PREFIX)
    public.type_family(OTHER_PREFIX)
    return front_end


def flow_type(type_uri, slug):
    """`type_uri` stored under its family with its definition, and the
    two-state flow ``filling --submit--> awaiting`` stored for it in
    "org"."""
    row = store_defined_type(type_uri, slug, SCHEMA, CONTEXT)
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {
            "resource_type": type_uri,
            "initial_states": {"filling": 'state == "filling"'},
            "states": {"awaiting": 'state == "awaiting"'},
            "transitions": {"submit": {"from": "filling", "to": "awaiting"}},
            "rbac_context": "org",
        },
        "workflow-policies",
    )
    return row


def participant(*type_uris, get=True, put=True, list_=False, superuser=False):
    """A user holding, in "org", the README's Participant grant on each of
    `type_uris`: ``http.GET`` (unless not `get`; the list's too with
    `list_`) and the conditional ``http.PUT`` (unless not `put`)."""
    definition = {}
    if get:
        definition["http.GET"] = [
            *type_uris,
            *(collection_type_uri_for(t) for t in type_uris if list_),
        ]
    if put:
        definition["http.PUT"] = {t: PARTICIPANT_PUT for t in type_uris}
    user = user_with((definition, "org")) if definition else UserFactory()
    if superuser:
        user.is_superuser = True
        user.save()
    return user


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    return iris.user_iri(RequestFactory().get("/"), user)


def store(row, assignee, *, modified_at=T0, state="filling"):
    """A resource of the type `row` in "org", in `state`, its filling step
    assigned to `assignee` (a user, or an IRI), last modified at
    `modified_at`."""
    if not isinstance(assignee, str):
        assignee = iri_of(assignee)
    return Resource.objects.create(
        resource_type=row,
        content={
            "rbac_context": "org",
            "state": state,
            "assignees": {"filling": assignee},
        },
        etag=uuid4().hex,
        modified_at=modified_at,
    )


def logged_in(user):
    client = Client()
    client.force_login(user)
    return client


def my_work_url(front_end, key="mine", **params):
    found = api_url(front_end, "my-work-detail", args=[key])
    if params:
        found += "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    return found


def my_work(client, front_end, status=200, key="mine", **params):
    response = client.get(my_work_url(front_end, key, **params))
    assert response.status_code == status, response.content
    return response.json() if status == 200 else response


def href(front_end, row, resource):
    return "http://testserver" + api_url(
        front_end, "family-detail", kwargs={"type_slug": row.slug, "slug": resource.pk}
    )


def hrefs(answer):
    return [item["href"] for item in answer["items"]]


@pytest.mark.django_db
def test_my_work_lists_the_assignees_work(front_end):
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST)
    mine = store(row, me)

    answer = my_work(logged_in(me), front_end)

    assert answer == {
        "items": [
            {
                "href": href(front_end, row, mine),
                "type": CHECKLIST,
                "states": ["filling"],
                "exits": [
                    {
                        "name": "submit",
                        "to": "awaiting",
                        "answer": "yes",
                        "policy": None,
                    }
                ],
            }
        ],
        "complete": True,
    }


@pytest.mark.django_db
def test_my_work_lists_depends_exits_and_leaves_out_no(front_end):
    """An exit answered depends is listed with its answer; a resource whose
    every exit is no is not listed."""
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = user_with(
        (
            {
                "http.GET": [CHECKLIST],
                "http.PUT": {CHECKLIST: {"condition": "owner == requester.iri"}},
            },
            "org",
        )
    )
    owned = Resource.objects.create(
        resource_type=row,
        content={"rbac_context": "org", "state": "filling", "owner": iri_of(me)},
        etag=uuid4().hex,
        modified_at=T0,
    )
    Resource.objects.create(
        resource_type=row,
        content={"rbac_context": "org", "state": "filling", "owner": "someone"},
        etag=uuid4().hex,
        modified_at=T0,
    )

    answer = my_work(logged_in(me), front_end)

    assert hrefs(answer) == [href(front_end, row, owned)]
    assert answer["items"][0]["exits"] == [
        {"name": "submit", "to": "awaiting", "answer": "depends", "policy": None}
    ]


@pytest.mark.django_db
def test_my_work_omits_a_non_assignees_items(front_end):
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST)
    other = participant(CHECKLIST)
    store(row, other)
    store(row, other, state="awaiting")

    assert my_work(logged_in(me), front_end) == {"items": [], "complete": True}


@pytest.mark.django_db
def test_my_work_omits_an_unreadable_item_with_a_yes_move(front_end):
    """A PUT grant with no GET grant: the move is yes, but the item is not
    the requester's to see."""
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST, get=False)
    hidden = store(row, me)
    assert [move.answer for move in moves.may_act_on(me, hidden).exits] == [Answer.YES]

    assert my_work(logged_in(me), front_end) == {"items": [], "complete": True}


@pytest.mark.django_db
def test_my_work_lists_an_item_readable_without_list_grant(front_end):
    """An item GET grant alone: the type's list refuses, my work lists it."""
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST)
    mine = store(row, me)
    client = logged_in(me)
    listed = client.get(
        api_url(front_end, "family-list", kwargs={"type_slug": CHECKLIST_SLUG})
    )
    assert listed.status_code == 403, listed.content

    assert hrefs(my_work(client, front_end)) == [href(front_end, row, mine)]


@pytest.mark.django_db
def test_my_work_superuser_sees_their_grants_only(front_end):
    """A superuser may make every move, but my work asks their grants
    alone: without the Participant grant, nothing; with it, their own
    assignments."""
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    bare = participant(get=False, put=False, superuser=True)
    granted = participant(CHECKLIST, superuser=True)
    store(row, bare)
    assigned = store(row, granted)
    store(row, "someone-else")

    assert my_work(logged_in(bare), front_end) == {"items": [], "complete": True}
    assert hrefs(my_work(logged_in(granted), front_end)) == [
        href(front_end, row, assigned)
    ]


@pytest.mark.django_db
def test_my_work_order_is_newest_first_across_types(front_end):
    checklists = flow_type(CHECKLIST, CHECKLIST_SLUG)
    reports = flow_type(REPORT, REPORT_SLUG)
    me = participant(CHECKLIST, REPORT)
    hour = datetime.timedelta(hours=1)
    oldest = store(checklists, me, modified_at=T0)
    newest = store(reports, me, modified_at=T0 + 2 * hour)
    tied_first = store(checklists, me, modified_at=T0 + hour)
    tied_second = store(reports, me, modified_at=T0 + hour)

    answer = my_work(logged_in(me), front_end)

    assert hrefs(answer) == [
        href(front_end, reports, newest),
        href(front_end, reports, tied_second),
        href(front_end, checklists, tied_first),
        href(front_end, checklists, oldest),
    ]
    assert [item["type"] for item in answer["items"]] == [
        REPORT,
        REPORT,
        CHECKLIST,
        CHECKLIST,
    ]


@pytest.mark.django_db
def test_my_work_cap_sets_complete_false(front_end, settings):
    settings.SCRUD_MY_WORK_MAX_ROWS = 2
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST)
    hour = datetime.timedelta(hours=1)
    rows = [store(row, me, modified_at=T0 + n * hour) for n in range(3)]

    answer = my_work(logged_in(me), front_end)

    assert hrefs(answer) == [href(front_end, row, r) for r in rows[:0:-1]]
    assert answer["complete"] is False


@pytest.mark.django_db
def test_my_work_exactly_at_the_cap_is_complete(front_end, settings):
    settings.SCRUD_MY_WORK_MAX_ROWS = 2
    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST)
    store(row, me)
    store(row, me)

    answer = my_work(logged_in(me), front_end)

    assert len(answer["items"]) == 2
    assert answer["complete"] is True


@pytest.mark.django_db
def test_my_work_cap_counts_unreadable_rows(front_end, settings):
    """The cap counts every row examined, readable or not: more unreadable
    rows than the cap, newest, leave the readable one unexamined."""
    settings.SCRUD_MY_WORK_MAX_ROWS = 2
    checklists = flow_type(CHECKLIST, CHECKLIST_SLUG)
    reports = flow_type(REPORT, REPORT_SLUG)
    me = participant(CHECKLIST)  # no grant on reports: not readable
    hour = datetime.timedelta(hours=1)
    store(checklists, me, modified_at=T0)
    for n in range(1, 4):
        store(reports, me, modified_at=T0 + n * hour)

    assert my_work(logged_in(me), front_end) == {"items": [], "complete": False}


@pytest.mark.django_db
def test_my_work_family_param_narrows(front_end):
    checklists = flow_type(CHECKLIST, CHECKLIST_SLUG)
    others = flow_type(OTHER_PREFIX + "Thing", "my-work-other-things")
    me = participant(CHECKLIST, OTHER_PREFIX + "Thing")
    mine = store(checklists, me)
    theirs = store(others, me, modified_at=T0 + datetime.timedelta(hours=1))
    client = logged_in(me)

    assert hrefs(my_work(client, front_end)) == [
        href(front_end, others, theirs),
        href(front_end, checklists, mine),
    ]
    assert hrefs(my_work(client, front_end, family=PREFIX)) == [
        href(front_end, checklists, mine)
    ]
    assert hrefs(my_work(client, front_end, family=OTHER_PREFIX)) == [
        href(front_end, others, theirs)
    ]


@pytest.mark.django_db
def test_my_work_unserved_family_is_404(front_end):
    """A prefix no family has, and a stored family that serves only another
    API version, are both 404."""
    from scrud_django.registration import get_resource_type_for_iri

    flow_type(CHECKLIST, CHECKLIST_SLUG)
    elsewhere = "https://my-work-elsewhere.test/types/"
    ResourceRegistration.register_instance(
        Resource(
            content={"prefix": elsewhere, "versions": ["my-work-v9"]},
            resource_type=get_resource_type_for_iri(public.TYPE_FAMILY_TYPE_URI),
        )
    )
    client = logged_in(participant(CHECKLIST))

    my_work(client, front_end, status=404, family="https://my-work-none.test/")
    my_work(client, front_end, status=404, family=elsewhere)


@pytest.mark.django_db
def test_my_work_unknown_key_is_404(front_end):
    client = logged_in(participant(CHECKLIST))
    my_work(client, front_end, status=404, key="theirs")


@pytest.mark.django_db
def test_my_work_requires_authentication(front_end):
    response = Client().get(my_work_url(front_end))
    assert response.status_code == 401, response.content


@pytest.mark.django_db
def test_my_work_is_read_only(front_end):
    client = logged_in(participant(CHECKLIST))
    url = my_work_url(front_end)
    for method in ("post", "put", "patch", "delete"):
        response = getattr(client, method)(url, {}, content_type="application/json")
        assert response.status_code == 405, (method, response.content)
    assert client.head(url).status_code == 200
    assert client.options(url).status_code == 200


def queries_of(captured, table):
    """The queries among `captured` that read `table` (its quoted name, as
    every supported database quotes it, after ``FROM``)."""
    from django.db import connection

    quoted = connection.ops.quote_name(table)
    return [q for q in captured if f"FROM {quoted}" in q["sql"]]


@pytest.mark.django_db
def test_my_work_builds_the_requesters_policy_once(front_end):
    """The requester's policy is built once for the rows' readability and
    once for their moves (``grants_only``), however many rows are read:
    their role assignments are read twice, not once per row."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    row = flow_type(CHECKLIST, CHECKLIST_SLUG)
    me = participant(CHECKLIST)
    for n in range(20):
        store(row, me, modified_at=T0 + datetime.timedelta(seconds=n))
    client = logged_in(me)

    with CaptureQueriesContext(connection) as captured:
        answer = my_work(client, front_end)

    assert len(answer["items"]) == 20
    assignments = queries_of(captured.captured_queries, "scoped_rbac_roleassignment")
    assert len(assignments) <= 2, [q["sql"] for q in assignments]


@pytest.mark.django_db
@pytest.mark.parametrize("value", [0, -1, "10", 2.5, True])
def test_my_work_max_rows_must_be_a_positive_int(front_end, settings, value):
    """`SCRUD_MY_WORK_MAX_ROWS` is a positive int: anything else is a
    configuration error when my work is asked, not a silent default."""
    from django.core.exceptions import ImproperlyConfigured

    settings.SCRUD_MY_WORK_MAX_ROWS = value
    client = logged_in(participant(CHECKLIST))
    with pytest.raises(ImproperlyConfigured, match="SCRUD_MY_WORK_MAX_ROWS"):
        client.get(my_work_url(front_end))
