"""Parity: the DRF and the ninja front end, both mounted by
`tests.parity_urls` (``/drf/``, ``/ninja/``) over one database, answer each
case alike, normalized only as `tests.front_ends` says."""

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import Client, override_settings
from django.urls import Resolver404, resolve
from django.utils.http import http_date, quote_etag
from ninja.errors import AuthenticationError
from scoped_rbac.models import Role, RoleAssignment

from scrud_django import ScrudServices, collection_type_uri_for, registration
from scrud_django.core.lists import list_etag
from scrud_django.drf.computed import computed_etag
from scrud_django.models import Resource, ResourceType
from scrud_django.workflow import (
    WORKFLOW_POLICY_REVISION_SLUG,
    WORKFLOW_POLICY_REVISION_TYPE_URI,
)

from . import front_ends
from .front_ends import (
    HSR,
    MOUNTS,
    SETUP_TIME,
    Case,
    Exchange,
    excusing_drfs_session_vary,
    normalized,
    parity,
    serve_both,
    split_links,
)
from .resource_types import (
    PARTNER_PROFILES_TYPE,
    WORKFLOW_NOTE_TYPE_URI,
    encode_summary,
)
from .test_core_workflow import DRAFT, NOTE_POLICY, PUBLISHED

UI_BRANCH_VERSION_TYPE_URI = "http://api.openteams.com/json-ld/UIBranchVersion"
UI_COMPONENT_TYPE_URI = "http://api.openteams.com/json-ld/UIComponent"
UI_STYLESHEET_TYPE_URI = "http://api.openteams.com/json-ld/UIStylesheet"

pytestmark = [pytest.mark.urls("tests.parity_urls"), pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _hsrs_built_here_are_forgotten():
    """pytest-django's ``urls`` mark sets ``ROOT_URLCONF`` without sending
    ``setting_changed``, on which scrudful forgets the DRF views' HTTP Schema
    Resources it built: those built here (linking under ``/drf/``) would be
    served to later tests of another URLconf. ``override_settings`` sends it
    as each test starts and ends."""
    with override_settings(ROOT_URLCONF="tests.parity_urls"):
        yield


HSR_REL = "https://w3id.org/semantic-http/ns#http-schema-resource-document"


def test_the_harness_normalizes_only_the_listed_differences():
    body = (
        '{"href":"http://testserver/ninja/todos/12/","id":12,'
        '"next":"http://testserver/ninja/todos/123/?page=12","other":"/x12/"}'
    )
    response = HttpResponse(body, content_type="application/json")
    response["Content-Length"] = str(len(body.encode()))
    response["Date"] = "Thu, 01 Oct 2026 12:00:00 GMT"
    response["Vary"] = "Accept"
    response["Location"] = "http://testserver/ninja/todos/12/"
    response["Link"] = (
        '<http://testserver/ninja/todos/_hsr/slug>; rel="' + HSR_REL + '"; '
        'type="application/json", <http://testserver/ninja/todos/12/s>; '
        'rel="describedby"'
    )
    response["ETag"] = '"12"'

    exchange = normalized(response, "/ninja/", {"todo": 12, "next": 123})

    expected_body = (
        '{"href":"http://testserver{mount}todos/{todo}/","id":12,'
        '"next":"http://testserver{mount}todos/{next}/?page=12","other":"/x12/"}'
    )
    assert exchange == Exchange(
        status=200,
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(len(expected_body.encode())),
            "Location": "http://testserver{mount}todos/{todo}/",
            "Link": (
                '<{hsr}>; rel="' + HSR_REL + '"; type="application/json", '
                '<http://testserver{mount}todos/{todo}/s>; rel="describedby"'
            ),
            "ETag": '"12"',
            "Vary": "Accept",
        },
        body=expected_body,
    )


def _with_vary(vary):
    return Exchange(401, {} if vary is None else {"Vary": vary}, "{}")


@pytest.mark.parametrize(
    "drf, ninja",
    [("Accept, Cookie", "Accept"), ("Cookie", None)],
)
def test_the_harness_excuses_drfs_session_vary_alone(drf, ninja):
    excused = excusing_drfs_session_vary(_with_vary(drf), _with_vary(ninja))

    assert excused == _with_vary(ninja)


@pytest.mark.parametrize(
    "drf, ninja",
    [
        ("Accept", "Accept"),
        ("Accept, Cookie", None),
        ("Cookie, Accept", "Accept"),
        ("Accept, Cookie", "Origin"),
        (None, None),
    ],
)
def test_the_harness_excuses_no_other_vary_difference(drf, ninja):
    with pytest.raises(AssertionError, match="plus Cookie"):
        excusing_drfs_session_vary(_with_vary(drf), _with_vary(ninja))


def test_the_harness_excuses_drfs_session_vary_only_where_a_case_says_so():
    case = Case(
        "failing-credentials-unflagged",
        "GET",
        "{mount}services/",
        headers=REFUSED_CREDENTIALS,
    )
    refusing = {**settings.SCOPED_RBAC, "NINJA_USER": _refusing_hook}
    with override_settings(SCOPED_RBAC=refusing):
        drf, ninja = parity(case)

    # Unflagged, the difference stays in the exchanges, for `drf == ninja`
    # to fail on.
    assert drf.status == ninja.status == 401
    assert drf != ninja
    assert excusing_drfs_session_vary(drf, ninja) == ninja


@pytest.mark.parametrize("header", ["WWW-Authenticate", "Set-Cookie"])
def test_the_harness_does_not_normalize_authentication_headers(header):
    plain = HttpResponse("{}", content_type="application/json")
    other = HttpResponse("{}", content_type="application/json")
    other[header] = 'Basic realm="api"' if header == "WWW-Authenticate" else "a=b"

    assert normalized(plain, "/ninja/", {}) != normalized(other, "/ninja/", {})


def test_the_harness_refuses_keys_it_cannot_tell_apart():
    with pytest.raises(ValueError):
        normalized(HttpResponse(), "/drf/", {"a": 1, "b": 1})


def test_the_harness_refuses_runs_choosing_different_keys():
    chosen = iter([970001, 970002])

    def setup(client):
        front_ends.note_chosen_key(next(chosen))
        return {}

    with pytest.raises(AssertionError, match="chose different keys"):
        parity(Case("drifting", "GET", "{mount}services/", setup))


def test_each_front_end_runs_on_the_same_fresh_data():
    registration.json_resource_type_spec(**PARTNER_PROFILES_TYPE).register()
    seen = []

    def setup(client):
        count = Resource.objects.count()
        resource = registration.ResourceRegistration.register(
            {"name": "x", "rbac_context": "a"}, "partner-profiles"
        )
        seen.append((count, resource.etag, resource.modified_at))
        return {"profile": resource.pk}

    parity(Case("fresh", "GET", "{mount}partner-profiles/{profile}/", setup))

    count, _, modified_at = seen[0]
    assert seen[0] == seen[1]
    assert modified_at == SETUP_TIME
    # Nothing a run wrote is left.
    assert Resource.objects.count() == count


def test_hooked_types_are_served_alike_in_both_runs():
    # hooked-notes is one of the types the session does not commit
    # (conftest's django_db_setup): only the URLconf's import, or the
    # harness, registers it.
    seen = []

    def setup(client):
        seen.append(
            list(
                ResourceType.objects.filter(slug="hooked-notes").values_list(
                    "pk", "etag", "modified_at"
                )
            )
        )
        client.force_login(
            User.objects.create(username="admin", is_staff=True, is_superuser=True)
        )
        note = registration.ResourceRegistration.register(
            {"text": "n", "rbac_context": "a"}, "hooked-notes"
        )
        return {"note": note.pk}

    drf, ninja = parity(
        Case("hooked-notes", "GET", "{mount}hooked-notes/{note}/", setup)
    )

    assert seen[0], "hooked-notes is not registered"
    assert seen[0] == seen[1]
    assert drf.status == 200, drf
    assert drf == ninja

    # Its list, filtered on content (the type's content_filter): the list's
    # ETag hashes the keys, so the note is stored with a key of its own.
    def list_setup(client):
        setup(client)
        note = store("hooked-notes", LIST_KEYS, {"text": "m", "rbac_context": "a"})
        return {"note": note.pk}

    drf, ninja = parity(
        Case("hooked-notes-list", "GET", "{mount}hooked-notes/?text=m", list_setup)
    )

    assert drf.status == 200, drf
    assert '"count":1' in drf.body, drf
    assert drf == ninja


def test_hooked_types_are_served_alike_on_a_processs_first_parity_call():
    # The test above, alone in a fresh process: its parity call is the first,
    # before the URLconf was imported.
    test = "tests/test_front_end_parity.py::test_hooked_types_are_served_alike_in_both_runs"
    # On a database server, a test database of its own: this session's
    # (test_scrud) is open, and a second session creating it would clash.
    env = dict(os.environ)
    for engine in ("PG", "MYSQL"):
        name = os.environ.get(f"SCRUD_TEST_{engine}_NAME", "scrud")
        env[f"SCRUD_TEST_{engine}_NAME"] = f"{name}_first_parity_call"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--create-db",
            test,
        ],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_unknown_route_is_404_on_both():
    drf, ninja = parity(Case("no-such-type", "GET", "{mount}no-such-type/"))

    assert drf.status == ninja.status == 404


# The item routes (GET, HEAD, PUT, DELETE; PATCH is not routed), on a plain
# type (partner-profiles) and on a document type (json-schema, served as
# application/schema+json).

PROFILES = "tests://PartnerProfiles"
WORKFLOW_POLICY = "http://api.openteams.com/json-ld/WorkflowPolicy"
JSON_SCHEMA = "http://json-schema.org/draft-04/schema"
JSON_LD = "http://www.w3.org/ns/json-ld#context"


def _user(client, *grants, superuser=False):
    """A user holding each ``(role definition, context)`` of `grants`, logged
    in on `client`."""
    user = User.objects.create(
        username=f"user-{User.objects.count()}",
        is_staff=superuser,
        is_superuser=superuser,
    )
    for definition, context in grants:
        role = Role(definition=definition, etag="r", modified_at=SETUP_TIME)
        role.save()
        RoleAssignment(
            user=user, role=role, rbac_context=context, etag="a", modified_at=SETUP_TIME
        ).save()
    client.force_login(user)
    return user


def _etag(name):
    """The headers of a request carrying `If-Match` with the current ETag of
    the resource `name` of a case's setup."""

    def headers(keys):
        return {"If-Match": quote_etag(Resource.objects.get(pk=keys[name]).etag)}

    return headers


def _nested(depth):
    body = {"name": "x"}
    for _ in range(depth):
        body = {"nested": body}
    return dict(body, name="x")


class ItemType:
    """A type the item corpus runs on: its slug and IRI, the content of a
    resource stored in a context, and the media type its documents are
    served as (asked for by the ``-get-own-type`` case)."""

    def __init__(self, slug, iri, content, body, own_type="application/schema+json"):
        self.slug = slug
        self.iri = iri
        self.content = content
        self.body = body
        self.own_type = own_type

    def store(self, context="a", **content):
        return registration.ResourceRegistration.register(
            {**self.content(context), **content}, self.slug
        )

    def path(self, key="{item}"):
        return "{mount}" + f"{self.slug}/{key}/"

    def setup(self, *grants, context="a", superuser=False, login=True):
        """A setup storing a resource in `context` (``item``) and logging in a
        user holding `grants` (each a role definition, in context "a")."""

        def setup(client):
            item = self.store(context)
            if login:
                _user(client, *((g, "a") for g in grants), superuser=superuser)
            return {"item": item.pk}

        return setup


PROFILE = ItemType(
    "partner-profiles",
    PROFILES,
    lambda context: {"name": "x", "rbac_context": context},
    lambda context: {"name": "y", "rbac_context": context},
)
SCHEMA = ItemType(
    "json-schema",
    JSON_SCHEMA,
    lambda context: {"type": "object", "rbac_context": context},
    lambda context: {"type": "string", "rbac_context": context},
)
LD = ItemType(
    "json-ld",
    JSON_LD,
    lambda context: {
        "@context": {"x": "http://example.org/x"},
        "rbac_context": context,
    },
    lambda context: {
        "@context": {"y": "http://example.org/y"},
        "rbac_context": context,
    },
    own_type="application/ld+json",
)


def _read_cases(kind):
    """The read cases of `kind` (an `ItemType`), with the status DRF
    answers."""
    reader = {"http.GET": [kind.iri]}
    writer = {"http.GET": [kind.iri], "http.PUT": [kind.iri]}
    s = kind.slug
    return [
        (Case(f"{s}-get-admin", "GET", kind.path(), kind.setup(superuser=True)), 200),
        (Case(f"{s}-get-reader", "GET", kind.path(), kind.setup(reader)), 200),
        (Case(f"{s}-get-no-roles", "GET", kind.path(), kind.setup()), 403),
        (
            Case(f"{s}-get-anonymous", "GET", kind.path(), kind.setup(login=False)),
            401,
        ),
        (
            Case(
                f"{s}-get-json",
                "GET",
                kind.path(),
                kind.setup(reader),
                headers={"Accept": "application/json"},
            ),
            200,
        ),
        (
            Case(
                f"{s}-get-own-type",
                "GET",
                kind.path(),
                kind.setup(reader),
                headers={"Accept": f"{kind.own_type}, application/json;q=0.5"},
            ),
            200,
        ),
        (
            Case(f"{s}-get-missing", "GET", kind.path("999999999"), kind.setup(reader)),
            404,
        ),
        (
            Case(f"{s}-get-not-a-key", "GET", kind.path("x"), kind.setup(reader)),
            404,
        ),
        (
            Case(
                f"{s}-get-hidden", "GET", kind.path(), kind.setup(reader, context="b")
            ),
            404,
        ),
        (Case(f"{s}-head", "HEAD", kind.path(), kind.setup(reader)), 200),
        (
            Case(
                f"{s}-if-none-match",
                "GET",
                kind.path(),
                kind.setup(reader),
                headers=lambda keys: {
                    "If-None-Match": quote_etag(
                        Resource.objects.get(pk=keys["item"]).etag
                    )
                },
            ),
            304,
        ),
        (
            Case(
                f"{s}-if-modified-since",
                "GET",
                kind.path(),
                kind.setup(reader),
                headers={"If-Modified-Since": http_date(SETUP_TIME.timestamp())},
            ),
            304,
        ),
        (
            Case(
                f"{s}-if-modified-since-past",
                "GET",
                kind.path(),
                kind.setup(reader),
                headers={"If-Modified-Since": http_date(SETUP_TIME.timestamp() - 60)},
            ),
            200,
        ),
        (
            Case(
                f"{s}-put",
                "PUT",
                kind.path(),
                kind.setup(writer),
                body=kind.body("a"),
                headers=_etag("item"),
            ),
            200,
        ),
        (
            Case(
                f"{s}-put-without-if-match",
                "PUT",
                kind.path(),
                kind.setup(writer),
                body=kind.body("a"),
            ),
            428,
        ),
    ]


def _profile_write_cases():
    writer = {"http.GET": [PROFILES], "http.PUT": [PROFILES]}
    deleter = {"http.GET": [PROFILES], "http.DELETE": [PROFILES]}
    body = PROFILE.body("a")
    put = PROFILE.path()

    def in_use(client):
        _user(client, superuser=True)
        schema = registration.get_resource_type_for("partner-profiles").schema
        return {"item": schema.pk}

    return [
        (
            Case(
                "put-stale-if-match",
                "PUT",
                put,
                PROFILE.setup(writer),
                body=body,
                headers={"If-Match": '"stale"'},
            ),
            412,
        ),
        (
            Case(
                "put-malformed-if-match",
                "PUT",
                put,
                PROFILE.setup(writer),
                body=body,
                headers={"If-Match": "stale"},
            ),
            400,
        ),
        (
            Case(
                "put-failing-the-schema",
                "PUT",
                put,
                PROFILE.setup(writer),
                body={"display_name": 1, "rbac_context": "a"},
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "put-not-an-object",
                "PUT",
                put,
                # A list body writes the default context "", where a writer in
                # "a" may not write (403 before the 400).
                PROFILE.setup(superuser=True),
                body=[1, 2],
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "put-not-json",
                "PUT",
                put,
                PROFILE.setup(writer),
                body="{x",
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "put-empty",
                "PUT",
                put,
                PROFILE.setup(writer),
                body="",
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "put-too-deep",
                "PUT",
                put,
                PROFILE.setup(writer),
                body=_nested(120),
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "put-unwritable-context",
                "PUT",
                put,
                PROFILE.setup(writer),
                body=PROFILE.body("b"),
                headers=_etag("item"),
            ),
            403,
        ),
        (
            Case(
                "put-not-granted",
                "PUT",
                put,
                PROFILE.setup({"http.GET": [PROFILES]}),
                body=body,
                headers=_etag("item"),
            ),
            403,
        ),
        (
            Case(
                "put-hidden-stale-if-match",
                "PUT",
                put,
                # A body the writer may write: hidden, not refused.
                PROFILE.setup(writer, context="b"),
                body=body,
                headers={"If-Match": '"stale"'},
            ),
            404,
        ),
        (
            Case(
                "delete",
                "DELETE",
                put,
                PROFILE.setup(deleter),
                headers=_etag("item"),
            ),
            204,
        ),
        (
            Case("delete-without-if-match", "DELETE", put, PROFILE.setup(deleter)),
            428,
        ),
        (
            Case(
                "delete-in-use",
                "DELETE",
                SCHEMA.path(),
                in_use,
                headers=_etag("item"),
            ),
            409,
        ),
        (
            Case(
                "delete-hidden",
                "DELETE",
                put,
                PROFILE.setup(deleter, context="b"),
                headers=_etag("item"),
            ),
            404,
        ),
        (
            Case(
                "delete-hidden-stale-if-match",
                "DELETE",
                put,
                PROFILE.setup(deleter, context="b"),
                headers={"If-Match": '"stale"'},
            ),
            404,
        ),
        (
            Case(
                "patch",
                "PATCH",
                put,
                PROFILE.setup(writer),
                body=body,
                headers=_etag("item"),
            ),
            405,
        ),
    ]


