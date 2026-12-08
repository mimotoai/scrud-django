"""A refusal's ``reasons`` (scoped-rbac 0.13: the messages of the
requester's conditions that refused it) are told only to a requester who may
read what was refused (spec §4, "Messages on refusal"): a refused write of
an item they cannot read carries none, on either front end, uniform errors on
or off, as the UI tells them none (`tests.test_ui_writes`); a reader's, and a
refused create's, carry them."""

import json
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils.http import quote_etag
from django.utils.timezone import now
from safetydance_django.test import *  # noqa: F403, F401
from scoped_rbac import access, iris, problems
from scoped_rbac.models import Role, RoleAssignment

from scrud_django import registration
from scrud_django.core import transitions
from scrud_django.core.resources import item_refusal_shows_reasons
from scrud_django.core.workflow import Update, workflow_check
from scrud_django.exceptions import (
    HiddenWorkflowTransitionError,
    WorkflowTransitionError,
)
from scrud_django.models import Resource
from scrud_django.registration import ResourceRegistration, get_resource_type_for

from .factories import UserFactory
from .fixtures import *  # noqa: F401, F403
from .fixtures import DEFAULT_CONTEXT, TYPE_URI_TODO, assign_role, user_with
from .front_ends import SETUP_TIME, Case, api_url, parity, serve_both
from .models import Article, Note
from .own_models import ARTICLE_WORKFLOW
from .rbac_defaults import TYPE_URI_PARTNER_PROFILES
from .resource_types import WORKFLOW_NOTE_TYPE_URI
from .steps import *  # noqa: F403, F401
from .test_workflow_when import ASSIGNEE_ACTS, WFP, checklist, scrud_workflow
from .test_workflow_when import TODO as CHECKLIST
from .ui import UI_URLCONF, ui_url
from .workflow_defaults import ARTICLE

TODO = {
    "title": "Buy milk",
    "status": "not started",
    "priority": "medium",
    "assignee": "http://somewhere.example/someone",
}
DONE = {**TODO, "status": "done"}
MESSAGE = "Done is not for you"
NOT_DONE = {"condition": 'status != "done"', "message": MESSAGE}
DENIED = "You do not have permission to perform this action."

#: The 403 of a refusal without reasons, as each setting of uniform errors
#: answers it (the body every 403 had before scoped-rbac 0.13).
FORBIDDEN = {
    True: {
        "type": "about:blank",
        "title": "Forbidden",
        "status": 403,
        "detail": DENIED,
        "code": "permission_denied",
    },
    False: {"detail": DENIED},
}

UNIFORM = pytest.mark.parametrize("uniform", [True, False], ids=["uniform", "native"])


def a_todo(front_end):
    api_url(front_end, "todos-list")
    return ResourceRegistration.register(dict(TODO), "todos")


def put_done(front_end, user, todo):
    Given.http.force_login(user)
    When.http.put(
        api_url(front_end, "todos-detail", args=[todo.pk]),
        data=json.dumps(DONE),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(todo.etag),
        HTTP_ACCEPT="application/json",
    )
    Then.http.status_code_is(403)
    return json.loads(Http.response.content)


@pytest.mark.django_db
@UNIFORM
@test_context
def test_a_non_readers_refused_put_carries_no_reasons(front_end, settings, uniform):
    """May PUT (under a condition with a message) but not GET: the 403 is
    the one without reasons, and names no condition."""
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "UNIFORM_ERRORS": uniform}
    todo = a_todo(front_end)
    writer = assign_role({"http.PUT": {TYPE_URI_TODO: NOT_DONE}}, DEFAULT_CONTEXT)
    body = put_done(front_end, writer, todo)
    assert body == FORBIDDEN[uniform]
    assert "reasons" not in body
    assert MESSAGE not in Http.response.content.decode()


@pytest.mark.django_db
@UNIFORM
@test_context
def test_a_readers_refused_put_carries_its_reasons(front_end, settings, uniform):
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "UNIFORM_ERRORS": uniform}
    todo = a_todo(front_end)
    reader = assign_role(
        {"http.GET": [TYPE_URI_TODO], "http.PUT": {TYPE_URI_TODO: NOT_DONE}},
        DEFAULT_CONTEXT,
    )
    body = put_done(front_end, reader, todo)
    assert body == {**FORBIDDEN[uniform], "reasons": [MESSAGE]}