def _workflow_cases():
    def may_transition(*transitions):
        return {
            "http.GET": [WORKFLOW_NOTE_TYPE_URI],
            "http.PUT": {
                WORKFLOW_NOTE_TYPE_URI: {
                    "condition": {
                        "operator": "scrud_workflow",
                        "authorized_transitions": list(transitions),
                    }
                }
            },
        }

    def setup(*transitions, content=DRAFT, read_policies=False):
        def setup(client):
            policy = registration.ResourceRegistration.register(
                dict(NOTE_POLICY), "workflow-policies"
            )
            note = registration.ResourceRegistration.register(
                dict(content), "workflow-notes"
            )
            grants = [(may_transition(*transitions), "a")]
            if read_policies:
                grants.append(({"http.GET": [WORKFLOW_POLICY]}, "a"))
            _user(client, *grants)
            return {"item": note.pk, "policy": policy.pk}

        return setup

    path = "{mount}workflow-notes/{item}/"
    return [
        (
            Case(
                "workflow-put-allowed",
                "PUT",
                path,
                setup("publish"),
                body=dict(PUBLISHED),
                headers=_etag("item"),
            ),
            200,
        ),
        (
            Case(
                "workflow-put-refused",
                "PUT",
                path,
                setup("retract"),
                body=dict(PUBLISHED),
                headers=_etag("item"),
            ),
            400,
        ),
        (
            # A requester who may read the policy is told its URL: the
            # serving API's (a stored policy's URL reversed globally only
            # named DRF's route on ninja).
            Case(
                "workflow-put-refused-policy-readable",
                "PUT",
                path,
                setup("retract", read_policies=True),
                body=dict(PUBLISHED),
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "workflow-put-no-transition",
                "PUT",
                path,
                setup("publish"),
                body={"state": "gone", "rbac_context": "a"},
                headers=_etag("item"),
            ),
            400,
        ),
    ]


def _shared_policy_cases():
    """A ``WorkflowPolicy`` stored (server-side) in two contexts governs
    both: updating or deleting it needs the write in each."""
    policy = {
        "resource_type": WORKFLOW_NOTE_TYPE_URI,
        "initial_states": {"any": "true"},
        "states": {},
        "transitions": {},
    }

    def setup(*contexts):
        def setup(client):
            shared = registration.ResourceRegistration.register(
                dict(policy, rbac_context=["a", "b"]), "workflow-policies"
            )
            methods = ("http.GET", "http.PUT", "http.DELETE")
            _user(
                client,
                *(({m: [WORKFLOW_POLICY] for m in methods}, c) for c in contexts),
            )
            return {"policy": shared.pk}

        return setup

    path = "{mount}workflow-policies/{policy}/"
    return [
        (
            # The update was not checked in every context on ninja.
            Case(
                "shared-policy-put-by-one-context",
                "PUT",
                path,
                setup("a"),
                body=dict(policy, rbac_context="a"),
                headers=_etag("policy"),
            ),
            403,
        ),
        (
            Case(
                "shared-policy-put-by-every-context",
                "PUT",
                path,
                setup("a", "b"),
                body=dict(policy, rbac_context="a"),
                headers=_etag("policy"),
            ),
            200,
        ),
        (
            Case(
                "shared-policy-delete-by-one-context",
                "DELETE",
                path,
                setup("a"),
                headers=_etag("policy"),
            ),
            403,
        ),
    ]


def _adopted_revision_cases():
    """A note's refused PUT under a revisioned ``WorkflowPolicy`` adopting
    revision 2 (#62): the error names the revision (``revision``) to a
    writer who may read the policy and the revision, and is hidden from one
    who may read the policy alone."""
    state_fields = {
        field: NOTE_POLICY[field]
        for field in ("initial_states", "states", "transitions")
    }

    def setup(*read):
        def setup(client):
            registration.workflow_policy_revision_resource_type()
            policy = registration.ResourceRegistration.register(
                {"resource_type": WORKFLOW_NOTE_TYPE_URI, "rbac_context": "a"}
                | {"name": "notes", "adopted": 2, "last_revision": 2},
                "workflow-policies",
            )
            for number in (1, 2):
                registration.ResourceRegistration.register(
                    {"policy": str(policy.pk), "rbac_context": "a"}
                    | {"revision": number, **state_fields},
                    WORKFLOW_POLICY_REVISION_SLUG,
                )
            note = registration.ResourceRegistration.register(
                dict(DRAFT), "workflow-notes"
            )
            refusing = {
                "http.GET": [WORKFLOW_NOTE_TYPE_URI, *read],
                "http.PUT": {
                    WORKFLOW_NOTE_TYPE_URI: {
                        "condition": {
                            "operator": "scrud_workflow",
                            "authorized_transitions": ["retract"],
                        }
                    }
                },
            }
            _user(client, (refusing, "a"))
            return {"item": note.pk, "policy": policy.pk}

        return setup

    path = "{mount}workflow-notes/{item}/"
    return [
        (
            Case(
                "workflow-put-refused-revision-readable",
                "PUT",
                path,
                setup(WORKFLOW_POLICY, WORKFLOW_POLICY_REVISION_TYPE_URI),
                body=dict(PUBLISHED),
                headers=_etag("item"),
            ),
            400,
        ),
        (
            Case(
                "workflow-put-refused-revision-unreadable",
                "PUT",
                path,
                setup(WORKFLOW_POLICY),
                body=dict(PUBLISHED),
                headers=_etag("item"),
            ),
            400,
        ),
    ]


ITEM_CASES = [
    *_read_cases(PROFILE),
    *_read_cases(SCHEMA),
    *_read_cases(LD),
    *_profile_write_cases(),
    *_workflow_cases(),
    *_shared_policy_cases(),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in ITEM_CASES],
)
def test_item_routes_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja


@pytest.mark.parametrize(
    "case, status",
    [
        pytest.param(case, status, id=case.id)
        for case, status in _adopted_revision_cases()
    ],
)
def test_adopted_revision_refusals_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja
    body = json.loads(drf.body)
    if case.id == "workflow-put-refused-revision-readable":
        assert body["revision"] == 2, body
        assert body["prior_state"] == "draft", body
        assert "(revision 2 of the workflow policy)" in body["message"], body
    else:
        assert body["policy"] is None and "revision" not in body, body


# The anonymous user's grants (``POLICY_FOR_UNAUTHENTICATED``): reading
# partner profiles, as a type an anonymous user may read.
ANONYMOUS_READS = {
    "": {
        "http.OPTIONS": True,
        "http.GET": [PROFILES, collection_type_uri_for(PROFILES)],
    }
}


def test_anonymous_granted_get_answers_alike():
    granted = {**settings.SCOPED_RBAC, "POLICY_FOR_UNAUTHENTICATED": ANONYMOUS_READS}
    case = Case(
        "anonymous-granted-get",
        "GET",
        PROFILE.path(),
        PROFILE.setup(context="", login=False),
    )
    with override_settings(SCOPED_RBAC=granted):
        drf, ninja = parity(case)

    assert drf.status == 200, drf
    assert drf == ninja


def test_anonymous_granted_nothing_answers_alike():
    # The tests' own policy for the anonymous grants partner profiles' OPTIONS
    # and POST only.
    for case in (
        Case(
            "anonymous-grants-nothing",
            "GET",
            PROFILE.path(),
            PROFILE.setup(context="", login=False),
        ),
        Case(
            "anonymous-grants-nothing-missing",
            "GET",
            PROFILE.path("999999999"),
            PROFILE.setup(context="", login=False),
        ),
    ):
        drf, ninja = parity(case)

        assert drf.status == 401, drf
        assert drf == ninja


# The list route (GET, HEAD, POST) and the collection documents its Links
# name. A list's ETag hashes its resources' keys: the setups store them with
# keys of their own (`store`), the same in both runs.

#: The keys of the resources a list case stores, in order.
LIST_KEYS = range(970001, 970100)

LIST = "{mount}partner-profiles/"
PROFILES_LIST = collection_type_uri_for(PROFILES)
LIST_READER = {"http.GET": [PROFILES, PROFILES_LIST]}
CREATOR = {"http.GET": [PROFILES, PROFILES_LIST], "http.POST": [PROFILES]}


def store(slug, keys, content):
    """A resource of `slug` whose content is `content`, stored with the first
    of `keys` no resource has (noted for `parity`,
    `front_ends.note_chosen_key`)."""
    taken = set(Resource.objects.values_list("pk", flat=True))
    key = next(key for key in keys if key not in taken)
    front_ends.note_chosen_key(key)
    resource_type = registration.get_resource_type_for(slug)
    return registration.ResourceRegistration.register_instance(
        Resource(pk=key, content=content, resource_type=resource_type)
    )


def _listing(*grants, contexts=("a",), superuser=False, login=True):
    """A setup storing a partner profile in each of `contexts` (``p0``,
    ``p1`` ...) and logging in a user holding `grants` (each in context
    "a")."""

    def setup(client):
        keys = {}
        for index, context in enumerate(contexts):
            profile = store(
                "partner-profiles",
                LIST_KEYS,
                {"name": f"p{index}", "rbac_context": context},
            )
            keys[f"p{index}"] = profile.pk
        if login:
            _user(client, *((g, "a") for g in grants), superuser=superuser)
        return keys

    return setup


def _list_etag(query=()):
    """The headers of a request whose ``{header}`` is the ETag of the partner
    profiles list as a superuser gets it (every profile, one page), with the
    query parameters `query`."""

    def etag(keys):
        resource_type = registration.get_resource_type_for("partner-profiles")
        items = list(Resource.objects.filter(resource_type=resource_type))
        return quote_etag(
            list_etag(resource_type, items=items, count=len(items), query=list(query))
        )

    return etag


def _with_list_etag(header, query=()):
    etag = _list_etag(query)
    return lambda keys: {header: etag(keys)}


def _notes(client):
    _user(client, superuser=True)
    keys = {}
    for index, text in enumerate(("n", "m", "n")):
        note = store("hooked-notes", LIST_KEYS, {"text": text, "rbac_context": "a"})
        keys[f"n{index}"] = note.pk
    return keys


def _workflow_creator(client):
    registration.ResourceRegistration.register(dict(NOTE_POLICY), "workflow-policies")
    _user(
        client,
        (
            {
                "http.GET": [WORKFLOW_NOTE_TYPE_URI],
                "http.POST": [WORKFLOW_NOTE_TYPE_URI],
            },
            "a",
        ),
    )
    return {}


ADMIN_LIST = _listing(contexts=("a", "b"), superuser=True)
THREE = _listing(contexts=("a", "a", "a"), superuser=True)
BODY = {"name": "y", "rbac_context": "a"}

LIST_CASES = [
    (Case("list-admin", "GET", LIST, ADMIN_LIST), 200),
    (
        Case("list-reader", "GET", LIST, _listing(LIST_READER, contexts=("a", "b"))),
        200,
    ),
    (
        Case(
            "list-item-grant-only",
            "GET",
            LIST,
            _listing({"http.GET": [PROFILES]}),
        ),
        403,
    ),
    (Case("list-anonymous", "GET", LIST, _listing(login=False)), 401),
    (
        Case(
            "list-json",
            "GET",
            LIST,
            ADMIN_LIST,
            headers={"Accept": "application/json"},
        ),
        200,
    ),
    (Case("list-page", "GET", LIST + "?page=2&page_size=1", THREE), 200),
    (Case("list-page-first", "GET", LIST + "?page=1&page_size=2", THREE), 200),
    (Case("list-page-last", "GET", LIST + "?page=last&page_size=2", THREE), 200),
    (Case("list-page-blank", "GET", LIST + "?page=&page_size=2", THREE), 200),
    (Case("list-page-0", "GET", LIST + "?page=0", THREE), 404),
    (Case("list-page-x", "GET", LIST + "?page=x", THREE), 404),
    (Case("list-page-99", "GET", LIST + "?page=99", THREE), 404),
    (Case("list-page-size-0", "GET", LIST + "?page_size=0", THREE), 200),
    (Case("list-page-size-x", "GET", LIST + "?page_size=x", THREE), 200),
    (Case("list-page-size-5000", "GET", LIST + "?page_size=5000", THREE), 200),
    (Case("list-empty", "GET", LIST, _listing(contexts=(), superuser=True)), 200),
    (
        Case(
            "list-empty-page-2",
            "GET",
            LIST + "?page=2",
            _listing(contexts=(), superuser=True),
        ),
        404,
    ),
    (
        Case(
            "list-if-none-match",
            "GET",
            LIST,
            ADMIN_LIST,
            headers=_with_list_etag("If-None-Match"),
        ),
        304,
    ),
    (
        Case(
            "list-if-none-match-other",
            "GET",
            LIST,
            ADMIN_LIST,
            headers={"If-None-Match": '"other"'},
        ),
        200,
    ),
    (
        Case(
            "list-if-modified-since",
            "GET",
            LIST,
            ADMIN_LIST,
            headers={"If-Modified-Since": http_date(SETUP_TIME.timestamp())},
        ),
        304,
    ),
    (
        Case(
            "list-if-match-stale",
            "GET",
            LIST,
            ADMIN_LIST,
            headers={"If-Match": '"stale"'},
        ),
        412,
    ),
    (
        Case(
            "list-if-none-match-past-the-last-page",
            "GET",
            LIST + "?page=99",
            ADMIN_LIST,
            headers={"If-None-Match": "*"},
        ),
        404,
    ),
    (Case("list-head", "HEAD", LIST, ADMIN_LIST), 200),
    (
        Case(
            "list-head-if-none-match",
            "HEAD",
            LIST,
            ADMIN_LIST,
            headers=_with_list_etag("If-None-Match"),
        ),
        304,
    ),
    # A content filter (hooked-notes is registered with content_filter=True).
    (Case("list-filtered", "GET", "{mount}hooked-notes/?text=n", _notes), 200),
    (
        Case(
            "list-filtered-paged",
            "GET",
            "{mount}hooked-notes/?text=n&page=2&page_size=1&format=json&ui-mode=view",
            _notes,
        ),
        200,
    ),
    (Case("list-filter-integer", "GET", "{mount}hooked-notes/?1=x", _notes), 400),
    (Case("list-filter-nul", "GET", "{mount}hooked-notes/?text=%00", _notes), 400),
    # A computed type has no list.
    (Case("list-computed", "GET", "{mount}summaries/", ADMIN_LIST), 404),
    # Create.
    (Case("post", "POST", LIST, _listing(CREATOR), body=BODY), 201),
    (
        Case(
            "post-failing-the-schema",
            "POST",
            LIST,
            _listing(CREATOR),
            body={"display_name": 1, "rbac_context": "a"},
        ),
        400,
    ),
    (
        Case(
            "post-unwritable-context",
            "POST",
            LIST,
            _listing(CREATOR),
            body={"name": "y", "rbac_context": "b"},
        ),
        403,
    ),
    (Case("post-not-granted", "POST", LIST, _listing(LIST_READER), body=BODY), 403),
    (
        Case(
            "post-anonymous",
            "POST",
            LIST,
            _listing(login=False),
            body={"name": "y", "rbac_context": ""},
        ),
        201,
    ),
    (
        Case(
            "post-anonymous-other-context",
            "POST",
            LIST,
            _listing(login=False),
            body=BODY,
        ),
        401,
    ),
    (Case("post-not-json", "POST", LIST, _listing(CREATOR), body="{x"), 400),
    (Case("post-empty", "POST", LIST, _listing(CREATOR), body=""), 400),
    (
        Case(
            "post-not-an-object",
            "POST",
            LIST,
            _listing(superuser=True),
            body=[1, 2],
        ),
        400,
    ),
    (
        Case(
            "post-if-none-match-star",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers={"If-None-Match": "*"},
        ),
        412,
    ),
    (
        Case(
            "post-if-none-match-other",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers={"If-None-Match": '"other"'},
        ),
        201,
    ),
    (
        Case(
            "post-if-none-match-current",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers=_with_list_etag("If-None-Match"),
        ),
        412,
    ),
    (
        Case(
            "post-if-match",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers=_with_list_etag("If-Match"),
        ),
        201,
    ),
    (
        Case(
            "post-if-match-paged",
            "POST",
            LIST + "?page_size=5000",
            ADMIN_LIST,
            body=BODY,
            headers=_with_list_etag("If-Match", [("page_size", ["5000"])]),
        ),
        201,
    ),
    (
        Case(
            "post-if-match-stale",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers={"If-Match": '"stale"'},
        ),
        412,
    ),
    (
        Case(
            "post-if-match-malformed",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers={"If-Match": "stale"},
        ),
        400,
    ),
    (
        Case(
            "post-if-match-star",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers={"If-Match": "*"},
        ),
        201,
    ),
    (
        Case(
            "post-if-unmodified-since",
            "POST",
            LIST,
            ADMIN_LIST,
            body=BODY,
            headers={"If-Unmodified-Since": http_date(SETUP_TIME.timestamp() - 60)},
        ),
        412,
    ),
    (
        Case(
            "post-if-match-past-the-last-page",
            "POST",
            LIST + "?page=99",
            ADMIN_LIST,
            body=BODY,
            headers={"If-Match": '"stale"'},
        ),
        404,
    ),
    (
        Case(
            "workflow-post-allowed",
            "POST",
            "{mount}workflow-notes/",
            _workflow_creator,
            body=dict(DRAFT),
        ),
        201,
    ),
    (
        Case(
            "workflow-post-refused",
            "POST",
            "{mount}workflow-notes/",
            _workflow_creator,
            body=dict(PUBLISHED),
        ),
        400,
    ),
    # The collection documents a list's Links name.
    *(
        (
            Case(
                f"{name}-{accept_id}",
                "GET",
                "{mount}" + f"{name}/partner-profiles/",
                headers={"Accept": accept},
            ),
            200,
        )
        for name in ("collections-json-schema", "collections-json-ld")
        for accept_id, accept in (("any", "*/*"), ("json", "application/json"))
    ),
    *(
        (Case(f"{name}-unknown", "GET", "{mount}" + f"{name}/no-such-type/"), 404)
        for name in ("collections-json-schema", "collections-json-ld")
    ),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in LIST_CASES],
)
def test_list_routes_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja


def test_list_links_name_the_collection_documents_of_the_serving_mount():
    drf, ninja = parity(Case("list-links", "GET", LIST, ADMIN_LIST))

    assert drf == ninja
    links = split_links(ninja.headers["Link"])
    assert links[:2] == [
        "<http://testserver{mount}collections-json-schema/partner-profiles/>; "
        'rel="describedby"; type="application/schema+json"',
        "<http://testserver{mount}collections-json-ld/partner-profiles/>; "
        'rel="http://www.w3.org/ns/json-ld#context"; type="application/ld+json"',
    ]
    assert links[2].startswith(f"<{HSR}>")


# What the harness normalizes away, compared directly: the HTTP Schema
# Resource a response links to, and Vary.


def _hsr_of(response):
    (link,) = [
        link for link in split_links(response["Link"]) if f'rel="{HSR_REL}"' in link
    ]
    return link[1 : link.index(">")]


def test_each_front_ends_hsr_links_to_its_own_routes(client):
    serve_both()
    _user(client, superuser=True)
    profile = PROFILE.store()
    rtype = registration.get_resource_type_for("partner-profiles")
    for front_end, other in (("ninja", "drf"), ("drf", "ninja")):
        mount = MOUNTS[front_end]
        response = client.get(f"{mount}partner-profiles/{profile.pk}/")
        assert response.status_code == 200, response.content
        document = client.get(_hsr_of(response))
        assert document.status_code == 200, document.content
        text = document.content.decode()
        assert f"{mount}json-schema/{rtype.schema.pk}/" in text, text
        assert f"{mount}json-ld/{rtype.context.pk}/" in text, text
        assert MOUNTS[other] not in text, text


def _varies(client, method, path, **kwargs):
    """The Vary of `method` `path` on each front end, by front end."""
    return {
        front_end: client.generic(method, path.replace("{mount}", mount), **kwargs).get(
            "Vary"
        )
        for front_end, mount in MOUNTS.items()
    }


@pytest.mark.parametrize("kind", [SCHEMA, PROFILE], ids=lambda kind: kind.slug)
def test_item_routes_vary_on_accept_alike(client, kind):
    serve_both()
    _user(client, superuser=True)
    item = kind.store()
    path = kind.path(item.pk)
    etag = quote_etag(item.etag)
    body = json.dumps(kind.body("a"))
    json_body = {"data": body, "content_type": "application/json"}
    asked = {
        "get": _varies(client, "GET", path),
        "get-json": _varies(
            client, "GET", path, headers={"Accept": "application/json"}
        ),
        "head": _varies(client, "HEAD", path),
        "missing": _varies(client, "GET", kind.path("999999999")),
        "not-modified": _varies(client, "GET", path, headers={"If-None-Match": etag}),
        "stale": _varies(
            client, "PUT", path, headers={"If-Match": '"stale"'}, **json_body
        ),
        "unconditional": _varies(client, "PUT", path, **json_body),
        "delete-stale": _varies(
            client, "DELETE", path, headers={"If-Match": '"stale"'}
        ),
        "patch": _varies(client, "PATCH", path, **json_body),
        "options": _varies(client, "OPTIONS", path),
    }
    # A PUT that writes, once on each front end.
    written = {}
    for front_end, mount in MOUNTS.items():
        current = quote_etag(Resource.objects.get(pk=item.pk).etag)
        response = client.put(
            path.replace("{mount}", mount),
            headers={"If-Match": current},
            **json_body,
        )
        assert response.status_code == 200, response.content
        written[front_end] = response.get("Vary")
    asked["put"] = written

    for name, varies in asked.items():
        assert varies["drf"] == varies["ninja"], (name, varies)
        # DRF negotiates among several renderers: every answer varies on
        # Accept (a document type's representation does depend on it).
        assert "Accept" in varies["drf"], (name, varies)


def test_list_routes_vary_on_accept_alike(client):
    serve_both()
    _user(client, superuser=True)
    PROFILE.store()
    json_body = {"data": json.dumps(BODY), "content_type": "application/json"}
    asked = {
        "get": _varies(client, "GET", LIST),
        "get-json": _varies(
            client, "GET", LIST, headers={"Accept": "application/json"}
        ),
        "head": _varies(client, "HEAD", LIST),
        "page-0": _varies(client, "GET", LIST + "?page=0"),
        "not-modified": _varies(
            client,
            "GET",
            LIST,
            headers={"If-Modified-Since": http_date(SETUP_TIME.timestamp() + 3600)},
        ),
        "filter-integer": _varies(client, "GET", "{mount}hooked-notes/?1=x"),
        "post": _varies(client, "POST", LIST, **json_body),
        "post-stale": _varies(
            client, "POST", LIST, headers={"If-Match": '"stale"'}, **json_body
        ),
        "post-failing-the-schema": _varies(
            client,
            "POST",
            LIST,
            data=json.dumps({"display_name": 1}),
            content_type="application/json",
        ),
        "put": _varies(client, "PUT", LIST, **json_body),
        **{
            f"{name}-{accept}": _varies(
                client,
                "GET",
                "{mount}" + f"{name}/{slug}/",
                headers={"Accept": accept},
            )
            for name in ("collections-json-schema", "collections-json-ld")
            for slug in ("partner-profiles", "no-such-type")
            for accept in ("*/*", "application/json")
        },
    }

    for name, varies in asked.items():
        assert varies["drf"] == varies["ninja"], (name, varies)
        assert "Accept" in varies["drf"], (name, varies)


def test_each_front_ends_list_hsr_links_to_its_own_routes(client):
    serve_both()
    _user(client, superuser=True)
    rtype = registration.get_resource_type_for("partner-profiles")
    for front_end, other in (("ninja", "drf"), ("drf", "ninja")):
        mount = MOUNTS[front_end]
        response = client.get(f"{mount}partner-profiles/")
        assert response.status_code == 200, response.content
        document = client.get(_hsr_of(response))
        assert document.status_code == 200, document.content
        text = document.content.decode()
        for target in (
            f"{mount}collections-json-schema/partner-profiles/",
            f"{mount}collections-json-ld/partner-profiles/",
            # The create's answer is the new resource's.
            f"{mount}json-schema/{rtype.schema.pk}/",
            f"{mount}json-ld/{rtype.context.pk}/",
        ):
            assert target in text, (target, text)
        assert MOUNTS[other] not in text, text


# OPTIONS: the type routes answer scrud's own OPTIONS (the core's
# `allowed_methods_for`), a CORS preflight a bare 204; the collection
# documents answer DRF's metadata.

#: The requesters of the OPTIONS cases: a role definition to hold in context
#: "a" (``None``: none), a superuser, or no login.
OPTIONS_REQUESTERS = {
    "admin": {"superuser": True},
    "reader": {"grants": [LIST_READER]},
    "nothing": {},
    "anonymous": {"login": False},
}
PREFLIGHT = {"Origin": "http://example.com", "Access-Control-Request-Method": "PUT"}


def _options_cases():
    cases = []
    for name, requester in OPTIONS_REQUESTERS.items():
        grants = requester.get("grants", [])
        superuser = requester.get("superuser", False)
        login = requester.get("login", True)
        cases.append(
            Case(
                f"options-list-{name}",
                "OPTIONS",
                LIST,
                _listing(*grants, superuser=superuser, login=login),
            )
        )
        for target, context, key in (
            ("readable", "a", "{item}"),
            ("hidden", "b", "{item}"),
            ("missing", "a", "999999999"),
            ("not-a-key", "a", "x"),
        ):
            cases.append(
                Case(
                    f"options-{target}-{name}",
                    "OPTIONS",
                    PROFILE.path(key),
                    PROFILE.setup(
                        *grants, context=context, superuser=superuser, login=login
                    ),
                )
            )
    for path in (LIST, PROFILE.path()):
        cases.append(
            Case(
                f"preflight-{'list' if path == LIST else 'item'}",
                "OPTIONS",
                path,
                PROFILE.setup(superuser=True),
                headers=PREFLIGHT,
            )
        )
    for name in ("collections-json-schema", "collections-json-ld"):
        for slug in ("partner-profiles", "no-such-type"):
            cases.append(
                Case(f"options-{name}-{slug}", "OPTIONS", "{mount}" + f"{name}/{slug}/")
            )
        document = "{mount}" + f"{name}/partner-profiles/"
        cases.extend(
            [
                Case(
                    f"options-{name}-json",
                    "OPTIONS",
                    document,
                    headers={"Accept": "application/json"},
                ),
                Case(f"preflight-{name}", "OPTIONS", document, headers=PREFLIGHT),
                *(
                    Case(f"{method.lower()}-{name}", method, document, body={})
                    for method in ("POST", "PUT", "PATCH", "DELETE")
                ),
            ]
        )
    return cases


@pytest.mark.parametrize("case", _options_cases(), ids=lambda case: case.id)
def test_options_answer_alike(case):
    drf, ninja = parity(case)

    assert drf == ninja


def test_options_answers_are_drfs():
    """What the OPTIONS cases answer on DRF (`test_options_answer_alike`
    compares ninja's with them): pinned, so that the corpus keeps covering
    each kind of answer."""
    answers = {}
    for case in _options_cases():
        drf, _ = parity(case)
        answers[case.id] = (drf.status, drf.headers.get("Allow"))
    every = "GET, PUT, DELETE, OPTIONS, HEAD"
    document = (200, "GET, HEAD, OPTIONS")
    refused = (405, "GET, HEAD, OPTIONS")
    assert answers == {
        "options-list-admin": (204, "GET, POST, OPTIONS, HEAD"),
        "options-readable-admin": (204, every),
        "options-hidden-admin": (204, every),
        "options-missing-admin": (404, None),
        "options-not-a-key-admin": (404, None),
        "options-list-reader": (204, "GET, OPTIONS, HEAD"),
        "options-readable-reader": (204, "GET, OPTIONS, HEAD"),
        "options-hidden-reader": (404, None),
        "options-missing-reader": (404, None),
        "options-not-a-key-reader": (404, None),
        **{
            f"options-{target}-nothing": (204, "OPTIONS")
            for target in ("list", "readable", "hidden", "missing", "not-a-key")
        },
        # The tests' policy for the anonymous grants partner profiles' POST.
        "options-list-anonymous": (204, "POST, OPTIONS"),
        **{
            f"options-{target}-anonymous": (204, "OPTIONS")
            for target in ("readable", "hidden", "missing", "not-a-key")
        },
        "preflight-list": (204, None),
        "preflight-item": (204, None),
        **{
            f"{case}-{name}{suffix}": answer
            for name in ("collections-json-schema", "collections-json-ld")
            for case, suffix, answer in (
                ("options", "-partner-profiles", document),
                ("options", "-no-such-type", document),
                ("options", "-json", document),
                ("preflight", "", document),
                ("post", "", refused),
                ("put", "", refused),
                ("patch", "", refused),
                ("delete", "", refused),
            )
        },
    }, answers


def test_options_missing_and_existing_answer_alike():
    """A requester granted nothing learns nothing of a key from OPTIONS: an
    existing item, a hidden one and a missing key answer alike, on both
    front ends."""

    def setup(context):
        def setup(client):
            item = PROFILE.store(context)
            _user(client)
            return {"item": item.pk}

        return setup

    existing = parity(Case("options-existing", "OPTIONS", PROFILE.path(), setup("a")))
    hidden = parity(Case("options-hidden", "OPTIONS", PROFILE.path(), setup("b")))
    missing = parity(
        Case("options-missing", "OPTIONS", PROFILE.path("999999999"), setup("a"))
    )

    for drf, ninja in (existing, hidden, missing):
        assert drf == ninja
    assert existing[0].status == 204, existing[0]
    assert existing[0].headers["Allow"] == "OPTIONS"
    assert existing == hidden == missing


def test_options_resolves_the_user_as_other_methods_do(client):
    """The ninja OPTIONS resolves its requester as every other method
    (``scoped_rbac.ninja.resolve_user``): through ``SCOPED_RBAC["NINJA_USER"]``
    when it is set, the session's user otherwise."""
    serve_both()
    admin = User.objects.create(username="admin", is_staff=True, is_superuser=True)
    item = PROFILE.store()
    url = f"{MOUNTS['ninja']}partner-profiles/{item.pk}/"
    every = "GET, PUT, DELETE, OPTIONS, HEAD"

    response = client.options(url)
    assert (response.status_code, response["Allow"]) == (204, "OPTIONS")
    mapped = {**settings.SCOPED_RBAC, "NINJA_USER": lambda request: admin}
    with override_settings(SCOPED_RBAC=mapped):
        response = client.options(url)
        list_response = client.options(f"{MOUNTS['ninja']}partner-profiles/")
    assert (response.status_code, response["Allow"]) == (204, every)
    assert list_response["Allow"] == "GET, POST, OPTIONS, HEAD"
    # The session's user, as on DRF.
    client.force_login(admin)
    for mount in MOUNTS.values():
        response = client.options(f"{mount}partner-profiles/{item.pk}/")
        assert (response.status_code, response["Allow"]) == (204, every)


# A computed type (``summaries``, computed by its registered ``compute``): its
# item route only, open to an authenticated requester (DRF's
# ``IsAuthenticated``), answered with the content's ETag and the type's
# schema and context Links; every other method a 405 (after authentication).

COMPUTED = "{mount}summaries/k1/"
ENCODED = "{mount}encoded-summaries/k1/"


def _computed_etag(keys):
    """The headers of a request carrying `If-None-Match` with the ETag of
    ``summaries/k1/`` as the user the setup logged in (the last) gets it."""
    user = User.objects.latest("pk")
    return {"If-None-Match": computed_etag({"key": "k1", "user": user.get_username()})}


def _admin(client):
    _user(client, superuser=True)
    return {}


def _no_grants(client):
    _user(client)
    return {}


COMPUTED_CASES = [
    (Case("computed-get-admin", "GET", COMPUTED, _admin), 200),
    (Case("computed-get-no-grants", "GET", COMPUTED, _no_grants), 200),
    (Case("computed-get-anonymous", "GET", COMPUTED), 401),
    (
        Case(
            "computed-get-json",
            "GET",
            COMPUTED,
            _admin,
            headers={"Accept": "application/json"},
        ),
        200,
    ),
    (Case("computed-head", "HEAD", COMPUTED, _admin), 200),
    (
        Case("computed-if-none-match", "GET", COMPUTED, _admin, headers=_computed_etag),
        304,
    ),
    (
        Case(
            "computed-head-if-none-match",
            "HEAD",
            COMPUTED,
            _admin,
            headers=_computed_etag,
        ),
        304,
    ),
    (
        Case(
            "computed-if-none-match-other",
            "GET",
            COMPUTED,
            _admin,
            headers={"If-None-Match": '"other"'},
        ),
        200,
    ),
    (
        Case(
            "computed-if-none-match-star",
            "GET",
            COMPUTED,
            _admin,
            headers={"If-None-Match": "*"},
        ),
        304,
    ),
    (Case("computed-options", "OPTIONS", COMPUTED, _admin), 200),
    (Case("computed-options-anonymous", "OPTIONS", COMPUTED), 401),
    (Case("preflight-computed", "OPTIONS", COMPUTED, _admin, headers=PREFLIGHT), 200),
    (Case("preflight-computed-anonymous", "OPTIONS", COMPUTED, headers=PREFLIGHT), 401),
    *(
        (Case(f"computed-{method.lower()}", method, COMPUTED, _admin, body={}), 405)
        for method in ("POST", "PUT", "PATCH", "DELETE")
    ),
    (Case("computed-put-anonymous", "PUT", COMPUTED, body={}), 401),
    (Case("computed-delete-anonymous", "DELETE", COMPUTED), 401),
    # Content that is not all JSON (a datetime with microseconds, a decimal,
    # a duration, a set), written as DRF writes it.
    (Case("computed-encoded", "GET", ENCODED, _admin), 200),
    (Case("computed-encoded-head", "HEAD", ENCODED, _admin), 200),
    (
        Case(
            "computed-encoded-if-none-match",
            "GET",
            ENCODED,
            _admin,
            headers={"If-None-Match": computed_etag(encode_summary(None, "k1"))},
        ),
        304,
    ),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in COMPUTED_CASES],
)
def test_computed_routes_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja


# A computed type's ``compute`` may raise ``PermissionDenied`` or ``Http404``
# (``refusing-summaries``, `tests.resource_types.refuse_summary`): DRF
# answers its message as the ``detail``, its own default without one.

REFUSING = "{mount}refusing-summaries/"
PERMISSION_DENIED = "You do not have permission to perform this action."

COMPUTE_REFUSAL_CASES = [
    (Case("computed-compute-403", "GET", REFUSING + "denied/", _admin), 403, "nope"),
    (
        Case("computed-compute-403-bare", "GET", REFUSING + "denied-bare/", _admin),
        403,
        PERMISSION_DENIED,
    ),
    (Case("computed-compute-404", "GET", REFUSING + "missing/", _admin), 404, "nope"),
    (
        Case("computed-compute-404-bare", "GET", REFUSING + "missing-bare/", _admin),
        404,
        "Not found.",
    ),
    (
        Case("computed-compute-404-head", "HEAD", REFUSING + "missing/", _admin),
        404,
        None,
    ),
]


@pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])
@pytest.mark.parametrize(
    "case, status, detail",
    [
        pytest.param(case, status, detail, id=case.id)
        for case, status, detail in COMPUTE_REFUSAL_CASES
    ],
)
def test_computed_refusals_answer_alike(case, status, detail, uniform):
    serve_both()
    setting = dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    with override_settings(SCOPED_RBAC=setting):
        drf, ninja = parity(case)

    assert drf.status == status, drf
    if detail is not None:
        assert json.loads(drf.body)["detail"] == detail, drf
    assert drf == ninja


# A ``compute``'s message as DRF takes it (``NotFound(*exc.args)``,
# ``PermissionDenied(*exc.args)``): an empty one is kept, and one that is
# not a string is the native body itself (a list or a dict, its leaves as
# strings) or its text; the problem's ``detail`` is then the status title.
# (the case, the status, DRF's native body, the problem's ``detail``)
COMPUTE_MESSAGE_CASES = [
    ("denied-empty", 403, {"detail": ""}, "Forbidden"),
    ("missing-empty", 404, {"detail": ""}, "Not Found"),
    ("denied-dict", 403, {"key": "x"}, "Forbidden"),
    (
        "missing-dict",
        404,
        {"key": "x", "nested": ["1", {"deep": "None"}]},
        "Not Found",
    ),
    ("missing-list", 404, ["x", "2"], "Not Found"),
    ("missing-number", 404, {"detail": "42"}, "42"),
    ("denied-coded", 403, {"detail": "nope"}, "nope"),
]


@pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])
@pytest.mark.parametrize(
    "key, status, native, detail",
    COMPUTE_MESSAGE_CASES,
    ids=[key for key, *_ in COMPUTE_MESSAGE_CASES],
)
def test_computed_refusals_of_any_message_answer_alike(
    key, status, native, detail, uniform
):
    serve_both()
    setting = dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    with override_settings(SCOPED_RBAC=setting):
        drf, ninja = parity(
            Case(f"computed-{key}", "GET", REFUSING + key + "/", _admin)
        )

    assert drf.status == status, drf
    if uniform:
        assert json.loads(drf.body)["detail"] == detail, drf
    else:
        assert json.loads(drf.body) == native, drf
    assert drf == ninja


def test_computed_links_name_the_documents_of_the_serving_mount():
    drf, ninja = parity(Case("computed-links", "GET", COMPUTED, _admin))

    assert drf == ninja
    rtype = registration.get_resource_type_for("summaries")
    assert split_links(ninja.headers["Link"]) == [
        f"<http://testserver{{mount}}json-schema/{rtype.schema.pk}/>; "
        'rel="describedby"; type="application/schema+json"',
        f"<http://testserver{{mount}}json-ld/{rtype.context.pk}/>; "
        'rel="http://www.w3.org/ns/json-ld#context"; type="application/ld+json"',
    ]


# The service catalog (``services/``): GET (HEAD is DRF's api_view's 405),
# OPTIONS, open to everyone. The catalog lists each type's list URL, on the
# serving mount.

SERVICES = "{mount}services/"

SERVICES_CASES = [
    (Case("services-options", "OPTIONS", SERVICES), 204),
    (Case("services-options-admin", "OPTIONS", SERVICES, _admin), 204),
    (Case("preflight-services", "OPTIONS", SERVICES, headers=PREFLIGHT), 204),
    (
        Case(
            "services-malformed-if-none-match",
            "GET",
            SERVICES,
            headers={"If-None-Match": "other"},
        ),
        400,
    ),
    *(
        (Case(f"services-{method.lower()}", method, SERVICES, body={}), 405)
        for method in ("POST", "PUT", "PATCH", "DELETE")
    ),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in SERVICES_CASES],
)
def test_services_routes_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja


def _ninja_serves(url):
    """Whether `url` (a normalized list URL of the catalog) is served by the
    ninja API."""
    path = url.removeprefix("http://testserver").replace("{mount}", MOUNTS["ninja"])
    try:
        return resolve(path).namespace == "scrud-ninja"
    except Resolver404:
        return False


def _catalog(exchange, front_end):
    """The catalog `exchange` (a normalized ``services/`` GET) served, its
    URLs on `front_end`'s mount again, in order."""
    return [
        (type_uri, url.replace("{mount}", MOUNTS[front_end]))
        for type_uri, url in json.loads(exchange.body).items()
    ]


def test_services_differ_only_where_the_serving_mount_does():
    """The two catalogs cannot answer alike byte for byte, so this asserts
    exactly how they differ. A catalog lists absolute URLs, which name the
    serving mount, and its ETag is a hash of the catalog served
    (`ScrudServices.etag_of`): the two ETags differ as the URLs do, and no
    normalization of the harness can equate two hashes. Each front end
    serves every type the catalog lists (the UI's types too, which the
    ninja API serves since R3 was lifted). So: each lists every type, in
    the same order, each at the serving mount (alike once normalized); each
    ETag the hash of its own catalog; every other header alike."""
    drf, ninja = parity(Case("services", "GET", SERVICES))

    assert drf.status == ninja.status == 200, drf
    drf_catalog, ninja_catalog = _catalog(drf, "drf"), _catalog(ninja, "ninja")
    assert [uri for uri, _ in drf_catalog] == [uri for uri, _ in ninja_catalog]
    normalized_drf = json.loads(drf.body)
    assert normalized_drf == json.loads(ninja.body)
    for (type_uri, drf_url), (_, ninja_url) in zip(
        drf_catalog, ninja_catalog, strict=True
    ):
        assert _ninja_serves(normalized_drf[type_uri]), type_uri
        assert ninja_url == drf_url.replace(MOUNTS["drf"], MOUNTS["ninja"])
    # The UI's types among them.
    listed = {uri for uri, _ in drf_catalog}
    for type_uri in (UI_COMPONENT_TYPE_URI, UI_BRANCH_VERSION_TYPE_URI):
        assert type_uri in listed, listed
    for exchange, catalog in ((drf, drf_catalog), (ninja, ninja_catalog)):
        assert exchange.headers["ETag"] == quote_etag(
            ScrudServices.etag_of(dict(catalog))
        )
    differing = {"ETag", "Content-Length"}
    assert {k: v for k, v in drf.headers.items() if k not in differing} == {
        k: v for k, v in ninja.headers.items() if k not in differing
    }


def test_services_if_none_match_answers_alike(client):
    """A GET naming the catalog's ETag (each front end's own) is a 304, alike
    on both but for that ETag (`test_services_differ_only_where_the_serving_mount_does`);
    one naming any (``*``) too."""
    serve_both()
    answers = {}
    for mount in MOUNTS.values():
        url = SERVICES.replace("{mount}", mount)
        etag = client.get(url)["ETag"]
        for name, header in (("own", etag), ("any", "*")):
            response = client.get(url, headers={"If-None-Match": header})
            exchange = normalized(response, mount, {})
            assert exchange.status == 304, exchange
            assert exchange.headers.pop("ETag") == etag
            answers.setdefault(name, []).append(exchange)

    for drf, ninja in answers.values():
        assert drf == ninja


def _head_of(client, mount, path):
    """A HEAD of `path` on `mount`, normalized, its Content-Length dropped (it
    counts a body the HEAD leaves out), and that Content-Length."""
    response = client.head(path.replace("{mount}", mount))
    length = response.get("Content-Length")
    if length is not None:
        del response["Content-Length"]
    return normalized(response, mount, {}), length


def test_services_head_is_refused_alike(client):
    # DRF's api_view serves only the methods it lists: not HEAD.
    serve_both()
    drf, ninja = (_head_of(client, mount, SERVICES) for mount in MOUNTS.values())

    assert drf[0].status == 405, drf
    assert drf == ninja


# The role routes (scoped-rbac's own: ``roles/``, ``role-assignments/``,
# ``user-rbac-policy/``), served by both front ends at the mount's root.

ROLE_CASES = [
    (Case("roles-get-admin", "GET", "{mount}roles/", _admin), 200),
    (Case("roles-get-anonymous", "GET", "{mount}roles/"), 401),
    (
        Case("role-assignments-get-admin", "GET", "{mount}role-assignments/", _admin),
        200,
    ),
    (
        Case("user-rbac-policy-get-admin", "GET", "{mount}user-rbac-policy/", _admin),
        200,
    ),
]

#: Where scoped-rbac serves its schemas and contexts in `tests.parity_urls`:
#: ``scoped_rbac.semantic_urls``, included once (``scrud_django.drf.urls``, under
#: the DRF mount), which both front ends link to.
SEMANTIC = f"http://testserver{MOUNTS['drf']}semantic/"


def _semantic_links_of_the_drf_mount(exchange):
    """`exchange` (a ninja one) with its Links to scoped-rbac's semantic
    documents (`SEMANTIC`) normalized as the DRF exchange's are: both front
    ends link to the one place serving them, which the harness normalizes
    on the DRF mount only."""
    if "Link" not in exchange.headers:
        return exchange
    link = exchange.headers["Link"].replace(
        SEMANTIC, "http://testserver{mount}semantic/"
    )
    return Exchange(exchange.status, {**exchange.headers, "Link": link}, exchange.body)


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in ROLE_CASES],
)
def test_role_routes_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == _semantic_links_of_the_drf_mount(ninja)


def test_computed_and_services_vary_on_accept_alike(client):
    serve_both()
    admin = _user(client, superuser=True)
    etag = computed_etag({"key": "k1", "user": admin.get_username()})
    json_body = {"data": "{}", "content_type": "application/json"}
    asked = {
        "computed-get": _varies(client, "GET", COMPUTED),
        "computed-head": _varies(client, "HEAD", COMPUTED),
        "computed-get-json": _varies(
            client, "GET", COMPUTED, headers={"Accept": "application/json"}
        ),
        "computed-not-modified": _varies(
            client, "GET", COMPUTED, headers={"If-None-Match": etag}
        ),
        "computed-options": _varies(client, "OPTIONS", COMPUTED),
        "computed-put": _varies(client, "PUT", COMPUTED, **json_body),
        "services-get": _varies(client, "GET", SERVICES),
        "services-not-modified": _varies(
            client, "GET", SERVICES, headers={"If-None-Match": "*"}
        ),
        "services-malformed": _varies(
            client, "GET", SERVICES, headers={"If-None-Match": "x"}
        ),
        "services-options": _varies(client, "OPTIONS", SERVICES),
        "services-post": _varies(client, "POST", SERVICES, **json_body),
        "services-head": _varies(client, "HEAD", SERVICES),
    }
    client.logout()
    asked["computed-anonymous"] = _varies(client, "GET", COMPUTED)
    asked["computed-put-anonymous"] = _varies(client, "PUT", COMPUTED, **json_body)

    for name, varies in asked.items():
        assert varies["drf"] == varies["ninja"], (name, varies)


def test_preflights_vary_alike(client):
    # A scrudful route's CORS preflight is scrudful's bare 204, answered
    # before DRF's view (no Vary); the others are their DRF view's answer.
    serve_both()
    _user(client, superuser=True)
    item = PROFILE.store()
    varies = {
        path: _varies(client, "OPTIONS", path, headers=PREFLIGHT)
        for path in (
            PROFILE.path(item.pk),
            PROFILE.path("999999999"),
            LIST,
            SERVICES,
            COMPUTED,
            COLLECTION_SCHEMA,
            "{mount}collections-json-ld/partner-profiles/",
        )
    }

    for path, vary in varies.items():
        assert vary["drf"] == vary["ninja"], (path, vary)
    for path in (PROFILE.path(item.pk), LIST, SERVICES):
        assert varies[path]["drf"] is None, (path, varies[path])


def _refusing_hook(request):
    """A ``SCOPED_RBAC["NINJA_USER"]`` hook refusing the request's credentials."""
    raise AuthenticationError()


@pytest.mark.parametrize(
    "path",
    [
        "{mount}partner-profiles/",
        "{mount}collections-json-schema/partner-profiles/",
        "{mount}collections-json-ld/partner-profiles/",
        COMPUTED,
        SERVICES,
    ],
)
def test_options_refuses_a_requester_failing_authentication(client, path):
    """Every ninja OPTIONS resolves its requester
    (``scoped_rbac.ninja.resolve_user``), as DRF authenticates every OPTIONS:
    a ``NINJA_USER`` hook refusing the credentials refuses it (401), as DRF
    refuses credentials its authentication fails."""
    serve_both()
    _user(client, superuser=True)
    url = path.replace("{mount}", MOUNTS["ninja"])
    # Answered without the hook: it is the hook that refuses.
    assert client.options(url).status_code in (200, 204)
    refusing = {**settings.SCOPED_RBAC, "NINJA_USER": _refusing_hook}
    with override_settings(SCOPED_RBAC=refusing):
        ninja = front_ends.exchange(client, "ninja", "OPTIONS", path)

    assert ninja.status == 401, ninja
    assert json.loads(ninja.body)["code"] == "not_authenticated", ninja
    drf = front_ends.exchange(
        Client(), "drf", "OPTIONS", path, headers=REFUSED_CREDENTIALS
    )
    # Refused by different mechanisms (`Case.drf_alone_reads_the_session`).
    assert excusing_drfs_session_vary(drf, ninja) == ninja


#: Credentials each front end refuses: a ``NINJA_USER`` hook raising ninja's
#: ``AuthenticationError`` (ninja; DRF reads no such hook) and Basic
#: credentials of no user (DRF; ninja authenticates no Basic credentials).
REFUSED_CREDENTIALS = {"Authorization": "Basic bm86bm8="}

FAILING_CREDENTIALS_CASES = [
    Case(
        f"failing-credentials-{method.lower()}-{name}",
        method,
        "{mount}" + path,
        headers=REFUSED_CREDENTIALS,
        # DRF's authentication reads the session before the Basic credentials
        # fail (``Vary: Cookie``); ninja's hook refuses before the session is
        # read: `parity` asserts that this is the only difference of Vary.
        drf_alone_reads_the_session=True,
    )
    for method, name, path in (
        # Methods the route does not serve: refused before the 405.
        ("HEAD", "services", "services/"),
        ("PATCH", "services", "services/"),
        ("PATCH", "collection-schema", "collections-json-schema/partner-profiles/"),
        ("PATCH", "collection-context", "collections-json-ld/partner-profiles/"),
        ("PATCH", "roles", "roles/"),
        ("PATCH", "role-assignments", "role-assignments/"),
        ("PUT", "user-rbac-policy", "user-rbac-policy/"),
        ("PATCH", "type-list", "partner-profiles/"),
        ("PUT", "computed", "summaries/k1/"),
        # Methods it serves.
        ("GET", "services", "services/"),
        ("GET", "type-list", "partner-profiles/"),
        ("OPTIONS", "type-list", "partner-profiles/"),
        ("GET", "roles", "roles/"),
        ("GET", "user-rbac-policy", "user-rbac-policy/"),
        ("GET", "collection-schema", "collections-json-schema/partner-profiles/"),
        ("OPTIONS", "services", "services/"),
        ("OPTIONS", "roles", "roles/"),
        ("OPTIONS", "role-assignments", "role-assignments/"),
        ("OPTIONS", "user-rbac-policy", "user-rbac-policy/"),
        ("OPTIONS", "collection-schema", "collections-json-schema/partner-profiles/"),
        ("OPTIONS", "computed", "summaries/k1/"),
    )
]


@pytest.mark.parametrize("case", FAILING_CREDENTIALS_CASES, ids=lambda case: case.id)
def test_failing_credentials_are_refused_alike(case):
    serve_both()
    refusing = {**settings.SCOPED_RBAC, "NINJA_USER": _refusing_hook}
    with override_settings(SCOPED_RBAC=refusing):
        drf, ninja = parity(case)

    assert drf.status == 401, drf
    assert drf == ninja


def test_role_routes_vary_alike(client):
    serve_both()
    paths = ("{mount}roles/", "{mount}role-assignments/", "{mount}user-rbac-policy/")
    asked = {}
    for login in ("anonymous", "admin"):
        if login == "admin":
            _user(client, superuser=True)
        for path in paths:
            for method in ("GET", "OPTIONS"):
                asked[(login, method, path)] = _varies(client, method, path)
            asked[(login, "preflight", path)] = _varies(
                client, "OPTIONS", path, headers=PREFLIGHT
            )

    for name, varies in asked.items():
        assert varies["drf"] == varies["ninja"], (name, varies)


# Uniform errors off (SCOPED_RBAC["UNIFORM_ERRORS"]) for a request: each front
# end reads it per request, so an API built with it on answers natively.

WRITER = {"http.GET": [PROFILES], "http.PUT": [PROFILES]}
UNIFORM_CASES = [
    Case(
        "stale-if-match",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body=PROFILE.body("a"),
        headers={"If-Match": '"stale"'},
    ),
    Case(
        "without-if-match",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body={"name": "y"},
    ),
    Case(
        "malformed-if-match",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body=PROFILE.body("a"),
        headers={"If-Match": "stale"},
    ),
    Case(
        "document-stale-if-match",
        "PUT",
        SCHEMA.path(),
        SCHEMA.setup(superuser=True),
        body=SCHEMA.body("a"),
        headers={"If-Match": '"stale"'},
    ),
    Case(
        "not-an-object",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(superuser=True),
        body=[1],
        headers=_etag("item"),
    ),
    Case(
        "failing-the-schema",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body={"rbac_context": "a"},
        headers=_etag("item"),
    ),
    Case(
        "not-json",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body="{x",
        headers=_etag("item"),
    ),
    Case(
        "not-a-json-media-type",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body=b"x",
        headers=lambda keys: {"Content-Type": "text/plain", **_etag("item")(keys)},
    ),
    Case("patch", "PATCH", PROFILE.path(), PROFILE.setup(WRITER), body={}),
    Case("forbidden", "GET", PROFILE.path(), PROFILE.setup()),
    Case("missing", "GET", PROFILE.path("999999999"), PROFILE.setup(superuser=True)),
    Case("anonymous", "GET", PROFILE.path(), PROFILE.setup(login=False)),
    Case(
        "not-modified",
        "GET",
        PROFILE.path(),
        PROFILE.setup(superuser=True),
        headers=lambda keys: {
            "If-None-Match": quote_etag(Resource.objects.get(pk=keys["item"]).etag)
        },
    ),
    *(
        case
        for case, _ in LIST_CASES
        if case.id
        in {
            "list-page-0",
            "list-anonymous",
            "list-item-grant-only",
            "list-if-match-stale",
            "list-filter-integer",
            "list-filter-nul",
            "post-failing-the-schema",
            "post-not-an-object",
            "post-not-json",
            "post-if-none-match-star",
            "post-if-match-malformed",
            "collections-json-schema-unknown",
            "collections-json-ld-unknown",
        }
    ),
    *(
        case
        for case in _options_cases()
        if case.id in {"put-collections-json-schema", "delete-collections-json-ld"}
    ),
    *(
        case
        for case, _ in [*COMPUTED_CASES, *SERVICES_CASES]
        if case.id
        in {
            "computed-get-anonymous",
            "computed-options-anonymous",
            "computed-put",
            "computed-put-anonymous",
            "services-malformed-if-none-match",
            "services-post",
        }
    ),
]

# scrud's own errors (a schema's) are problem details either way.
OWN_ERRORS = {"failing-the-schema", "post-failing-the-schema"}


@pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])
@pytest.mark.parametrize("case", UNIFORM_CASES, ids=lambda case: case.id)
def test_errors_follow_uniform_errors_per_request_alike(case, uniform):
    # The ninja API is built (with uniform errors on, the tests' setting)
    # before the setting changes.
    serve_both()
    setting = dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    with override_settings(SCOPED_RBAC=setting):
        drf, ninja = parity(case)

    assert drf == ninja
    if drf.status >= 400 and case.id not in OWN_ERRORS:
        expected = "application/problem+json" if uniform else "application/json"
        assert drf.headers["Content-Type"] == expected, drf


# DRF negotiates the response's renderer first (``initial()``), every method
# alike: an Accept none of the route's renderers serves is its 406, and a
# format override none of them has its 404, before anything else; a
# scrudful route's CORS preflight is answered before (204). The renderer it
# selects decides a document's media type (``q`` is not weighed).

XML = {"Accept": "application/xml"}
COLLECTION_SCHEMA = "{mount}collections-json-schema/partner-profiles/"


def _xml_with_etag(keys):
    return {**XML, **_etag("item")(keys)}


NOT_ACCEPTABLE_CASES = [
    Case("xml-item-get", "GET", PROFILE.path(), PROFILE.setup(WRITER), headers=XML),
    Case(
        "xml-item-get-anonymous",
        "GET",
        PROFILE.path(),
        PROFILE.setup(login=False),
        headers=XML,
    ),
    Case(
        "xml-item-missing",
        "GET",
        PROFILE.path("999999999"),
        PROFILE.setup(superuser=True),
        headers=XML,
    ),
    Case(
        "xml-item-put",
        "PUT",
        PROFILE.path(),
        PROFILE.setup(WRITER),
        body=PROFILE.body("a"),
        headers=_xml_with_etag,
    ),
    Case(
        "xml-item-delete",
        "DELETE",
        PROFILE.path(),
        PROFILE.setup(superuser=True),
        headers=_xml_with_etag,
    ),
    Case(
        "xml-item-patch",
        "PATCH",
        PROFILE.path(),
        PROFILE.setup(superuser=True),
        body={},
        headers=XML,
    ),
    Case(
        "xml-item-options",
        "OPTIONS",
        PROFILE.path(),
        PROFILE.setup(superuser=True),
        headers=XML,
    ),
    Case(
        "xml-item-preflight",
        "OPTIONS",
        PROFILE.path(),
        PROFILE.setup(superuser=True),
        headers={**XML, **PREFLIGHT},
    ),
    Case("xml-list-get", "GET", LIST, _listing(superuser=True), headers=XML),
    Case(
        "xml-list-post",
        "POST",
        LIST,
        _listing(superuser=True),
        body={"name": "n", "rbac_context": "a"},
        headers=XML,
    ),
    Case("xml-list-options", "OPTIONS", LIST, _listing(superuser=True), headers=XML),
    Case(
        "xml-document-get",
        "GET",
        SCHEMA.path(),
        SCHEMA.setup(superuser=True),
        headers=XML,
    ),
    Case(
        "xml-document-put",
        "PUT",
        SCHEMA.path(),
        SCHEMA.setup(superuser=True),
        body=SCHEMA.body("a"),
        headers=_xml_with_etag,
    ),
    Case("xml-collection-get", "GET", COLLECTION_SCHEMA, headers=XML),
    Case("xml-collection-head", "HEAD", COLLECTION_SCHEMA, headers=XML),
    Case(
        "xml-collection-unknown",
        "GET",
        "{mount}collections-json-ld/no-such-type/",
        headers=XML,
    ),
    Case("xml-collection-options", "OPTIONS", COLLECTION_SCHEMA, headers=XML),
    Case(
        "xml-collection-preflight",
        "OPTIONS",
        COLLECTION_SCHEMA,
        headers={**XML, **PREFLIGHT},
    ),
    Case("xml-collection-post", "POST", COLLECTION_SCHEMA, body={}, headers=XML),
    Case("xml-computed-get", "GET", COMPUTED, _admin, headers=XML),
    Case("xml-computed-get-anonymous", "GET", COMPUTED, headers=XML),
    Case("xml-computed-put", "PUT", COMPUTED, _admin, body={}, headers=XML),
    Case("xml-computed-put-anonymous", "PUT", COMPUTED, body={}, headers=XML),
    Case("xml-computed-options", "OPTIONS", COMPUTED, _admin, headers=XML),
    Case(
        "xml-computed-preflight",
        "OPTIONS",
        COMPUTED,
        _admin,
        headers={**XML, **PREFLIGHT},
    ),
    Case("xml-services-get", "GET", SERVICES, headers=XML),
    Case("xml-services-post", "POST", SERVICES, body={}, headers=XML),
    Case("xml-services-options", "OPTIONS", SERVICES, headers=XML),
    Case("xml-services-preflight", "OPTIONS", SERVICES, headers={**XML, **PREFLIGHT}),
    # A format override none of the route's renderers has: 404.
    Case(
        "format-unknown-item",
        "GET",
        PROFILE.path() + "?format=xml",
        PROFILE.setup(superuser=True),
    ),
    Case(
        "format-unknown-document",
        "GET",
        SCHEMA.path() + "?format=ld-json",
        SCHEMA.setup(superuser=True),
    ),
    Case("format-unknown-collection", "GET", COLLECTION_SCHEMA + "?format=html"),
    Case("format-unknown-computed", "GET", COMPUTED + "?format=xml", _admin),
    Case("format-unknown-services", "GET", SERVICES + "?format=html"),
    # Formats the route's renderers have.
    Case(
        "format-json-document",
        "GET",
        SCHEMA.path() + "?format=json",
        SCHEMA.setup(superuser=True),
    ),
    Case(
        "format-own-document",
        "GET",
        SCHEMA.path() + "?format=schema-json",
        SCHEMA.setup(superuser=True),
    ),
    Case("format-json-collection", "GET", COLLECTION_SCHEMA + "?format=json"),
    Case(
        "format-xml-json-collection",
        "GET",
        COLLECTION_SCHEMA + "?format=json",
        headers=XML,
    ),
    # Accepts DRF reads in its own way.
    *(
        Case(f"accept-{name}-{kind}", "GET", path, setup, headers={"Accept": accept})
        for name, accept in (
            ("empty", ""),
            ("image-any", "image/*"),
            ("any-q-0", "*/*;q=0"),
            ("json-q-0", "application/json;q=0"),
            (
                "document-lower-q",
                "application/schema+json;q=0.1, application/json;q=0.5",
            ),
            ("document-with-a-parameter", "application/schema+json; x=1"),
            ("any-json", "*/json"),
            ("xml-then-any", "application/xml, */*;q=0.1"),
        )
        for kind, path, setup in (
            ("document", SCHEMA.path(), SCHEMA.setup(superuser=True)),
            ("collection", COLLECTION_SCHEMA, lambda client: {}),
            ("item", PROFILE.path(), PROFILE.setup(superuser=True)),
        )
    ),
]

# The cases DRF answers 406.
NOT_ACCEPTED = (
    {
        case.id
        for case in NOT_ACCEPTABLE_CASES
        if case.id.startswith("xml-")
        and case.id not in {"xml-item-preflight", "xml-services-preflight"}
    }
    | {
        f"accept-{name}-{kind}"
        for name in ("empty", "image-any")
        for kind in ("document", "collection", "item")
    }
    | {
        # The format's renderer does not serve what the Accept asks.
        "format-xml-json-collection",
        # A plain type's item has no schema renderer.
        "accept-document-with-a-parameter-item",
    }
)


@pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])
@pytest.mark.parametrize("case", NOT_ACCEPTABLE_CASES, ids=lambda case: case.id)
def test_negotiation_answers_alike(case, uniform):
    serve_both()
    setting = dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    with override_settings(SCOPED_RBAC=setting):
        drf, ninja = parity(case)

    assert drf == ninja
    if case.id in NOT_ACCEPTED:
        assert drf.status == 406, drf
    elif case.id.startswith("format-unknown-"):
        assert drf.status == 404, drf
    else:
        assert drf.status < 400, drf


# The parameters of the accepted media range reach DRF's JSON renderers:
# ``indent`` pretty-prints (clamped to 0-8, 0 or a non-integer compact).

INDENTED = {"Accept": "application/json; indent=4"}


def _indent_cases():
    cases = [
        (Case("indent-item", "GET", PROFILE.path(), PROFILE.setup(WRITER)), INDENTED),
        (Case("indent-list", "GET", LIST, ADMIN_LIST), INDENTED),
        (Case("indent-collection-schema", "GET", COLLECTION_SCHEMA), INDENTED),
        (Case("indent-computed", "GET", COMPUTED, _admin), INDENTED),
        (
            Case("indent-computed-refused", "GET", REFUSING + "denied/", _admin),
            INDENTED,
        ),
        (
            Case("indent-item-missing", "GET", PROFILE.path("999"), PROFILE.setup()),
            INDENTED,
        ),
        (
            Case(
                "indent-item-anonymous",
                "GET",
                PROFILE.path(),
                PROFILE.setup(login=False),
            ),
            INDENTED,
        ),
        (
            Case(
                "indent-item-put",
                "PUT",
                PROFILE.path(),
                PROFILE.setup(WRITER),
                body=PROFILE.body("a"),
                headers=lambda keys: {**INDENTED, **_etag("item")(keys)},
            ),
            None,
        ),
        (
            Case(
                "indent-schema-document",
                "GET",
                SCHEMA.path(),
                SCHEMA.setup({"http.GET": [JSON_SCHEMA]}),
            ),
            {"Accept": "application/schema+json; indent=2"},
        ),
    ]
    for name, accept in (
        ("any", "*/*; indent=2"),
        ("application-any", "application/*; indent=3"),
        ("zero", "application/json; indent=0"),
        ("negative", "application/json; indent=-2"),
        ("over", "application/json; indent=20"),
        ("not-an-integer", "application/json; indent=x"),
        ("quoted", 'application/json; indent="5"'),
        ("q", "application/json; q=0.5; indent=1"),
    ):
        cases.append(
            (
                Case(f"indent-{name}", "GET", PROFILE.path(), PROFILE.setup(WRITER)),
                {"Accept": accept},
            )
        )
    cases.append(
        (
            Case(
                "indent-schema-document-missing",
                "GET",
                SCHEMA.path("999"),
                SCHEMA.setup({"http.GET": [JSON_SCHEMA]}),
            ),
            {"Accept": "application/schema+json; indent=2"},
        )
    )
    # Every error case of uniform errors, indented.
    cases.extend(
        (dataclasses.replace(case, id=f"indent-{case.id}"), INDENTED)
        for case in UNIFORM_CASES
    )
    return [
        dataclasses.replace(case, headers=_with(case.headers, headers))
        for case, headers in cases
    ]


def _with(own, headers):
    """A case's headers `own` (a mapping, or a callable of its setup's keys)
    with `headers` (``None``: none) over them."""
    if headers is None:
        return own
    if own is None:
        return headers

    def merged(keys):
        return {**(own(keys) if callable(own) else own), **headers}

    return merged


@pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])
@pytest.mark.parametrize("case", _indent_cases(), ids=lambda case: case.id)
def test_accept_parameters_answer_alike(case, uniform):
    serve_both()
    setting = dict(settings.SCOPED_RBAC, UNIFORM_ERRORS=uniform)
    with override_settings(SCOPED_RBAC=setting):
        drf, ninja = parity(case)

    assert drf == ninja
    if case.id in {"indent-item", "indent-list", "indent-collection-schema"}:
        assert drf.body.startswith("{\n    "), drf


def test_services_indent_alike():
    # The catalogs differ where the serving mount does
    # (`test_services_differ_only_where_the_serving_mount_does`): each is
    # indented as DRF indents it, its other headers alike.
    drf, ninja = parity(Case("indent-services", "GET", SERVICES, headers=INDENTED))

    for exchange in (drf, ninja):
        assert exchange.status == 200, exchange
        assert exchange.body == json.dumps(
            json.loads(exchange.body), indent=4, separators=(",", ": ")
        ), exchange
    differing = {"ETag", "Content-Length"}
    assert {k: v for k, v in drf.headers.items() if k not in differing} == {
        k: v for k, v in ninja.headers.items() if k not in differing
    }


def test_negotiation_refusals_vary_on_accept_alike(client):
    serve_both()
    _user(client, superuser=True)
    item = PROFILE.store()
    for method, path in (
        ("GET", PROFILE.path(item.pk)),
        ("PATCH", PROFILE.path(item.pk)),
        ("GET", LIST),
        ("GET", COLLECTION_SCHEMA),
        ("GET", COMPUTED),
        ("GET", SERVICES),
        ("OPTIONS", SERVICES),
    ):
        varies = _varies(client, method, path, headers=XML)
        assert varies["drf"] == varies["ninja"], (method, path, varies)


@pytest.mark.parametrize(
    "method, path",
    [
        (method, "{mount}" + path)
        for method in ("POST", "PUT")
        for path in (
            "collections-json-schema/partner-profiles/",
            "collections-json-ld/partner-profiles/",
            "services/",
            "summaries/k1/",
        )
    ],
)
def test_csrf_refusals_answer_alike(method, path):
    # A session user's unsafe request without a CSRF token, on the routes
    # whose answers carry their DRF view's Allow: refused (403) before the
    # 405, with that Allow (follow-up ninja-allow-of-entry-refusals).
    serve_both()
    client = Client(enforce_csrf_checks=True)
    _user(client, superuser=True)

    drf, ninja = (
        front_ends.exchange(client, front_end, method, path, body={})
        for front_end in MOUNTS
    )

    assert drf.status == 403, drf
    assert "CSRF Failed" in drf.body, drf
    assert drf.headers.get("Allow"), drf
    assert drf == ninja


# The UI resource types and the studio's computed types: both front ends
# serve them through their hooks (`scrud_django.ui.hooks.UI_TYPE_OPTIONS`,
# `scrud_django.ui.studio.computed.studio_computed_type_specs`). A setup
# writes through the core (`_ui_setup`), as a superuser, so that the hooks
# store what an API write would (a branch, its versions); every resource it
# stores is named, the first by the name its write gave, the rest ``s1``,
# ``s2`` ... in key order (versions recorded by the hooks included), so that
# their keys, which differ between the runs on a database server, are
# replaced in the answers. A list case's resources keep keys of their own
# (`_rekeyed`), which the list's ETag hashes.

WIP_BRANCH = {"name": "wip", "rbac_context": "alice", "parent": "main"}
UI_PUSH = {
    "source": "wip",
    "target": "main",
    "restore": None,
    "state": "applied",
    "rbac_context": "",
}


def _ui_component(**fields):
    return {
        "name": "todo-row",
        "engine": "django",
        "mode": "view",
        "template": "<b>{{ value }}</b>",
        "rbac_context": "",
        **fields,
    }


def _ui_stylesheet(**fields):
    return {
        "name": "theme",
        "rules": [{"select": "array", "component": "todo-row"}],
        "rbac_context": "",
        **fields,
    }


def _core_create(author, slug, body):
    """`body` created as `slug` by `author` through the core, as an API's
    POST creates it (its hooks run)."""
    from django.db import transaction
    from django.test import RequestFactory

    from scrud_django.core import writes
    from scrud_django.core.types import requirement_for

    request = RequestFactory().post("/")
    request.user = author
    resource_type = registration.get_resource_type_for(slug)
    using = registration.write_db()
    with transaction.atomic(using=using):
        return writes.create(
            request,
            resource_type,
            body,
            requirement=requirement_for(resource_type),
            using=using,
        )


def _stored_branch(name):
    from scrud_django.ui.branches import UI_BRANCH_TYPE_URI

    return Resource.objects.get(
        resource_type__type_uri=UI_BRANCH_TYPE_URI, content__name=name
    )


def _ui_setup(
    *writes, grants=(), superuser=True, login=True, rekeyed=None, versions=False
):
    """A setup making each of `writes` (``(name, slug, body)``: `body`
    created as `slug` through the core by a superuser, ``name`` its key's
    name; ``(name, None, branch)``: the stored branch `branch` named so),
    then logging in a user holding `grants` (each ``(definition, context)``),
    else a superuser (unless not `superuser`: a user holding nothing), unless
    not `login`. With `versions`, main's versions are named ``v<number>``.
    Every other resource it stored is named ``s1``, ``s2`` ... With
    `rekeyed` (a type's slug), its resources are stored again with keys of
    their own first (`_rekeyed`)."""

    def setup(client):
        before = set(Resource.objects.values_list("pk", flat=True))
        author = User.objects.create(
            username="ui-author", is_staff=True, is_superuser=True
        )
        keys = {}
        for name, slug, body in writes:
            if slug is None:
                keys[name] = _stored_branch(body).pk
            else:
                keys[name] = _core_create(author, slug, dict(body)).pk
        if versions:
            for version in Resource.objects.filter(
                resource_type__type_uri=UI_BRANCH_VERSION_TYPE_URI,
                content__branch="main",
            ):
                keys[f"v{version.content['number']}"] = version.pk
        if rekeyed is not None:
            keys = _rekeyed(rekeyed, before, keys)
        others = (
            Resource.objects.exclude(pk__in=before)
            .exclude(pk__in=keys.values())
            .order_by("pk")
        )
        for index, pk in enumerate(others.values_list("pk", flat=True), start=1):
            keys[f"s{index}"] = pk
        if login:
            _user(client, *grants, superuser=superuser and not grants)
        return keys

    return setup


def _rekeyed(slug, before, keys):
    """The resources of `slug` stored since `before` stored again, in key
    order, with keys of their own (`store`: a list's ETag hashes them), and
    `keys` with theirs replaced."""
    stored = Resource.objects.exclude(pk__in=before).filter(
        resource_type=registration.get_resource_type_for(slug)
    )
    names = {pk: name for name, pk in keys.items()}
    keys = dict(keys)
    for obj in list(stored.order_by("pk")):
        content = obj.content
        name = names.get(obj.pk)
        obj.delete()
        again = store(slug, LIST_KEYS, content)
        if name is not None:
            keys[name] = again.pk
    return keys


def _ui_path(slug, key=None):
    return "{mount}" + (f"{slug}/" if key is None else f"{slug}/{{{key}}}/")