@pytest.mark.django_db
@test_context
def test_a_refused_create_carries_its_reasons_without_a_read_grant(front_end):
    """The rule is an item's: a create refuses the body its requester sent,
    and there is no stored resource for the reasons to tell of."""
    api_url(front_end, "todos-list")
    writer = assign_role({"http.POST": {TYPE_URI_TODO: NOT_DONE}}, DEFAULT_CONTEXT)
    Given.http.force_login(writer)
    When.http.post(
        api_url(front_end, "todos-list"),
        data=json.dumps(DONE),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )
    Then.http.status_code_is(403)
    assert json.loads(Http.response.content) == {
        **FORBIDDEN[True],
        "reasons": [MESSAGE],
    }


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("reads", [False, True], ids=["non-reader", "reader"])
@test_context
def test_reasons_are_decided_before_drf_marks_the_request_for_rollback(
    monkeypatch, reads
):
    """Under ``ATOMIC_REQUESTS``, DRF's handler (through scoped-rbac's)
    marks the request's transaction for rollback (``set_rollback``), after
    which no query runs: whether the requester may read the item (a query)
    is asked before it, so a refused PUT is a plain 403, reasons withheld
    from the non-reader and told to the reader, never a
    ``TransactionManagementError``."""
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    todo = a_todo("drf")
    definition = {"http.PUT": {TYPE_URI_TODO: NOT_DONE}}
    if reads:
        definition["http.GET"] = [TYPE_URI_TODO]
    user = assign_role(definition, DEFAULT_CONTEXT)
    body = put_done("drf", user, todo)
    expected = {**FORBIDDEN[True], "reasons": [MESSAGE]} if reads else FORBIDDEN[True]
    assert body == expected


@pytest.mark.django_db
def test_item_refusal_shows_reasons_only_for_an_item_found_readable():
    """`item_refusal_shows_reasons`: none for an item missing, a `pk` that
    is no key, or one the front end's readability refuses; the item found
    is what readability is asked of."""
    reverse("todos-list")
    todo = ResourceRegistration.register(dict(TODO), "todos")
    resource_type = get_resource_type_for("todos")
    asked = []

    def readable(obj):
        asked.append(obj.pk)
        return obj.content["title"] == "Buy milk"

    assert item_refusal_shows_reasons(resource_type, todo.pk, readable)
    assert asked == [todo.pk]
    assert not item_refusal_shows_reasons(resource_type, todo.pk, lambda obj: False)
    asked.clear()
    assert not item_refusal_shows_reasons(resource_type, todo.pk + 1000, readable)
    assert not item_refusal_shows_reasons(resource_type, "not-a-key", readable)
    assert asked == []


# Grants conditioned on the operation's facts (#60), and their messages.

PP = TYPE_URI_PARTNER_PROFILES
OWNS = "stored.owner == requester.iri"
OWNER_ONLY = "Only the owner can change it."
ASSIGNEE_ONLY = "Only the assignee of the checklist's current step can change it."
WORKFLOW_ERROR = "http://api.openteams.com/http-problem/workflow-transition-invalid"
NOTE = WORKFLOW_NOTE_TYPE_URI

# As tests/test_core_workflow.py's (which imports DRF).
NOTE_POLICY = {
    "resource_type": NOTE,
    "rbac_context": "a",
    "initial_states": {"draft": 'state == "draft"'},
    "states": {"published": 'state == "published"'},
    "transitions": {"publish": {"from": "draft", "to": "published"}},
}
DRAFT = {"state": "draft", "rbac_context": "a"}
PUBLISHED = {"state": "published", "rbac_context": "a"}
SHARED_POLICY = {
    "resource_type": NOTE,
    "initial_states": {"any": "true"},
    "states": {},
    "transitions": {},
}
NOT_AUTHORIZED = (
    "The user isn't authorized to perform this state transition on this resource."
)


def iri_of(user):
    """`user`'s IRI, as the ``requester`` fact names it."""
    return iris.user_iri(RequestFactory().get("/"), user)


def owned_by(message=OWNER_ONLY):
    """A PUT of partner profiles conditioned on its requester owning the
    stored one, with `message` (``None``: none)."""
    condition = {"condition": OWNS}
    if message is not None:
        condition["message"] = message
    return {PP: condition}


def a_profile(front_end, owner, **content):
    api_url(front_end, "partner-profiles-list")
    return ResourceRegistration.register(
        {"name": "theirs", "owner": iri_of(owner), "rbac_context": "q", **content},
        "partner-profiles",
    )