UI_COMPONENT = ("component", "ui-components", _ui_component())
UI_WIP = ("wip", "ui-branches", WIP_BRANCH)
UI_WIP_ROW = (
    "override",
    "ui-components",
    _ui_component(
        name="row", template="<i>wip</i>", branch="wip", rbac_context="alice"
    ),
)
UI_MAIN_ROW = ("row", "ui-components", _ui_component(name="row"))

UI_TYPE_CASES = [
    # UI components.
    (
        Case(
            "ui-components-create",
            "POST",
            _ui_path("ui-components"),
            _ui_setup(),
            body=_ui_component(),
        ),
        201,
    ),
    (
        Case(
            "ui-components-create-taken",
            "POST",
            _ui_path("ui-components"),
            _ui_setup(UI_COMPONENT),
            body=_ui_component(),
        ),
        400,
    ),
    (
        Case(
            "ui-components-create-bad-template",
            "POST",
            _ui_path("ui-components"),
            _ui_setup(),
            body=_ui_component(template="{% if %}"),
        ),
        400,
    ),
    (
        Case(
            "ui-components-get",
            "GET",
            _ui_path("ui-components", "component"),
            _ui_setup(UI_COMPONENT),
        ),
        200,
    ),
    (
        Case(
            "ui-components-list",
            "GET",
            _ui_path("ui-components"),
            _ui_setup(UI_COMPONENT, UI_MAIN_ROW, rekeyed="ui-components"),
        ),
        200,
    ),
    (
        Case(
            "ui-components-put",
            "PUT",
            _ui_path("ui-components", "component"),
            _ui_setup(UI_COMPONENT),
            body=_ui_component(template="<i>{{ value }}</i>", branch="main"),
            headers=_etag("component"),
        ),
        200,
    ),
    (
        Case(
            "ui-components-put-bad-template",
            "PUT",
            _ui_path("ui-components", "component"),
            _ui_setup(UI_COMPONENT),
            body=_ui_component(template="{% if %}", branch="main"),
            headers=_etag("component"),
        ),
        400,
    ),
    (
        Case(
            "ui-components-delete",
            "DELETE",
            _ui_path("ui-components", "component"),
            _ui_setup(UI_COMPONENT),
            headers=_etag("component"),
        ),
        204,
    ),
    # UI stylesheets.
    (
        Case(
            "ui-stylesheets-create",
            "POST",
            _ui_path("ui-stylesheets"),
            _ui_setup(),
            body=_ui_stylesheet(),
        ),
        201,
    ),
    (
        Case(
            "ui-stylesheets-create-bad-selector",
            "POST",
            _ui_path("ui-stylesheets"),
            _ui_setup(),
            body=_ui_stylesheet(
                rules=[
                    {"select": "array", "component": "todo-row"},
                    {"select": "[[", "component": "todo-row"},
                ]
            ),
        ),
        400,
    ),
    # UI branches.
    (
        Case(
            "ui-branches-create",
            "POST",
            _ui_path("ui-branches"),
            _ui_setup(),
            body=WIP_BRANCH,
        ),
        201,
    ),
    (
        Case(
            "ui-branches-pull",
            "PUT",
            _ui_path("ui-branches", "wip"),
            _ui_setup(UI_WIP),
            body={**WIP_BRANCH, "pull": True},
            headers=_etag("wip"),
        ),
        200,
    ),
    (
        Case(
            "ui-branches-delete-main",
            "DELETE",
            _ui_path("ui-branches", "main"),
            _ui_setup(UI_COMPONENT, ("main", None, "main")),
            headers=_etag("main"),
        ),
        400,
    ),
    (
        Case(
            "ui-branches-delete-with-children",
            "DELETE",
            _ui_path("ui-branches", "wip"),
            _ui_setup(
                UI_WIP,
                (
                    "child",
                    "ui-branches",
                    {**WIP_BRANCH, "name": "child", "parent": "wip"},
                ),
            ),
            headers=_etag("wip"),
        ),
        409,
    ),
    (
        Case(
            "ui-branches-delete",
            "DELETE",
            _ui_path("ui-branches", "wip"),
            _ui_setup(UI_WIP),
            headers=_etag("wip"),
        ),
        204,
    ),
    # UI pushes.
    (
        Case(
            "ui-pushes-create-applied",
            "POST",
            _ui_path("ui-pushes"),
            _ui_setup(UI_MAIN_ROW, UI_WIP, UI_WIP_ROW),
            body=UI_PUSH,
        ),
        201,
    ),
    (
        Case(
            "ui-pushes-delete-applied",
            "DELETE",
            _ui_path("ui-pushes", "push"),
            _ui_setup(UI_MAIN_ROW, UI_WIP, UI_WIP_ROW, ("push", "ui-pushes", UI_PUSH)),
            headers=_etag("push"),
        ),
        409,
    ),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in UI_TYPE_CASES],
)
def test_ui_type_routes_answer_alike(case, status):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja
    if case.id == "ui-stylesheets-create-bad-selector":
        # The problem names the refused rule's selector, the second.
        assert json.loads(drf.body)["name"] == "rules[1].select", drf.body


# UI branch versions: read in their branch's context, each narrowed to the
# items its reader may read (the type's ``read_view``), its ETag too; and
# never written (the type's ``methods``): a POST, PUT or DELETE is DRF's 405
# once the request check passed (DRF's ``initial()`` authorizes before its
# dispatch looks the method up, and the core's ``refuse_unserved`` follows
# the request check), else the request check's refusal.

#: Version 3 of main: the component ``row`` and the stylesheets ``theme``
#: (in "") and ``acme-theme`` (in "acme").
UI_VERSION_ITEMS = (
    UI_MAIN_ROW,
    ("theme", "ui-stylesheets", _ui_stylesheet()),
    ("acme", "ui-stylesheets", _ui_stylesheet(name="acme-theme", rbac_context="acme")),
)
#: May read versions, and the items in "" alone.
UI_VERSION_READER = (
    {
        "http.GET": [
            UI_BRANCH_VERSION_TYPE_URI,
            collection_type_uri_for(UI_BRANCH_VERSION_TYPE_URI),
            UI_COMPONENT_TYPE_URI,
            UI_STYLESHEET_TYPE_URI,
        ]
    },
    "",
)
#: May read and write versions, as the grants go, in "".
UI_VERSION_WRITER = (
    {
        "http.GET": [
            UI_BRANCH_VERSION_TYPE_URI,
            collection_type_uri_for(UI_BRANCH_VERSION_TYPE_URI),
        ],
        "http.POST": [UI_BRANCH_VERSION_TYPE_URI],
        "http.PUT": [UI_BRANCH_VERSION_TYPE_URI],
        "http.DELETE": [UI_BRANCH_VERSION_TYPE_URI],
    },
    "",
)
UI_VERSION_REQUESTERS = {
    "anonymous": {"login": False},
    "no-roles": {"superuser": False},
    "reader": {"grants": (UI_VERSION_READER,)},
    "writer": {"grants": (UI_VERSION_WRITER,)},
    "admin": {},
}
UI_VERSION = _ui_path("ui-branch-versions", "v3")
UI_VERSIONS = _ui_path("ui-branch-versions")


def _ui_version_cases():
    cases = []
    for name, requester in UI_VERSION_REQUESTERS.items():
        setup = _ui_setup(*UI_VERSION_ITEMS, versions=True, **requester)
        cases.extend(
            [
                Case(f"ui-branch-versions-get-{name}", "GET", UI_VERSION, setup),
                Case(
                    f"ui-branch-versions-post-{name}",
                    "POST",
                    UI_VERSIONS,
                    setup,
                    body={},
                ),
                Case(
                    f"ui-branch-versions-put-{name}",
                    "PUT",
                    UI_VERSION,
                    setup,
                    body={"branch": "main", "number": 3, "rbac_context": ""},
                    headers=_etag("v3"),
                ),
                Case(
                    f"ui-branch-versions-delete-{name}",
                    "DELETE",
                    UI_VERSION,
                    setup,
                    headers=_etag("v3"),
                ),
                Case(
                    f"ui-branch-versions-list-{name}",
                    "GET",
                    UI_VERSIONS,
                    _ui_setup(
                        *UI_VERSION_ITEMS, rekeyed="ui-branch-versions", **requester
                    ),
                ),
            ]
        )
    cases.append(
        Case(
            "ui-branch-versions-head-reader",
            "HEAD",
            UI_VERSION,
            _ui_setup(*UI_VERSION_ITEMS, versions=True, grants=(UI_VERSION_READER,)),
        )
    )
    return cases


#: What DRF answers each requester of `UI_VERSION_REQUESTERS` (by the
#: `_ui_version_cases` id's last part) for a GET of a version or of the list:
#: the request check's refusal, else the version as they get it.
UI_VERSION_READ_STATUS = {
    "anonymous": 401,
    "no-roles": 403,
    "reader": 200,
    "writer": 200,
    "admin": 200,
}


@pytest.mark.parametrize("case", _ui_version_cases(), ids=lambda case: case.id)
def test_ui_branch_versions_answer_alike(case):
    """A POST, PUT or DELETE is DRF's 405 for every requester, the anonymous
    included (DRF looks the method up once ``initial()`` passed, and
    scoped-rbac's request check leaves a method the view does not serve to
    its 405; the ninja routes do not route it), with the routes' ``Allow``;
    a GET is the request check's answer."""
    drf, ninja = parity(case)

    method = case.method
    requester = next(
        name for name in UI_VERSION_REQUESTERS if case.id.endswith(f"-{name}")
    )
    if method in ("POST", "PUT", "DELETE"):
        assert drf.status == 405, drf
        assert drf.headers["Allow"] == "GET, HEAD, OPTIONS", drf
    else:
        assert drf.status == UI_VERSION_READ_STATUS[requester], drf
    assert drf == ninja


def test_ui_branch_versions_are_narrowed_alike():
    """Version 3 of main holds the stylesheets ``theme`` (in "") and
    ``acme-theme`` (in "acme"): a reader of the items in "" alone gets
    ``theme`` alone, a reader of no item none, a superuser both; each with
    the ETag of what they get, on both front ends."""
    seen = {}
    for name in ("reader", "writer", "admin"):
        case = Case(
            f"ui-branch-versions-narrowed-{name}",
            "GET",
            UI_VERSION,
            _ui_setup(*UI_VERSION_ITEMS, versions=True, **UI_VERSION_REQUESTERS[name]),
        )
        drf, ninja = parity(case)
        assert drf == ninja
        body = json.loads(drf.body)
        seen[name] = (
            [item["name"] for item in body["items"]["stylesheet"]],
            drf.headers["ETag"],
        )
    assert seen["reader"][0] == ["theme"]
    assert seen["writer"][0] == []
    assert sorted(seen["admin"][0]) == ["acme-theme", "theme"]
    assert len({etag for _, etag in seen.values()}) == 3, seen


def test_a_pull_records_a_version_alike():
    """A PUT of a branch with ``pull: true`` records one version of it on
    each front end (the type's ``after_write``), whose answer is alike."""
    from scrud_django.ui import hooks

    case = next(case for case, _ in UI_TYPE_CASES if case.id == "ui-branches-pull")
    with mock.patch.object(
        hooks, "record_version", wraps=hooks.record_version
    ) as recorded:
        drf, ninja = parity(case)

    assert drf.status == 200, drf
    assert drf == ninja
    assert [call.args[0] for call in recorded.call_args_list] == ["wip", "wip"]


def test_an_applied_push_answers_its_result_alike():
    """A push created ``applied`` is answered as stored once applied: with
    its ``result`` (the target's new version), on both front ends."""
    case = next(
        case for case, _ in UI_TYPE_CASES if case.id == "ui-pushes-create-applied"
    )
    drf, ninja = parity(case)

    assert drf.status == 201, drf
    assert drf == ninja
    assert json.loads(drf.body)["result"] == {"version": 2}


# OPTIONS of each UI type's routes: a 204 whose ``Allow`` is the core's (a UI
# branch version's GET, HEAD and OPTIONS alone).

#: Each UI type's item (but a version's) and the writes storing it.
UI_OPTIONS_ITEMS = {
    "ui-components": (UI_COMPONENT,),
    "ui-stylesheets": (("theme", "ui-stylesheets", _ui_stylesheet()),),
    "ui-css": (
        ("css", "ui-css", {"name": "site", "css": "a { }", "rbac_context": ""}),
    ),
    "ui-js": (("js", "ui-js", {"name": "site", "js": "1;", "rbac_context": ""}),),
    "ui-branches": (UI_WIP,),
    "ui-pushes": (UI_MAIN_ROW, UI_WIP, UI_WIP_ROW, ("push", "ui-pushes", UI_PUSH)),
}


def _ui_options_cases():
    cases = []
    for slug, writes in UI_OPTIONS_ITEMS.items():
        setup = _ui_setup(*writes)
        item = writes[-1][0]
        cases.append(Case(f"options-{slug}-list", "OPTIONS", _ui_path(slug), setup))
        cases.append(
            Case(f"options-{slug}-item", "OPTIONS", _ui_path(slug, item), setup)
        )
    setup = _ui_setup(*UI_VERSION_ITEMS, versions=True)
    cases.append(Case("options-ui-branch-versions-list", "OPTIONS", UI_VERSIONS, setup))
    cases.append(Case("options-ui-branch-versions-item", "OPTIONS", UI_VERSION, setup))
    return cases


@pytest.mark.parametrize("case", _ui_options_cases(), ids=lambda case: case.id)
def test_ui_type_options_answer_alike(case):
    drf, ninja = parity(case)

    assert drf.status == 204, drf
    if "ui-branch-versions" in case.id:
        assert drf.headers["Allow"] == "GET, OPTIONS, HEAD", drf
    elif case.id.endswith("-list"):
        assert drf.headers["Allow"] == "GET, POST, OPTIONS, HEAD", drf
    else:
        assert drf.headers["Allow"] == "GET, PUT, DELETE, OPTIONS, HEAD", drf
    assert drf == ninja


# The studio's computed types, each read by a superuser (the anonymous is
# refused), over main's ``row``, which ``wip`` overrides.

UI_STUDIO_SETUP = (UI_MAIN_ROW, UI_WIP, UI_WIP_ROW)
#: ``(slug, key, links)``: `links`, the answer links to the API's routes
#: (hrefs, actions), so its ETag is the serving mount's
#: (`Case.etag_hashes_the_mount`); the others' are alike.
UI_STUDIO_CASES = [
    ("ui-branch-items", "wip/", True),
    ("ui-branch-items", "main/", True),
    ("ui-branch-status", "wip/", True),
    ("ui-branch-status", "wip/?type=todo-lists", True),
    ("ui-type-catalog", "all/", False),
    ("ui-selectable-branches", "mine/", True),
    ("ui-push-previews", "wip/", False),
    ("ui-push-previews", "wip/?target=main", False),
]


def _ui_studio_cases():
    cases = []
    for slug, key, links in UI_STUDIO_CASES:
        path = "{mount}" + f"{slug}/{key}"
        name = f"{slug}-{key.strip('/').replace('/?', '-').replace('=', '-')}"
        cases.append(
            Case(
                name,
                "GET",
                path,
                _ui_setup(*UI_STUDIO_SETUP),
                etag_hashes_the_mount=links,
            )
        )
    cases.append(
        Case(
            "ui-branch-status-anonymous",
            "GET",
            "{mount}ui-branch-status/wip/",
            _ui_setup(*UI_STUDIO_SETUP, login=False),
        )
    )
    cases.append(
        Case(
            "ui-type-catalog-head",
            "HEAD",
            "{mount}ui-type-catalog/all/",
            _ui_setup(),
        )
    )
    return cases


@pytest.mark.parametrize("case", _ui_studio_cases(), ids=lambda case: case.id)
def test_studio_computed_types_answer_alike(case):
    """Each studio computed type's answer is alike, its links to the API's
    routes the serving front end's (`scrud_django.core.urls.api_reverse`
    of the request: R5), so that its ETag, the hash of its content, is
    each front end's own (`Case.etag_hashes_the_mount`)."""
    drf, ninja = parity(case)

    assert drf.status == (401 if case.id.endswith("-anonymous") else 200), drf
    assert drf == ninja


def test_studio_computed_links_name_the_serving_mount():
    """A studio computed answer's hrefs are under the mount that served it:
    no front end's links point at the other's routes."""
    case = Case(
        "ui-selectable-branches-links",
        "GET",
        "{mount}ui-selectable-branches/mine/",
        _ui_setup(*UI_STUDIO_SETUP),
        etag_hashes_the_mount=True,
    )
    drf, ninja = parity(case)

    assert drf == ninja
    hrefs = [branch["href"] for branch in json.loads(drf.body)["branches"]]
    assert "{mount}ui-branches/{wip}/" in hrefs, hrefs
    for exchange in (drf, ninja):
        assert "/drf/" not in exchange.body and "/ninja/" not in exchange.body


def test_the_harness_checks_a_masked_etag_is_the_bodys_hash():
    """`Case.etag_hashes_the_mount` masks an ETag only once it is the hash
    of the body (one that is not fails the case), and only where it is
    needed: a 2xx with an ETag on each front end, the two different. An
    answer whose ETags are alike (the type catalog links nowhere), or one
    with none (a refusal), fails the flagged case."""
    links = Case(
        "ui-selectable-branches-masked",
        "GET",
        "{mount}ui-selectable-branches/mine/",
        _ui_setup(*UI_STUDIO_SETUP),
        etag_hashes_the_mount=True,
    )
    drf, ninja = parity(links)
    assert drf.headers["ETag"] == ninja.headers["ETag"] == front_ends.BODY_ETAG
    assert drf.raw_etag != ninja.raw_etag

    with mock.patch("scrud_django.core.computed.computed_etag", return_value='"other"'):
        with pytest.raises(AssertionError, match="not the hash of the body"):
            parity(links)
    alike = dataclasses.replace(
        links, id="ui-type-catalog-masked", path="{mount}ui-type-catalog/all/"
    )
    with pytest.raises(AssertionError, match="unnecessary"):
        parity(alike)
    refused = dataclasses.replace(
        links,
        id="ui-selectable-branches-refused",
        setup=_ui_setup(*UI_STUDIO_SETUP, login=False),
    )
    with pytest.raises(AssertionError, match="without an ETag"):
        parity(refused)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_a_csrf_refusal_comes_before_a_versions_405_alike(method):
    """A session user's write without a CSRF token to a UI branch version
    (which serves none) is refused 403 before the 405, as DRF
    authenticates before it looks the method up."""
    serve_both()
    client = Client(enforce_csrf_checks=True)
    keys = _ui_setup(*UI_VERSION_ITEMS, versions=True)(client)
    path = (
        UI_VERSIONS if method == "POST" else UI_VERSION.format(mount="{mount}", **keys)
    )

    drf, ninja = (
        front_ends.exchange(client, front_end, method, path, body={}, keys=keys)
        for front_end in MOUNTS
    )

    assert drf.status == 403, drf
    assert "CSRF Failed" in drf.body, drf
    assert drf == ninja


# A type defined through the API (a family type), served by each front end's
# family routes: its row and definition stored (`store_defined_type`) under a
# family declared in code, before the runs and outside them, as `serve_both`
# registers the code types.

FAMILY_PREFIX = "https://family-parity.test/types/"
FAMILY_URI = FAMILY_PREFIX + "Thing"
FAMILY_LIST_URI = collection_type_uri_for(FAMILY_URI)
FAMILY_SCHEMA = {
    "type": "object",
    "properties": {
        "rbac_context": {"type": "string"},
        "name": {"type": "string"},
    },
}
FAMILY_CONTEXT = {"@context": {"name": "https://family-parity.test/terms/name"}}
FAMILY = ItemType(
    "family-parity-thing",
    FAMILY_URI,
    lambda context: {"name": "x", "rbac_context": context},
    lambda context: {"name": "y", "rbac_context": context},
)
FAMILY_LIST = "{mount}" + f"{FAMILY.slug}/"
FAMILY_GRANTS = {
    f"http.{method}": [FAMILY_URI, FAMILY_LIST_URI]
    for method in ("GET", "POST", "PUT", "DELETE")
}


@pytest.fixture
def family_type(monkeypatch):
    """`FAMILY`'s type, served by the family routes of both front ends: its
    family declared in code (forgotten after the test), its row and
    definition stored in the test's transaction."""
    from scrud_django import families

    from .fixtures import isolate_code_families, store_defined_type

    isolate_code_families(monkeypatch)
    families.type_family(FAMILY_PREFIX)
    serve_both()
    return store_defined_type(FAMILY_URI, FAMILY.slug, FAMILY_SCHEMA, FAMILY_CONTEXT)


def _family_listing(client):
    """Two of `FAMILY`'s resources in "a" (``f0``, ``f1``), with keys of
    their own (a list's ETag hashes them), and a user granted every method
    on the type and its list in "a"."""
    keys = {}
    for index in range(2):
        stored = store(
            FAMILY.slug, LIST_KEYS, {"name": f"f{index}", "rbac_context": "a"}
        )
        keys[f"f{index}"] = stored.pk
    _user(client, (FAMILY_GRANTS, "a"))
    return keys


FAMILY_CASES = [
    (Case("family-list", "GET", FAMILY_LIST, _family_listing), 200),
    (Case("family-list-head", "HEAD", FAMILY_LIST, _family_listing), 200),
    (Case("family-list-options", "OPTIONS", FAMILY_LIST, _family_listing), 204),
    (
        Case(
            "family-create",
            "POST",
            FAMILY_LIST,
            FAMILY.setup(FAMILY_GRANTS),
            body=FAMILY.body("a"),
        ),
        201,
    ),
    (Case("family-get", "GET", FAMILY.path(), FAMILY.setup(FAMILY_GRANTS)), 200),
    (Case("family-head", "HEAD", FAMILY.path(), FAMILY.setup(FAMILY_GRANTS)), 200),
    (
        Case("family-options", "OPTIONS", FAMILY.path(), FAMILY.setup(FAMILY_GRANTS)),
        204,
    ),
    (
        Case(
            "family-put",
            "PUT",
            FAMILY.path(),
            FAMILY.setup(FAMILY_GRANTS),
            body=FAMILY.body("a"),
            headers=_etag("item"),
        ),
        200,
    ),
    (
        Case(
            "family-delete",
            "DELETE",
            FAMILY.path(),
            FAMILY.setup(FAMILY_GRANTS),
            headers=_etag("item"),
        ),
        204,
    ),
    (
        Case(
            "family-get-missing",
            "GET",
            FAMILY.path("999999999"),
            FAMILY.setup(FAMILY_GRANTS),
        ),
        404,
    ),
    (Case("family-get-no-roles", "GET", FAMILY.path(), FAMILY.setup()), 403),
    (Case("family-list-no-roles", "GET", FAMILY_LIST, FAMILY.setup()), 403),
    (
        Case("family-get-anonymous", "GET", FAMILY.path(), FAMILY.setup(login=False)),
        401,
    ),
    (
        Case(
            "family-create-anonymous",
            "POST",
            FAMILY_LIST,
            FAMILY.setup(login=False),
            body=FAMILY.body("a"),
        ),
        401,
    ),
    (
        Case(
            "family-get-xml",
            "GET",
            FAMILY.path(),
            FAMILY.setup(FAMILY_GRANTS),
            headers=XML,
        ),
        406,
    ),
    # The collection documents of a family type each front end's API serves.
    *(
        (
            Case(
                f"family-{document}",
                "GET",
                "{mount}" + f"{document}/{FAMILY.slug}/",
                FAMILY.setup(),
            ),
            200,
        )
        for document in ("collections-json-schema", "collections-json-ld")
    ),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in FAMILY_CASES],
)
def test_family_routes_answer_alike(case, status, family_type):
    for mount in MOUNTS.values():
        for path in (f"{mount}{FAMILY.slug}/", f"{mount}{FAMILY.slug}/1/"):
            assert resolve(path).url_name.startswith("family-"), path
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja


# A code family setting every `TypeOptions` field a family may (a code
# family's options may not have a ``compute``): its types' answers, refusals
# included, are the same on both front ends' family routes. Two families,
# alike but for ``methods``: `HOOKED` serves no DELETE, `READ_ONLY` serves
# GET, HEAD and OPTIONS alone.

HOOKED_PREFIX = "https://family-hooked.test/types/"
READ_ONLY_PREFIX = "https://family-read-only.test/types/"
UNSERVED_PREFIX = "https://family-unserved.test/types/"
GET_ONLY_PREFIX = "https://family-get-only.test/types/"
HEAD_POST_PREFIX = "https://family-head-post.test/types/"
HOOKED_URI = HOOKED_PREFIX + "Thing"
READ_ONLY_URI = READ_ONLY_PREFIX + "Thing"
UNSERVED_URI = UNSERVED_PREFIX + "Thing"
GET_ONLY_URI = GET_ONLY_PREFIX + "Thing"
HEAD_POST_URI = HEAD_POST_PREFIX + "Thing"


def _hooked_content(context, name="x"):
    return {"name": name, "secret": "s", "rbac_context": context}


HOOKED = ItemType(
    "family-hooked-thing",
    HOOKED_URI,
    _hooked_content,
    lambda context: {"name": "y", "secret": "t", "rbac_context": context},
)
READ_ONLY = ItemType(
    "family-read-only-thing",
    READ_ONLY_URI,
    _hooked_content,
    lambda context: {"name": "y", "secret": "t", "rbac_context": context},
)
UNSERVED = ItemType(
    "family-unserved-thing",
    UNSERVED_URI,
    _hooked_content,
    lambda context: {"name": "y", "secret": "t", "rbac_context": context},
)
GET_ONLY = ItemType(
    "family-get-only-thing",
    GET_ONLY_URI,
    _hooked_content,
    lambda context: {"name": "y", "secret": "t", "rbac_context": context},
)
HEAD_POST = ItemType(
    "family-head-post-thing",
    HEAD_POST_URI,
    _hooked_content,
    lambda context: {"name": "y", "secret": "t", "rbac_context": context},
)


def _grants(type_uri):
    list_uri = collection_type_uri_for(type_uri)
    return {
        f"http.{method}": [type_uri, list_uri]
        for method in ("GET", "POST", "PUT", "DELETE")
    }


HOOKED_GRANTS = _grants(HOOKED_URI)
READ_ONLY_GRANTS = _grants(READ_ONLY_URI)
UNSERVED_GRANTS = _grants(UNSERVED_URI)
GET_ONLY_GRANTS = _grants(GET_ONLY_URI)
HEAD_POST_GRANTS = _grants(HEAD_POST_URI)


def _refuses_forbidden(request, resource_type, body, context):
    """``checks``: a write of a resource named ``forbidden`` is refused."""
    return not (isinstance(body, dict) and body.get("name") == "forbidden")


def _hides_hidden(request, resource_type, obj):
    """``object_checks``: a resource named ``hidden`` is not readable."""
    return obj.get("name") != "hidden"


def _prepared(request, resource_type, body, *, instance, using):
    """``prepare_write``: another body than the one given (the core's
    contract: a copy in, the body validated and saved out)."""
    if not isinstance(body, dict):
        return body
    return {**body, "prepared": "create" if instance is None else "update"}


def _around(request, resource_type, save, *, instance, using):
    return save()


def _answered(request, resource_type, saved, *, created, using):
    """``after_write``: the answer is the saved content, marked."""
    from scrud_django.core.authz import content_of

    return {**content_of(saved), "answered": "create" if created else "update"}


def _destroy_hook(request, resource_type, instance, *, using):
    return None


def _unlisted_rows(request, resource_type, queryset, *, html):
    """``list_rows``: a resource named ``unlisted`` is not listed."""
    return queryset.exclude(content__name="unlisted")


def _redacted(request, resource_type, obj):
    """``read_view``: the content without its ``secret``, its own ETag."""
    content = {key: value for key, value in obj.content.items() if key != "secret"}
    return {**content, "redacted": True}, f"{obj.etag}r"


def _hooked_options(methods):
    from scrud_django.core.types import CORE_AUTHORIZATION, TypeOptions

    return TypeOptions(
        checks=[_refuses_forbidden],
        object_checks=[_hides_hidden],
        content_filter=True,
        prepare_write=_prepared,
        around_save=_around,
        after_write=_answered,
        before_destroy=_destroy_hook,
        after_destroy=_destroy_hook,
        methods=frozenset(methods),
        list_rows=_unlisted_rows,
        read_view=_redacted,
        ui_authorization=CORE_AUTHORIZATION,
    )


def test_the_hooked_families_set_every_field_a_family_may():
    from scrud_django.core.types import TypeOptions

    options = _hooked_options({"GET"})
    unset = [
        f.name
        for f in dataclasses.fields(TypeOptions)
        if getattr(options, f.name) == f.default
    ]
    assert unset == ["compute"]


@pytest.fixture
def hooked_family_types(monkeypatch):
    """The types of `HOOKED`, `READ_ONLY`, `UNSERVED`, `GET_ONLY` and
    `HEAD_POST`, each under a code family whose options set every field
    (`_hooked_options`), served by both front ends' family routes."""
    from scrud_django import families

    from .fixtures import isolate_code_families, store_defined_type

    isolate_code_families(monkeypatch)
    families.type_family(
        HOOKED_PREFIX,
        options=_hooked_options({"GET", "HEAD", "OPTIONS", "POST", "PUT"}),
    )
    families.type_family(
        READ_ONLY_PREFIX, options=_hooked_options({"GET", "HEAD", "OPTIONS"})
    )
    families.type_family(UNSERVED_PREFIX, options=_hooked_options({"POST", "OPTIONS"}))
    families.type_family(GET_ONLY_PREFIX, options=_hooked_options({"GET"}))
    families.type_family(
        HEAD_POST_PREFIX, options=_hooked_options({"HEAD", "POST", "OPTIONS"})
    )
    serve_both()
    for item_type in (HOOKED, READ_ONLY, UNSERVED, GET_ONLY, HEAD_POST):
        store_defined_type(item_type.iri, item_type.slug, FAMILY_SCHEMA, FAMILY_CONTEXT)


def _hooked_listing(item_type, grants):
    """Resources named ``a``, ``b``, ``hidden`` (its object check refuses
    it) and ``unlisted`` (its ``list_rows`` leaves it out) in "a", with keys
    of their own, and a user granted every method in "a"."""

    def setup(client):
        keys = {}
        for name in ("a", "b", "hidden", "unlisted"):
            keys[name] = store(item_type.slug, LIST_KEYS, _hooked_content("a", name)).pk
        _user(client, (grants, "a"))
        return keys

    return setup


def _hooked_item(item_type, grants=None, name="x"):
    """A resource named `name` in "a" (``item``), and a user holding
    `grants` in "a" (none: no roles)."""

    def setup(client):
        item = item_type.store("a", name=name)
        _user(client, *([(grants, "a")] if grants else []))
        return {"item": item.pk}

    return setup


def _read_etag(name):
    """`If-None-Match` with the ETag the ``read_view`` gives `name`."""

    def headers(keys):
        etag = Resource.objects.get(pk=keys[name]).etag
        return {"If-None-Match": quote_etag(f"{etag}r")}

    return headers


HOOKED_LIST = "{mount}" + f"{HOOKED.slug}/"
READ_ONLY_LIST = "{mount}" + f"{READ_ONLY.slug}/"
HOOKED_SETUP = _hooked_item(HOOKED, HOOKED_GRANTS)
READ_ONLY_SETUP = _hooked_item(READ_ONLY, READ_ONLY_GRANTS)
GET_ONLY_SETUP = _hooked_item(GET_ONLY, GET_ONLY_GRANTS)

HOOKED_CASES = [
    (
        Case("hooked-list", "GET", HOOKED_LIST, _hooked_listing(HOOKED, HOOKED_GRANTS)),
        200,
    ),
    (
        Case(
            "hooked-list-filtered",
            "GET",
            HOOKED_LIST + "?name=b",
            _hooked_listing(HOOKED, HOOKED_GRANTS),
        ),
        200,
    ),
    (
        Case(
            "hooked-list-filtered-unlisted",
            "GET",
            HOOKED_LIST + "?name=unlisted",
            _hooked_listing(HOOKED, HOOKED_GRANTS),
        ),
        200,
    ),
    (
        Case(
            "hooked-list-filtered-bad-key",
            "GET",
            HOOKED_LIST + "?0=b",
            _hooked_listing(HOOKED, HOOKED_GRANTS),
        ),
        400,
    ),
    (
        Case(
            "hooked-list-head",
            "HEAD",
            HOOKED_LIST,
            _hooked_listing(HOOKED, HOOKED_GRANTS),
        ),
        200,
    ),
    (
        Case(
            "hooked-list-options",
            "OPTIONS",
            HOOKED_LIST,
            _hooked_listing(HOOKED, HOOKED_GRANTS),
        ),
        204,
    ),
    (
        Case(
            "hooked-create",
            "POST",
            HOOKED_LIST,
            HOOKED_SETUP,
            body=_hooked_content("a", "c"),
        ),
        201,
    ),
    (
        Case(
            "hooked-create-forbidden",
            "POST",
            HOOKED_LIST,
            HOOKED_SETUP,
            body=_hooked_content("a", "forbidden"),
        ),
        403,
    ),
    (
        Case(
            "hooked-create-not-an-object",
            "POST",
            HOOKED_LIST,
            HOOKED.setup(superuser=True),
            body=["a"],
        ),
        400,
    ),
    (Case("hooked-get", "GET", HOOKED.path(), HOOKED_SETUP), 200),
    (
        Case(
            "hooked-get-not-modified",
            "GET",
            HOOKED.path(),
            HOOKED_SETUP,
            headers=_read_etag("item"),
        ),
        304,
    ),
    (
        Case(
            "hooked-get-hidden",
            "GET",
            HOOKED.path(),
            _hooked_item(HOOKED, HOOKED_GRANTS, name="hidden"),
        ),
        404,
    ),
    (Case("hooked-head", "HEAD", HOOKED.path(), HOOKED_SETUP), 200),
    (Case("hooked-options", "OPTIONS", HOOKED.path(), HOOKED_SETUP), 204),
    (
        Case(
            "hooked-put",
            "PUT",
            HOOKED.path(),
            HOOKED_SETUP,
            body=HOOKED.body("a"),
            headers=_etag("item"),
        ),
        200,
    ),
    (
        Case(
            "hooked-put-forbidden",
            "PUT",
            HOOKED.path(),
            HOOKED_SETUP,
            body=_hooked_content("a", "forbidden"),
            headers=_etag("item"),
        ),
        403,
    ),
    (
        Case(
            "hooked-delete",
            "DELETE",
            HOOKED.path(),
            HOOKED_SETUP,
            headers=_etag("item"),
        ),
        405,
    ),
    (
        Case(
            "hooked-delete-missing",
            "DELETE",
            HOOKED.path("999999999"),
            HOOKED_SETUP,
        ),
        405,
    ),
    (
        Case(
            "hooked-delete-no-roles",
            "DELETE",
            HOOKED.path(),
            _hooked_item(HOOKED),
            headers=_etag("item"),
        ),
        403,
    ),
    (
        Case(
            "hooked-patch",
            "PATCH",
            HOOKED.path(),
            HOOKED_SETUP,
            body=HOOKED.body("a"),
        ),
        405,
    ),
    (Case("read-only-get", "GET", READ_ONLY.path(), READ_ONLY_SETUP), 200),
    (
        Case(
            "read-only-list",
            "GET",
            READ_ONLY_LIST,
            _hooked_listing(READ_ONLY, READ_ONLY_GRANTS),
        ),
        200,
    ),
    (
        Case(
            "read-only-list-options",
            "OPTIONS",
            READ_ONLY_LIST,
            _hooked_listing(READ_ONLY, READ_ONLY_GRANTS),
        ),
        204,
    ),
    (Case("read-only-options", "OPTIONS", READ_ONLY.path(), READ_ONLY_SETUP), 204),
    (Case("read-only-head", "HEAD", READ_ONLY.path(), READ_ONLY_SETUP), 200),
    (
        Case(
            "read-only-create",
            "POST",
            READ_ONLY_LIST,
            READ_ONLY_SETUP,
            body=_hooked_content("a", "c"),
        ),
        405,
    ),
    (
        Case(
            "read-only-create-no-roles",
            "POST",
            READ_ONLY_LIST,
            _hooked_item(READ_ONLY),
            body=_hooked_content("a", "c"),
        ),
        403,
    ),
    (
        Case(
            "read-only-put",
            "PUT",
            READ_ONLY.path(),
            READ_ONLY_SETUP,
            body=READ_ONLY.body("a"),
            headers=_etag("item"),
        ),
        405,
    ),
    (
        Case(
            "read-only-put-missing",
            "PUT",
            READ_ONLY.path("999999999"),
            READ_ONLY_SETUP,
            body=READ_ONLY.body("a"),
        ),
        405,
    ),
    (
        Case(
            "read-only-delete",
            "DELETE",
            READ_ONLY.path(),
            READ_ONLY_SETUP,
            headers=_etag("item"),
        ),
        405,
    ),
    (
        Case(
            "get-only-put",
            "PUT",
            GET_ONLY.path(),
            GET_ONLY_SETUP,
            body=GET_ONLY.body("a"),
            headers=_etag("item"),
        ),
        405,
    ),
    (Case("get-only-head", "HEAD", GET_ONLY.path(), GET_ONLY_SETUP), 200),
    (Case("get-only-options", "OPTIONS", GET_ONLY.path(), GET_ONLY_SETUP), 204),
]