def put_profile(front_end, user, profile, body=None, status=403):
    """`user`'s PUT of `body` (by default the stored content, renamed) over
    `profile`: its status is `status`; its body, parsed."""
    if body is None:
        body = dict(profile.content, display_name="changed")
    client = Client()
    client.force_login(user)
    response = client.put(
        api_url(front_end, "partner-profiles-detail", args=[profile.pk]),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(profile.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == status, response.content
    return json.loads(response.content)


@pytest.mark.django_db
def test_403_carries_the_grant_message(front_end):
    """The object check refuses (another's profile, which the requester may
    read): the 403 carries the message of the condition that refused it."""
    other = user_with(({"http.GET": [PP], "http.PUT": owned_by()}, "q"))
    profile = a_profile(front_end, UserFactory())
    body = put_profile(front_end, other, profile)
    assert body == {**FORBIDDEN[True], "reasons": [OWNER_ONLY]}
    assert Resource.objects.get(pk=profile.pk).content == profile.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "condition, message",
    [
        # Refuses under the stored content the write replaces; would allow
        # under none (the facts outside the write's checks).
        ("stored == null", "Only what is not stored yet."),
        # Refuses under either.
        ('stored != null && stored.name == "nope"', "Only the one named nope."),
    ],
    ids=["refuses-only-under-the-facts", "refuses-under-either"],
)
def test_reasons_are_those_of_the_writes_facts(front_end, condition, message):
    """A PUT's reasons are its conditions evaluated with the write's facts
    (``stored``: the content it replaces), as its checks evaluated them,
    never outside them."""
    me = user_with(
        (
            {
                "http.GET": [PP],
                "http.PUT": {PP: {"condition": condition, "message": message}},
            },
            "q",
        )
    )
    profile = a_profile(front_end, me)
    body = put_profile(front_end, me, profile)
    assert body == {**FORBIDDEN[True], "reasons": [message]}


@pytest.mark.django_db
def test_reasons_name_only_the_conditions_that_refused(front_end):
    """A workflow policy stored (server-side) in two contexts governs both:
    its update is checked in each (``check_every_context_of_policy``). The
    grant in "a" allows (``stored`` is the policy the write replaces), the
    one in "b" refuses: the 403 carries only the refusing grant's message,
    the conditions evaluated with the write's facts. Evaluated without them
    (``stored`` null), the grant in "a" would refuse too, and its message
    show."""
    never = "Never in b."
    stored_is_ours = {
        "condition": f'stored.resource_type == "{NOTE}"',
        "message": "Only the notes' policy.",
    }
    refuses = {"condition": 'stored.resource_type == "nope"', "message": never}
    me = user_with(
        ({"http.GET": [WFP], "http.PUT": {WFP: stored_is_ours}}, "a"),
        ({"http.GET": [WFP], "http.PUT": {WFP: refuses}}, "b"),
    )
    api_url(front_end, "workflow-policies-list")
    shared = ResourceRegistration.register(
        dict(SHARED_POLICY, rbac_context=["a", "b"]), "workflow-policies"
    )
    client = Client()
    client.force_login(me)
    response = client.put(
        api_url(front_end, "workflow-policies-detail", args=[shared.pk]),
        json.dumps(dict(SHARED_POLICY, rbac_context="a")),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(shared.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 403, response.content
    assert json.loads(response.content) == {**FORBIDDEN[True], "reasons": [never]}
    assert Resource.objects.get(pk=shared.pk).content == shared.content


def participant(*, message=ASSIGNEE_ONLY, reads_policy=True):
    """A Participant in "org" (spec, "The app's rule, as grants"): the
    in-place update and ``submit``, only for the assignee of the step the
    stored checklist is in, with `message` (``None``: none)."""
    condition = scrud_workflow(["__SAME_STATE__", "submit"], when=ASSIGNEE_ACTS)
    if message is not None:
        condition["message"] = message
    reads = [CHECKLIST, WFP] if reads_policy else [CHECKLIST]
    return user_with(({"http.GET": reads, "http.PUT": {CHECKLIST: condition}}, "org"))


def put_checklist(front_end, user, resource, status=400):
    client = Client()
    client.force_login(user)
    response = client.put(
        api_url(front_end, "todos-detail", args=[resource.pk]),
        json.dumps(dict(resource.content, answers={"q1": "no"})),
        content_type="application/json",
        HTTP_IF_MATCH="*",
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == status, response.content
    return json.loads(response.content)


@pytest.mark.django_db
def test_workflow_refusal_carries_when_messages(front_end):
    """A non-assignee's update: the workflow check refuses it (its ``when``
    is false), with the message of the ``scrud_workflow`` condition."""
    resource = checklist(front_end, UserFactory())
    body = put_checklist(front_end, participant(), resource)
    assert body["type"] == WORKFLOW_ERROR
    assert body["message"] == NOT_AUTHORIZED
    assert body["reasons"] == [ASSIGNEE_ONLY]
    assert Resource.objects.get(pk=resource.pk).content == resource.content


@pytest.mark.django_db
def test_hidden_refusals_carry_none(front_end):
    """A refusal that hides what the requester may not read carries no
    reasons: the 404 of an item they may not read, and the workflow error
    under a policy they may not read."""
    writer = user_with(({"http.PUT": owned_by()}, "q"))
    profile = a_profile(front_end, UserFactory())
    client = Client()
    client.force_login(writer)
    response = client.put(
        api_url(front_end, "partner-profiles-detail", args=[profile.pk]),
        json.dumps(dict(profile.content, display_name="changed")),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(profile.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 404
    assert "reasons" not in json.loads(response.content)
    assert OWNER_ONLY not in response.content.decode()

    resource = checklist(front_end, UserFactory())
    body = put_checklist(front_end, participant(reads_policy=False), resource)
    assert body["detail"] == HiddenWorkflowTransitionError.MESSAGE
    assert "reasons" not in body
    assert ASSIGNEE_ONLY not in json.dumps(body)


def anonymous_policy(reads):
    """``POLICY_FOR_UNAUTHENTICATED`` granting the PUT of ``NOT_DONE`` (and,
    when `reads`, the GET) of to-dos in the default context. A settings
    default gives a condition with a message in its list form (scoped-rbac's
    ``docs/policies.rst``): an object mapping the resource type to it, two
    levels down."""
    actions = {"http.PUT": [{TYPE_URI_TODO: NOT_DONE}]}
    if reads:
        actions["http.GET"] = [TYPE_URI_TODO]
    return {DEFAULT_CONTEXT: actions}


@pytest.mark.django_db
@UNIFORM
@pytest.mark.parametrize("reads", [True, False], ids=["reader", "non-reader"])
@test_context
def test_anonymous_gets_401_with_reasons(front_end, settings, uniform, reads):
    """The anonymous user's refusal is a 401, carrying its reasons when they
    may read the item (ruling R5), as anyone's 403 does."""
    settings.SCOPED_RBAC = {
        **settings.SCOPED_RBAC,
        "UNIFORM_ERRORS": uniform,
        "POLICY_FOR_UNAUTHENTICATED": anonymous_policy(reads),
    }
    todo = a_todo(front_end)
    When.http.put(
        api_url(front_end, "todos-detail", args=[todo.pk]),
        data=json.dumps(DONE),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(todo.etag),
        HTTP_ACCEPT="application/json",
    )
    Then.http.status_code_is(401)
    body = json.loads(Http.response.content)
    if uniform:
        refused = problems.error_problem(401)
    else:
        refused = {"detail": "Authentication credentials were not provided."}
    assert body == ({**refused, "reasons": [MESSAGE]} if reads else refused)


@pytest.mark.django_db
@UNIFORM
@test_context
def test_no_messages_answer_as_before(front_end, settings, uniform):
    """Conditions without a message: the 403 is the one every refusal had
    before (`FORBIDDEN`, written as before), and so is the workflow error."""
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "UNIFORM_ERRORS": uniform}
    todo = a_todo(front_end)
    reader = assign_role(
        {
            "http.GET": [TYPE_URI_TODO],
            "http.PUT": {TYPE_URI_TODO: {"condition": 'status != "done"'}},
        },
        DEFAULT_CONTEXT,
    )
    body = put_done(front_end, reader, todo)
    assert body == FORBIDDEN[uniform]
    assert (
        Http.response.content
        == json.dumps(FORBIDDEN[uniform], separators=(",", ":")).encode()
    )
    assert Http.response["Content-Type"] == (
        "application/problem+json" if uniform else "application/json"
    )

    resource = checklist(front_end, UserFactory())
    policy = Resource.objects.filter(resource_type__slug="workflow-policies").get()
    client = Client()
    client.force_login(participant(message=None))
    response = client.put(
        api_url(front_end, "todos-detail", args=[resource.pk]),
        json.dumps(dict(resource.content, answers={"q1": "no"})),
        content_type="application/json",
        HTTP_IF_MATCH="*",
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 400, response.content
    assert response["Content-Type"] == "application/problem+json"
    # As the workflow error was written before (tests/test_workflow_contexts.py's
    # assert_generic_workflow_error, here naming the policy and the states).
    policy_url = "http://testserver" + api_url(
        front_end, "workflow-policies-detail", args=[policy.pk]
    )
    assert response.content == (
        b'{"type":"http://api.openteams.com/http-problem/workflow-transition-invalid",'
        b'"title":"Invalid workflow transition",'
        b'"detail":"The user isn\'t authorized to perform this state transition on '
        b'this resource.",'
        b'"policy":"' + policy_url.encode() + b'",'
        b'"prior_state":"filling","proposed_state":"filling",'
        b'"message":"The user isn\'t authorized to perform this state transition on '
        b'this resource.",'
        b'"status":400}'
    )


def _user(client, *grants):
    """A user holding each ``(role definition, context)`` of `grants`,
    logged in on `client`."""
    user = User.objects.create(username=f"user-{User.objects.count()}")
    for definition, context in grants:
        role = Role(definition=definition, etag="r", modified_at=SETUP_TIME)
        role.save()
        RoleAssignment(
            user=user, role=role, rbac_context=context, etag="a", modified_at=SETUP_TIME
        ).save()
    client.force_login(user)
    return user


def _owned_profile(client):
    """A profile owned by someone, and a reader in its context whose PUT
    the owner's condition refuses."""
    _user(client, ({"http.GET": [PP], "http.PUT": owned_by()}, "a"))
    profile = registration.ResourceRegistration.register(
        {"name": "x", "owner": "nobody", "rbac_context": "a"}, "partner-profiles"
    )
    return {"item": profile.pk}


def _refused_note(client):
    """A note in draft, and a writer whose ``scrud_workflow`` condition
    (with a message) does not authorize ``publish``."""
    policy = registration.ResourceRegistration.register(
        dict(NOTE_POLICY), "workflow-policies"
    )
    note = registration.ResourceRegistration.register(dict(DRAFT), "workflow-notes")
    condition = {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": ["retract"],
        },
        "message": "Only retracting.",
    }
    _user(
        client,
        (
            {
                "http.GET": [WORKFLOW_NOTE_TYPE_URI, WFP],
                "http.PUT": {WORKFLOW_NOTE_TYPE_URI: condition},
            },
            "a",
        ),
    )
    # The refusal names the policy's URL: its key, which differs between the
    # front ends' runs on a database server, is normalized as `{policy}`.
    return {"item": note.pk, "policy": policy.pk}


def _if_match(keys):
    return {"If-Match": quote_etag(Resource.objects.get(pk=keys["item"]).etag)}


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.urls("tests.parity_urls")
@pytest.mark.parametrize(
    "case, status, reasons",
    [
        (
            Case(
                "refused-put-with-a-message",
                "PUT",
                "{mount}partner-profiles/{item}/",
                _owned_profile,
                body={"name": "y", "owner": "nobody", "rbac_context": "a"},
                headers=_if_match,
            ),
            403,
            [OWNER_ONLY],
        ),
        (
            Case(
                "refused-transition-with-a-message",
                "PUT",
                "{mount}workflow-notes/{item}/",
                _refused_note,
                body=dict(PUBLISHED),
                headers=_if_match,
            ),
            400,
            ["Only retracting."],
        ),
    ],
    ids=["403", "workflow"],
)
def test_front_ends_agree(case, status, reasons):
    """The parity harness (`tests.front_ends.parity`): each refusal is
    answered alike, reasons included."""
    with override_settings(ROOT_URLCONF="tests.parity_urls"):
        serve_both()
        drf, ninja = parity(case)
    assert drf.status == status, drf
    assert json.loads(drf.body)["reasons"] == reasons
    assert drf == ninja


def ui_put(user, profile, **headers):
    Given.http.force_login(user)
    When.http.put(
        ui_url(reverse("partner-profiles-detail", args=[profile.pk])),
        data=json.dumps(dict(profile.content, display_name="changed")),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(profile.etag),
        HTTP_HX_REQUEST="true",
        **headers,
    )
    Then.http.status_code_is(403)
    return Http.response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("pointer", [None, ""], ids=["notice", "form"])
@test_context
def test_ui_shows_reasons(settings, pointer):
    """A refused htmx PUT to the item page shows the reasons under the
    error's title, once, escaped."""
    settings.ROOT_URLCONF = UI_URLCONF
    message = "Only the owner can change it. <b>Ask them.</b>"
    other = user_with(({"http.GET": [PP], "http.PUT": owned_by(message)}, "q"))
    reverse("partner-profiles-list")
    profile = ResourceRegistration.register(
        {"name": "theirs", "owner": "nobody", "rbac_context": "q"},
        "partner-profiles",
    )
    headers = {}
    if pointer is not None:
        headers = {"HTTP_SCRUD_UI_POINTER": pointer, "HTTP_SCRUD_UI_SCOPE": "main"}
    text = ui_put(other, profile, **headers)
    escaped = "Only the owner can change it. &lt;b&gt;Ask them.&lt;/b&gt;"
    assert text.count(escaped) == 1, text
    assert "<b>Ask them." not in text
    assert text.index("Forbidden") < text.index(escaped)


# The rule is one for every route of scrud's: an app's own models' too
# (ruling R6).

GENERIC_NOTE = NOTE
NOT_THAT_TEXT = "Not that text."
NOT_DONE_TEXT = {"condition": 'text != "done"', "message": NOT_THAT_TEXT}


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("reads", [True, False], ids=["reader", "non-reader"])
def test_an_own_model_views_refusal_tells_its_readers_alone(reads):
    """``GenericViewMixin`` (``tests.urls.NoteViewSet``): a refused PUT
    carries its reasons to a requester who may read the note, and none to
    one who may not."""
    reverse("generic-notes-list")
    note = Note.objects.create(
        text="x", rbac_context="", etag=uuid4().hex, modified_at=now()
    )
    definition = {"http.PUT": {GENERIC_NOTE: NOT_DONE_TEXT}}
    if reads:
        definition["http.GET"] = [GENERIC_NOTE]
    client = Client()
    client.force_login(assign_role(definition, DEFAULT_CONTEXT))
    response = client.put(
        reverse("generic-notes-detail", args=[note.pk]),
        json.dumps({"text": "done", "rbac_context": ""}),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(note.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 403, response.content
    refused = FORBIDDEN[True]
    expected = {**refused, "reasons": [NOT_THAT_TEXT]} if reads else refused
    assert json.loads(response.content) == expected


def article_put(user, article, body):
    client = Client()
    client.force_login(user)
    return client.put(
        f"/api/articles/{article.pk}/",
        json.dumps(body),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )


def an_article():
    with transitions.checked_save(Article):
        return Article.objects.create(title="t", state="draft", rbac_context="a")


@pytest.mark.django_db
@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.parametrize("reads", [True, False], ids=["reader", "non-reader"])
def test_an_own_model_routes_refusal_tells_its_readers_alone(reads):
    """A hand-written ninja router of an app's own model
    (``tests.own_models``, through ``ModelWorkflow.covered``): a PUT its
    request check refuses carries its reasons to a requester who may read
    the article, and none to one who may not."""
    article = an_article()
    message = "Not that title."
    definition = {
        "http.PUT": {ARTICLE: {"condition": 'title != "x"', "message": message}}
    }
    if reads:
        definition["http.GET"] = [ARTICLE]
    user = assign_role(definition, "a")
    body = {"title": "x", "state": "draft", "rbac_context": "a"}
    response = article_put(user, article, body)
    assert response.status_code == 403, response.content
    refused = FORBIDDEN[True]
    expected = {**refused, "reasons": [message]} if reads else refused
    assert json.loads(response.content) == expected


@pytest.mark.django_db
@pytest.mark.urls("tests.own_model_urls")
def test_an_own_model_writes_reasons_read_its_facts():
    """An own model's write is checked outside scrud's ``entry``: its
    ``save_checked`` records its facts and clears them when it ends, before
    the route's error answer. The reasons of its object check, made on the
    row as stored (``stored`` the row, not null), are read before then:
    a condition that refuses only under the stored row shows its message."""
    article = an_article()
    message = "Only what is not stored yet."
    user = assign_role(
        {
            "http.GET": [ARTICLE],
            "http.PUT": {ARTICLE: {"condition": "stored == null", "message": message}},
        },
        "a",
    )
    body = {"title": "t", "state": "draft", "rbac_context": "a"}
    response = article_put(user, article, body)
    assert response.status_code == 403, response.content
    assert json.loads(response.content) == {**FORBIDDEN[True], "reasons": [message]}


@pytest.mark.django_db
@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.parametrize("reads", [True, False], ids=["reader", "non-reader"])
@pytest.mark.parametrize("condition", ['title != "t"', 'stored.title != "t"'])
def test_an_own_model_delete_tells_its_readers_alone(reads, condition):
    """``ModelWorkflow.delete`` (the entry point of a hand-written route's
    delete): its refusal carries its reasons to a requester who may read
    the article, and none to one who may not. Neither condition can be
    decided before the lookup (a body-less DELETE has no ``title``, and
    ``stored`` is unknown there), so the row's object check decides, as on
    scrud's resource routes (follow-up ``own-model-stored-in-object-check``).
    ``Article`` gives a condition no fields (no ``to_cel()``), so
    ``title != "t"`` is undetermined there too, and ``stored.title`` reads
    its workflow state, titled "t": both refuse, with ``AccessDenied`` for
    a reader and ``ObjectNotFound`` (the hiding rule, a 404 with no
    reasons) for anyone else, where the strict request check refused them
    both with ``AccessDenied``."""
    article = an_article()
    message = "Not that article."
    definition = {
        "http.DELETE": {ARTICLE: {"condition": condition, "message": message}}
    }
    if reads:
        definition["http.GET"] = [ARTICLE]
    request = RequestFactory().delete(f"/api/articles/{article.pk}/")
    request.user = assign_role(definition, "a")
    request._dont_enforce_csrf_checks = True  # as the route's client is
    refusal = access.AccessDenied if reads else access.ObjectNotFound
    with pytest.raises(access.AccessError) as refused:
        ARTICLE_WORKFLOW.delete(request, instance=article)
    assert type(refused.value) is refusal
    reasons = tuple(getattr(refused.value, "reasons", None) or ())
    assert reasons == ((message,) if reads else ())
    assert Article.objects.filter(pk=article.pk).exists()


@pytest.mark.django_db
def test_a_transition_a_narrow_check_refuses_names_no_condition():
    """A workflow refusal a type's narrow check makes (its policy allowed the
    transition) carries no reasons: no condition of the requester refused
    it, and one that did not allow it in another grant is unrelated."""
    reverse("todos-list")
    registration.workflow_policy_resource_type()
    registration.ResourceRegistration.register(dict(NOTE_POLICY), "workflow-policies")
    may_publish = {
        "http.GET": [NOTE, registration.WORKFLOW_POLICY_TYPE_URI],
        "http.PUT": {
            NOTE: {
                "condition": {
                    "operator": "scrud_workflow",
                    "authorized_transitions": ["publish"],
                }
            }
        },
    }
    unrelated = {"http.PUT": {NOTE: {"condition": "false", "message": "Unrelated."}}}
    request = RequestFactory().put("/")
    request.user = user_with((unrelated, "a"), (may_publish, "a"))
    write = Update(prior=DRAFT, proposed=PUBLISHED, readable=lambda: True, stored_pk=1)
    with pytest.raises(WorkflowTransitionError) as refused:
        workflow_check(request, type_iri=NOTE, write=write, narrow=[lambda *a: False])
    assert type(refused.value) is WorkflowTransitionError
    assert refused.value.reasons == ()
    assert "reasons" not in refused.value.response_data(None)
    # Without the narrow check the policy allows it.
    request = RequestFactory().put("/")
    request.user = user_with((unrelated, "a"), (may_publish, "a"))
    workflow_check(request, type_iri=NOTE, write=write)


@pytest.mark.django_db
def test_an_object_filter_leaves_no_reasons_recorded():
    """The object checks a list's or a readability's filter asks of each row
    (``meets_object_checks``) are not a refusal: the reasons of a row they
    leave out are not left recorded on the request, where a later refusal
    without reasons of its own would answer with them."""
    from scrud_django.core.requirements import GrantsLeaf, meets_object_checks

    request = RequestFactory().get("/")
    request.user = assign_role(
        {"http.GET": {TYPE_URI_TODO: {"condition": "false", "message": MESSAGE}}},
        DEFAULT_CONTEXT,
    )
    row = {"status": "x", "rbac_context": DEFAULT_CONTEXT}
    assert not meets_object_checks([GrantsLeaf(TYPE_URI_TODO)], request, row)
    assert access.recorded_reasons(request) == ()


@pytest.mark.drf
@pytest.mark.django_db
def test_the_workflow_validators_refusals_are_the_cores():
    """``WorkflowValidator.authorize`` and ``authorize_without_policy`` (the
    DRF adapter's, kept for code calling them) refuse as the core's do,
    with the messages of the conditions that refused."""
    from types import SimpleNamespace

    from rest_framework.exceptions import PermissionDenied

    from scrud_django.drf.validators import WorkflowValidator

    only_retracting = {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": ["retract"],
        },
        "message": "Only retracting.",
    }
    request = RequestFactory().put("/")
    request.user = user_with(({"http.PUT": {NOTE: only_retracting}}, "a"))
    context = SimpleNamespace(
        context={"request": request}, resource_type=SimpleNamespace(type_uri=NOTE)
    )
    policy = SimpleNamespace(reference=None)
    publish = SimpleNamespace(
        transition="publish", prior_state="draft", proposed_state="published"
    )
    validator = WorkflowValidator()
    with pytest.raises(WorkflowTransitionError) as refused:
        validator.authorize(policy, publish, "a", context, dict(PUBLISHED))
    assert refused.value.reasons == ("Only retracting.",)
    with pytest.raises(PermissionDenied) as denied:
        validator.authorize_without_policy("a", context, dict(PUBLISHED))
    assert tuple(denied.value.reasons) == ("Only retracting.",)


@pytest.mark.drf
@pytest.mark.django_db
def test_an_own_model_view_whose_queryset_fails_withholds_the_reasons():
    """``GenericViewMixin.refusal_shows_reasons`` of a view whose
    ``get_queryset`` raises (a database error, an adopter's bug): the
    refusal is answered as it is, without its reasons (fail closed), not as
    a 500."""
    from rest_framework.exceptions import PermissionDenied
    from rest_framework.test import APIRequestFactory, force_authenticate

    from tests.urls import NoteViewSet

    class FailingNotes(NoteViewSet):
        failing = False

        def get_queryset(self):
            # Once the refusal is raised: what the error answer asks.
            if self.failing:
                raise RuntimeError("the queryset fails")
            return super().get_queryset()

        def update(self, request, slug):
            self.failing = True
            exc = PermissionDenied()
            exc.reasons = (NOT_THAT_TEXT,)
            raise exc

    reverse("generic-notes-list")
    request = APIRequestFactory().put(
        "/", {"text": "done"}, format="json", HTTP_ACCEPT="application/json"
    )
    force_authenticate(request, UserFactory(is_staff=True, is_superuser=True))
    response = FailingNotes.as_view({"put": "update"})(request, slug="1")
    assert response.status_code == 403, response.data
    assert "reasons" not in response.data


SECRET_ROLE_MESSAGE = "SECRET: roles of context a"


def _unreadable_role(client):
    """A role in context "a", and a writer there who may not read roles:
    their PUT's condition (with a message) refuses."""
    role_iri = Role.resource_type.iri
    _user(
        client,
        (
            {
                "http.PUT": {
                    role_iri: {"condition": "false", "message": SECRET_ROLE_MESSAGE}
                }
            },
            "a",
        ),
    )
    role = Role(definition={"http.GET": ["tests://R"]}, rbac_context="a")
    role.save()
    Role.objects.filter(pk=role.pk).update(etag="fixed", modified_at=SETUP_TIME)
    return {"role": role.pk}


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.urls("tests.parity_urls")
@pytest.mark.xfail(
    strict=True,
    reason="follow-up refusal-reasons-to-non-readers: scoped-rbac's own routes "
    "(roles, role assignments) send a refusal's reasons to non-readers",
)
def test_scoped_rbacs_role_routes_tell_non_readers_nothing():
    """A writer who may not read a role, refused at the PUT's request check
    by a condition with a message: the answer carries no reasons, as
    scrud's routes answer it. Not yet (follow-up
    ``refusal-reasons-to-non-readers``): the two front ends agree on
    sending them."""
    case = Case(
        "role-put-by-a-non-reader",
        "PUT",
        "{mount}roles/{role}/",
        _unreadable_role,
        body={"definition": {"http.GET": ["tests://R"]}, "rbac_context": "a"},
        headers={"If-Match": '"fixed"'},
    )
    with override_settings(ROOT_URLCONF="tests.parity_urls"):
        serve_both()
        drf, ninja = parity(case)
    assert drf == ninja
    assert SECRET_ROLE_MESSAGE not in drf.body, drf


NOT_CHANGED = {"condition": 'display_name != "changed"', "message": "Not that name."}


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize(
    "route",
    ["partner-profiles-detail", "object-for-checks-partner-profiles-detail"],
    ids=["grants", "own-object-checks"],
)
def test_a_drf_readers_refusal_keeps_its_reasons(route):
    """A reader's PUT refused by a condition with a message, on a DRF item
    route, carries its reasons: also on a view whose ``IsAuthorized``
    overrides its object checks (``tests.urls.ViewCheckedIsAuthorized``),
    whose readability (asked by the error answer) runs those object checks
    on a copy of the request sharing its record of reasons."""
    profile = a_profile("drf", UserFactory())
    reader = assign_role({"http.GET": [PP], "http.PUT": {PP: NOT_CHANGED}}, "q")
    client = Client()
    client.force_login(reader)
    response = client.put(
        reverse(route, args=[profile.pk]),
        json.dumps(dict(profile.content, display_name="changed")),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(profile.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 403, response.content
    assert json.loads(response.content)["reasons"] == [NOT_CHANGED["message"]]


@pytest.mark.drf
@pytest.mark.django_db
def test_a_resource_view_whose_readability_fails_withholds_the_reasons():
    """``ResourceViewMixin.refusal_shows_reasons`` of a view whose
    readability check raises (a database error, an adopter's bug): the
    refusal is answered as it is, without its reasons (fail closed), not as
    a 500."""
    from rest_framework.exceptions import PermissionDenied
    from rest_framework.test import APIRequestFactory, force_authenticate

    from scrud_django.drf.views import ResourceViewSet

    class FailingResources(ResourceViewSet):
        failing = False

        def object_readable(self, request, obj):
            # Once the refusal is raised: what the error answer asks.
            if self.failing:
                raise RuntimeError("the readability check fails")
            return super().object_readable(request, obj)

        def update(self, request, slug):
            self.failing = True
            exc = PermissionDenied()
            exc.reasons = (OWNER_ONLY,)
            raise exc

    profile = a_profile("drf", UserFactory())
    request = APIRequestFactory().put(
        "/", dict(profile.content), format="json", HTTP_ACCEPT="application/json"
    )
    force_authenticate(request, UserFactory(is_staff=True, is_superuser=True))
    view = FailingResources.as_view(
        {"put": "update"}, resource_type_name="partner-profiles"
    )
    response = view(request, slug=str(profile.pk))
    assert response.status_code == 403, response.data
    assert "reasons" not in response.data