# The ``Allow`` of the 405s above (RFC 9110, section 15.5.6): the methods the
# route serves (`core.resources.route_allow`), not the method refused.
HOOKED_405_ALLOW = {
    "hooked-delete": "GET, PUT, OPTIONS, HEAD",
    "read-only-put": "GET, OPTIONS, HEAD",
    "read-only-create": "GET, OPTIONS, HEAD",
    "read-only-delete": "GET, OPTIONS, HEAD",
    "get-only-put": "GET, OPTIONS, HEAD",
    "get-only-options": "GET, OPTIONS, HEAD",
}


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in HOOKED_CASES],
)
def test_hooked_family_routes_answer_alike(case, status, hooked_family_types):
    """A code family's hooks (every `TypeOptions` field it may set) apply
    alike on both front ends' family routes: its ``read_view`` (an item's
    content and ETag, a list's envelopes and ETag), ``list_rows``,
    ``content_filter``, ``methods`` (a 405 at ninja's point: after the
    request check, before the lookup; ``Allow``), ``checks`` and
    ``object_checks``, and its write hooks (``prepare_write`` returning
    another body, ``after_write``'s answer)."""
    drf, ninja = parity(case)

    assert ninja.status == status, ninja
    assert drf == ninja
    if case.id in HOOKED_405_ALLOW:
        assert drf.headers.get("Allow") == HOOKED_405_ALLOW[case.id], drf
        assert ninja.headers.get("Allow") == HOOKED_405_ALLOW[case.id], ninja


# A family whose ``methods`` are ``{"POST", "OPTIONS"}`` serves no list GET or
# HEAD: the list's request check passes, then the method is refused 405 with
# the route's ``Allow`` (`core.writes.refuse_unserved`), as the item route
# refuses one, whatever the front end.

UNSERVED_LIST = "{mount}" + f"{UNSERVED.slug}/"
UNSERVED_LISTING = _hooked_listing(UNSERVED, UNSERVED_GRANTS)
UNSERVED_ALLOW = "POST, OPTIONS"

HEAD_POST_LIST = "{mount}" + f"{HEAD_POST.slug}/"

UNSERVED_CASES = [
    (Case("unserved-list-get", "GET", UNSERVED_LIST, UNSERVED_LISTING), 405),
    (Case("unserved-list-head", "HEAD", UNSERVED_LIST, UNSERVED_LISTING), 405),
    (Case("unserved-list-options", "OPTIONS", UNSERVED_LIST, UNSERVED_LISTING), 204),
    (
        Case(
            "unserved-list-create",
            "POST",
            UNSERVED_LIST,
            _hooked_item(UNSERVED, UNSERVED_GRANTS),
            body=_hooked_content("a", "c"),
        ),
        201,
    ),
    # A ``methods`` naming HEAD without GET serves neither: ``Allow`` does
    # not list the HEAD it refuses (HEAD is answered as GET).
    (
        Case(
            "head-post-list-head",
            "HEAD",
            HEAD_POST_LIST,
            _hooked_listing(HEAD_POST, HEAD_POST_GRANTS),
        ),
        405,
    ),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in UNSERVED_CASES],
)
def test_a_family_list_refuses_the_get_its_methods_leave_out(
    case, status, hooked_family_types
):
    """A family whose ``methods`` are ``{"POST", "OPTIONS"}`` answers its
    list's GET and HEAD 405 (``Allow: POST, OPTIONS``, a HEAD with no body),
    its OPTIONS 204 with the same ``Allow``, and its POST 201, alike on both
    front ends; so does one whose ``methods`` are ``{"HEAD", "POST",
    "OPTIONS"}`` (HEAD without GET), its ``Allow`` not listing HEAD."""
    drf, ninja = parity(case)

    assert ninja.status == status, ninja
    assert drf == ninja
    if case.method != "POST":
        assert drf.headers.get("Allow") == UNSERVED_ALLOW, drf
        assert ninja.headers.get("Allow") == UNSERVED_ALLOW, ninja
    if case.method == "HEAD":
        assert not drf.body, drf
        assert not ninja.body, ninja


def test_a_family_list_get_without_the_list_grant_is_refused_as_on_a_serving_family(
    hooked_family_types,
):
    """A requester with no roles gets the 403 a family serving GET gives
    them (`HOOKED`'s list), not a 405: the request check precedes the
    method's."""
    served = parity(
        Case("hooked-list-no-roles", "GET", HOOKED_LIST, _hooked_item(HOOKED))
    )
    unserved = parity(
        Case("unserved-list-no-roles", "GET", UNSERVED_LIST, _hooked_item(UNSERVED))
    )

    for drf, ninja in (served, unserved):
        assert drf == ninja
    assert served[1].status == 403, served[1]
    assert unserved[1].status == served[1].status, unserved[1]


# My work (``my-work/mine/``, #61): the family types' instances the
# requester may read and move along, under a code family `MY_WORK_PREFIX`
# whose type is stored with its definition; the README's Participant
# grant, and a resource whose filling step is assigned to the requester.

MY_WORK_PREFIX = "https://parity-my-work.test/types/"
MY_WORK_TYPE = MY_WORK_PREFIX + "Checklist"
MY_WORK_SLUG = "parity-my-work-checklists"
MY_WORK = "{mount}my-work/mine/"


@pytest.fixture
def my_work_family(monkeypatch):
    """`MY_WORK_TYPE` under the code family `MY_WORK_PREFIX`, served by both
    front ends' family routes, with the README's two-state flow stored for
    it in "a"."""
    from scrud_django import families

    from .fixtures import isolate_code_families, store_defined_type

    isolate_code_families(monkeypatch)
    families.type_family(MY_WORK_PREFIX)
    serve_both()
    store_defined_type(MY_WORK_TYPE, MY_WORK_SLUG, FAMILY_SCHEMA, FAMILY_CONTEXT)
    registration.workflow_policy_resource_type()
    registration.ResourceRegistration.register(
        {
            "resource_type": MY_WORK_TYPE,
            "initial_states": {"filling": 'state == "filling"'},
            "states": {"awaiting": 'state == "awaiting"'},
            "transitions": {"submit": {"from": "filling", "to": "awaiting"}},
            "rbac_context": "a",
        },
        "workflow-policies",
    )


def _my_work_setup(login=True):
    """A user holding the README's Participant grant on `MY_WORK_TYPE` in
    "a" (logged in unless not `login`), and a resource there assigned to
    them (``item``)."""
    from django.test import RequestFactory
    from scoped_rbac import iris

    def setup(client):
        grant = {
            "http.GET": [MY_WORK_TYPE],
            "http.PUT": {
                MY_WORK_TYPE: {
                    "condition": {
                        "operator": "scrud_workflow",
                        "authorized_transitions": ["__SAME_STATE__", "submit"],
                        "when": (
                            "prior_states.exists(s, s in stored.assignees"
                            " && stored.assignees[s] == requester.iri)"
                        ),
                    }
                }
            },
        }
        user = _user(client, (grant, "a"))
        if not login:
            client.logout()
        item = Resource.objects.create(
            resource_type=ResourceType.objects.get(type_uri=MY_WORK_TYPE),
            content={
                "rbac_context": "a",
                "state": "filling",
                "assignees": {
                    "filling": iris.user_iri(RequestFactory().get("/"), user)
                },
            },
            etag="i",
            modified_at=SETUP_TIME,
        )
        return {"item": item.pk}

    return setup


MY_WORK_CASES = [
    (
        Case("my-work", "GET", MY_WORK, _my_work_setup(), etag_hashes_the_mount=True),
        200,
    ),
    (
        Case(
            "my-work-family",
            "GET",
            MY_WORK + "?family=" + quote(MY_WORK_PREFIX, safe=""),
            _my_work_setup(),
            etag_hashes_the_mount=True,
        ),
        200,
    ),
    (
        Case(
            "my-work-unserved-family",
            "GET",
            MY_WORK + "?family=" + quote("https://parity-none.test/", safe=""),
            _my_work_setup(),
        ),
        404,
    ),
    (
        Case("my-work-unknown-key", "GET", "{mount}my-work/theirs/", _my_work_setup()),
        404,
    ),
    (Case("my-work-anonymous", "GET", MY_WORK, _my_work_setup(login=False)), 401),
    (Case("my-work-post", "POST", MY_WORK, _my_work_setup(), body={}), 405),
]


@pytest.mark.parametrize(
    "case, status",
    [pytest.param(case, status, id=case.id) for case, status in MY_WORK_CASES],
)
def test_my_work_answers_alike(case, status, my_work_family):
    drf, ninja = parity(case)

    assert drf.status == status, drf
    assert drf == ninja
    if case.etag_hashes_the_mount:
        items = json.loads(drf.body)["items"]
        assert [item["href"] for item in items] == [
            "http://testserver{mount}" + MY_WORK_SLUG + "/{item}/"
        ], items
        assert items[0]["exits"] == [
            {"name": "submit", "to": "awaiting", "answer": "yes", "policy": None}
        ], items


# The built-in WorkflowPolicyRevision type (#62), served as WorkflowPolicy is.
REVISION_PATH = "{mount}workflow-policy-revisions/"


REVISION = {
    "policy": "note",
    "revision": 1,
    "initial_states": {"draft": "true"},
    "states": {},
    "transitions": {},
}


def _stored_revision(client):
    # Stored server-side, which skips the write's checks: "note" is no
    # policy's key. With a key of its own, the same in both runs: a list's
    # ETag hashes its resources' keys (`store`).
    revision = store("workflow-policy-revisions", LIST_KEYS, dict(REVISION))
    _user(client, superuser=True)
    return {"item": revision.pk}


def _admin_only(client):
    _user(client, superuser=True)
    return {}


@pytest.mark.parametrize(
    "case",
    [
        Case("revisions-list-empty", "GET", REVISION_PATH, _admin_only),
        Case("revisions-list", "GET", REVISION_PATH, _stored_revision),
        Case("revisions-item", "GET", REVISION_PATH + "{item}/", _stored_revision),
    ],
    ids=lambda case: case.id,
)
def test_policy_revision_routes_answer_alike(case):
    drf, ninja = parity(case)

    assert drf.status == 200, drf
    assert drf == ninja


@pytest.mark.parametrize(
    "case",
    [
        Case(
            "revisions-put-same",
            "PUT",
            REVISION_PATH + "{item}/",
            _stored_revision,
            body=REVISION,
            headers=_etag("item"),
        ),
        Case(
            "revisions-put-changed",
            "PUT",
            REVISION_PATH + "{item}/",
            _stored_revision,
            body=dict(REVISION, states={"done": "true"}),
            headers=_etag("item"),
        ),
    ],
    ids=lambda case: case.id,
)
def test_a_policy_revision_put_is_refused_alike(case):
    drf, ninja = parity(case)

    assert drf.status == 400, drf
    assert json.loads(drf.body)["detail"] == (
        "a WorkflowPolicyRevision cannot be changed; draft a new revision"
    ), drf
    assert drf == ninja


def _stored_policy(client):
    policy = registration.ResourceRegistration.register(
        {
            "rbac_context": "acme",
            "resource_type": "tests://ToDo",
            "initial_states": {"any": "true"},
            "states": {},
            "transitions": {},
        },
        "workflow-policies",
    )
    _user(client, superuser=True)
    return {"policy": policy.pk}


def _draft_of(revision):
    """The body of a draft numbered `revision` of the case's policy."""

    def body(keys):
        return dict(
            REVISION, policy=str(keys["policy"]), rbac_context="acme", revision=revision
        )

    return body


@pytest.mark.parametrize(
    "case",
    [
        Case(
            "revisions-post-wrong-number",
            "POST",
            REVISION_PATH,
            _stored_policy,
            body=_draft_of(2),
        ),
    ],
    ids=lambda case: case.id,
)
def test_a_policy_revision_draft_is_refused_alike(case):
    drf, ninja = parity(case)

    assert drf.status == 400, drf
    assert json.loads(drf.body)["detail"] == (
        "A WorkflowPolicyRevision's revision must be its policy's next revision "
        "number, 1; not 2."
    ), drf
    assert drf == ninja


def _policy_of_neither_form(client):
    # Stored past the API with no state fields (and none of the revisioned
    # form's), with a key of its own, the same in both runs.
    policy = store(
        "workflow-policies",
        LIST_KEYS,
        {"rbac_context": "acme", "resource_type": "tests://ToDo"},
    )
    _user(client, superuser=True)
    return {"policy": policy.pk}


@pytest.mark.parametrize(
    "case",
    [
        Case(
            "revisions-post-policy-of-neither-form",
            "POST",
            REVISION_PATH,
            _policy_of_neither_form,
            body=_draft_of(1),
        ),
    ],
    ids=lambda case: case.id,
)
def test_a_draft_of_a_policy_of_neither_form_is_refused_alike(case):
    drf, ninja = parity(case)

    assert drf.status == 400, drf
    body = json.loads(drf.body)
    assert body["type"] == (
        "https://api.openteams.com/http-problem/workflow-policy-invalid"
    ), body
    assert body["detail"] == (
        "A WorkflowPolicyRevision's policy must be revisioned or have all of "
        "initial_states, states and transitions; it is in neither form "
        "(missing: initial_states, states, transitions). PUT the policy, in "
        "either form, before drafting a revision."
    ), body
    assert drf == ninja


POLICY_PATH = "{mount}workflow-policies/"


def _policy_and_revision(adopted):
    """A revisioned policy in "acme" (adopting revision 1 when `adopted`)
    and its revision 1, stored server-side; a superuser logged in."""

    def setup(client):
        policy = registration.ResourceRegistration.register(
            {
                "rbac_context": "acme",
                "resource_type": "tests://ToDo",
                "name": "flow",
                "last_revision": 1,
                **({"adopted": 1} if adopted else {}),
            },
            "workflow-policies",
        )
        revision = registration.ResourceRegistration.register(
            dict(REVISION, policy=str(policy.pk), rbac_context="acme"),
            "workflow-policy-revisions",
        )
        _user(client, superuser=True)
        return {"policy": policy.pk, "revision": revision.pk}

    return setup


@pytest.mark.parametrize(
    "case, problem",
    [
        (
            Case(
                "revisions-delete-adopted",
                "DELETE",
                REVISION_PATH + "{revision}/",
                _policy_and_revision(adopted=True),
                headers=_etag("revision"),
            ),
            "workflow-policy-revision-in-use",
        ),
        (
            Case(
                "policies-delete-with-revisions",
                "DELETE",
                POLICY_PATH + "{policy}/",
                _policy_and_revision(adopted=False),
                headers=_etag("policy"),
            ),
            "workflow-policy-in-use",
        ),
    ],
    ids=lambda value: value.id if isinstance(value, Case) else None,
)
def test_policy_and_revision_deletes_are_refused_alike(case, problem):
    drf, ninja = parity(case)

    assert drf.status == 409, drf
    assert json.loads(drf.body)["type"] == (
        f"https://api.openteams.com/http-problem/{problem}"
    ), drf
    assert drf == ninja


def _stranding_adoption(client):
    """A revisioned policy for notes in "a" with revision 1 drafted, not
    adopted; a note in "a" in none of its states and one in its one state,
    stored with keys of their own (the refusal's detail names them); a
    superuser logged in."""
    policy = registration.ResourceRegistration.register(
        {
            "rbac_context": "a",
            "resource_type": WORKFLOW_NOTE_TYPE_URI,
            "name": "flow",
            "last_revision": 1,
        },
        "workflow-policies",
    )
    registration.ResourceRegistration.register(
        {
            "policy": str(policy.pk),
            "rbac_context": "a",
            "revision": 1,
            "initial_states": {"draft": 'state == "draft"'},
            "states": {},
            "transitions": {},
        },
        "workflow-policy-revisions",
    )
    store("workflow-notes", LIST_KEYS, dict(DRAFT))
    lost = store("workflow-notes", LIST_KEYS, dict(PUBLISHED))
    _user(client, superuser=True)
    return {"policy": policy.pk, "lost": lost.pk}


def _adopting(keys):
    return {
        "rbac_context": "a",
        "resource_type": WORKFLOW_NOTE_TYPE_URI,
        "name": "flow",
        "last_revision": 1,
        "adopted": 1,
    }


@pytest.mark.parametrize(
    "case",
    [
        Case(
            "policies-put-adoption-strands",
            "PUT",
            POLICY_PATH + "{policy}/",
            _stranding_adoption,
            body=_adopting,
            headers=_etag("policy"),
        ),
    ],
    ids=lambda case: case.id,
)
def test_a_stranding_adoption_is_refused_alike(case):
    drf, ninja = parity(case)

    assert drf.status == 409, drf
    body = json.loads(drf.body)
    assert body["type"] == (
        "https://api.openteams.com/http-problem/workflow-policy-revision-stranded"
    ), drf
    assert body["count"] == 1, drf
    # The lost note's key is the second of LIST_KEYS, the same in both runs
    # (`parity` checks it), as the draft note took the first.
    assert body["stranded"] == [
        {
            "key": str(LIST_KEYS[1]),
            "href": "http://testserver{mount}workflow-notes/{lost}/",
            "states": [],
        }
    ], drf
    assert drf == ninja
