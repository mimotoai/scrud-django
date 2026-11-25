"""A hand-written, plain ``NinjaAPI`` beside scrud's versions
(`tests.versioned_urls`' ``V0``, at ``/v0/``, namespace ``legacy``) writes
the governed ``tests.Post`` through ``ModelWorkflow.write`` and
``ModelWorkflow.delete`` (`tests.versioned.legacy_posts`): the same RBAC
and workflow checks a scrud own-model route applies, the same stored
policy and grants deciding the same transitions as through v1 and v2, and
the same signals, actions and decisions, labelled ``"v0"``. Its routes map
the errors these raise to the legacy body ``{"error": <code>, "message":
<str>}`` (a 500's message generic, its own logged). The legacy API is no scrud API: it is never noted, never checked
as one, and never resolved into by the UI."""

import logging

import pytest
from django.test import RequestFactory, override_settings
from django.urls import resolve
from scoped_rbac import access

from scrud_django.checks import check_api_namespaces, check_drf_registrations_routed
from scrud_django.core import transitions
from scrud_django.core.signals import scrud_post_delete, scrud_post_save
from scrud_django.core.urls import (
    _NO_API,
    api_namespaces,
    api_route_name,
    serving_api_namespace,
)
from scrud_django.exceptions import (
    CheckedBodyMismatch,
    HiddenWorkflowTransitionError,
    WorkflowTransitionError,
)
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import WORKFLOW_POLICY_TYPE_URI

from .fixtures import assign_role
from .models import Post
from .versioned import POST, POST_POLICY
from .workflow_actions import post_calls

VERSIONED = pytest.mark.urls("tests.versioned_urls")

#: Each scrud version's base URL, and its names of the post's title and
#: state (v0 writes the model's own names).
BASES = {"v1": "/v1/", "v2": "/x/v2/"}
FIELDS = {"v1": ("title", "state"), "v2": ("headline", "status")}
READ = {"http.GET": [POST, f"{POST}/list", WORKFLOW_POLICY_TYPE_URI]}
#: `tests.test_versioned_workflow`'s writer's grants, and DELETE.
WRITER = {**READ, "http.POST": [POST], "http.PUT": [POST], "http.DELETE": [POST]}
WORKFLOW_CODE = "workflow_transition_invalid"


@pytest.fixture
def served(db):
    """`tests.versioned_urls` loaded, and the types its versions serve
    registered in the test's transaction, each for its version
    (`tests.test_versioned_api.served`)."""
    from tests.versioned_urls import V1, V2

    for api in (V1, V2):
        for spec in api.scrud_declaration.types:
            spec.register(version=api.scrud_version.label)


@pytest.fixture
def post_policy(db):
    """`tests.versioned.POST_POLICY` stored, as
    `tests.test_versioned_workflow` stores it: in context "a", a draft is
    published only with a title."""
    workflow_policy_resource_type()
    return ResourceRegistration.register(POST_POLICY, "workflow-policies")


@pytest.fixture
def writer(client):
    """A non-superuser who may read, create, update and delete posts, and
    read workflow policies, in context "a"."""
    client.force_login(assign_role(WRITER, "a"))
    return client


@pytest.fixture
def received():
    """Every ``scrud_post_save`` and ``scrud_post_delete`` of a post sent
    while the test runs, as keyword dicts."""
    sent = []

    def receiver(sender, **kwargs):
        if kwargs.get("resource_type_uri") == POST:
            sent.append(kwargs)

    for signal in (scrud_post_save, scrud_post_delete):
        signal.connect(receiver, weak=False, dispatch_uid="test-v0-writes")
    yield sent
    for signal in (scrud_post_save, scrud_post_delete):
        signal.disconnect(dispatch_uid="test-v0-writes")


@pytest.fixture
def calls():
    """`tests.workflow_actions.post_calls`, emptied before and after."""
    post_calls.clear()
    yield post_calls
    post_calls.clear()


def _draft(title):
    """A draft post in context "a", saved as the toolkit saves it."""
    with transitions.checked_save(Post):
        return Post.objects.create(title=title, state="draft", rbac_context="a")


def _v0_update(client, post, **values):
    """``POST /v0/posts/<pk>/`` of `values`: the legacy update."""
    return client.post(f"/v0/posts/{post.pk}/", values, content_type="application/json")


def _legacy_error(response, status, code):
    """`response`'s legacy error body, asserted to be `code` at `status`."""
    assert response.status_code == status, response.content
    body = response.json()
    assert set(body) == {"error", "message"}, body
    assert body["error"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    return body


def _v0_workflow():
    from tests.versioned_urls import V0_POST_WORKFLOW

    return V0_POST_WORKFLOW


def _request(user, method):
    """A `method` request of `user` to the legacy API, as a hand-written
    route gets it."""
    request = getattr(RequestFactory(), method)("/v0/posts/")
    request.user = user
    # As Django's test client does: the session's CSRF check passes.
    request._dont_enforce_csrf_checks = True
    return request


def _updater(post, values):
    def save():
        for name, value in values.items():
            setattr(post, name, value)
        post.save()
        return post

    return save


@pytest.mark.django_db
@VERSIONED
def test_a_v0_write_the_policy_forbids_is_refused(served, post_policy, writer):
    post = _draft("")
    response = _v0_update(writer, post, state="published", title="")
    _legacy_error(response, 400, WORKFLOW_CODE)
    stored = Post.objects.get(pk=post.pk)
    assert (stored.state, stored.title) == ("draft", "")


@pytest.mark.django_db
@VERSIONED
def test_a_v0_write_the_policy_allows_fires_the_same_actions(
    served,
    post_policy,
    writer,
    received,
    calls,
    caplog,
    django_capture_on_commit_callbacks,
):
    post = _draft("t")
    with (
        override_settings(SCRUD_WORKFLOW_ACTIONS=["tests.workflow_actions.posts"]),
        caplog.at_level(logging.WARNING, logger="scrud_django.workflow"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        response = _v0_update(writer, post, state="published")
    assert response.status_code == 200, response.content
    assert response.json()["state"] == "published"
    assert Post.objects.get(pk=post.pk).state == "published"
    # The on_transition["publish"] action ran once.
    assert [kind for kind, _ in calls] == ["publish"]
    (sent,) = received
    decision = sent["decision"]
    assert decision.checked is True
    assert decision.api_label == "v0"
    assert sent["api_label"] == "v0"
    assert sent["transitions"]["a"].transition == "publish"
    # A checked save: no "skipped the workflow check", no WARNING at all.
    assert [r for r in caplog.records if r.name == "scrud_django.workflow"] == []


@pytest.mark.django_db
@VERSIONED
def test_a_v0_create_is_checked_as_a_post_to_the_list(
    served, post_policy, writer, received
):
    response = writer.post(
        "/v0/posts/",
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    created = Post.objects.get(pk=response.json()["id"])
    assert (created.title, created.state) == ("t", "draft")
    (sent,) = received
    assert sent["action"] == "CREATE"
    assert sent["decision"].checked is True
    assert sent["api_label"] == "v0"
    assert sent["transitions"]["a"].transition == "__INITIALIZE__"
    # A create in no initial state is refused, as through v1.
    refused = writer.post(
        "/v0/posts/",
        {"title": "t", "state": "published", "rbac_context": "a"},
        content_type="application/json",
    )
    _legacy_error(refused, 400, WORKFLOW_CODE)
    assert Post.objects.count() == 1


@pytest.mark.django_db
@VERSIONED
def test_the_same_transitions_are_decided_through_v0_v1_and_v2(
    served, post_policy, writer
):
    # One stored policy, one set of grants: v0's refusal and allowance are
    # v1's and v2's.
    decided = {}
    for version in ("v0", *BASES):
        titled, untitled = _draft("t"), _draft("")
        answers = []
        for post in (titled, untitled):
            if version == "v0":
                response = _v0_update(writer, post, title=post.title, state="published")
            else:
                path = f"{BASES[version]}posts/{post.pk}/"
                title, state = FIELDS[version]
                response = writer.put(
                    path,
                    {title: post.title, state: "published", "rbac_context": "a"},
                    content_type="application/json",
                    HTTP_IF_MATCH=writer.get(path)["ETag"],
                )
            answers.append(response.status_code)
        decided[version] = answers
        assert Post.objects.get(pk=titled.pk).state == "published"
        assert Post.objects.get(pk=untitled.pk).state == "draft"
    assert decided == {"v0": [200, 400], "v1": [200, 400], "v2": [200, 400]}


@pytest.mark.django_db
@VERSIONED
def test_a_v0_post_update_is_authorized_by_put_grants(served, post_policy, client):
    # The legacy route updates with a POST: write checks it as scrud's
    # own-model route checks an update, a PUT to the item.
    client.force_login(assign_role({**READ, "http.PUT": [POST]}, "a"))
    post = _draft("t")
    response = _v0_update(client, post, state="published")
    assert response.status_code == 200, response.content
    assert Post.objects.get(pk=post.pk).state == "published"


@pytest.mark.django_db
@VERSIONED
def test_a_v0_post_update_is_not_authorized_by_post_grants(served, post_policy, client):
    client.force_login(assign_role({**READ, "http.POST": [POST]}, "a"))
    post = _draft("t")
    _legacy_error(_v0_update(client, post, state="published"), 403, "permission_denied")
    assert Post.objects.get(pk=post.pk).state == "draft"


@pytest.mark.django_db
@VERSIONED
def test_a_v0_write_without_a_grant_is_refused(served, post_policy, client):
    client.force_login(assign_role(READ, "a"))
    post = _draft("t")
    _legacy_error(_v0_update(client, post, state="published"), 403, "permission_denied")
    created = client.post(
        "/v0/posts/",
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    _legacy_error(created, 403, "permission_denied")
    assert Post.objects.get(pk=post.pk).state == "draft"
    assert Post.objects.count() == 1
    # A post the user may not read is missing, not forbidden, to a user who
    # may update posts elsewhere (one who may update none is refused first,
    # before any lookup, as scrud's routes refuse him).
    client.force_login(assign_role({**READ, "http.PUT": [POST]}, "a"))
    elsewhere = Post.objects.create(title="t", state="draft", rbac_context="b")
    _legacy_error(_v0_update(client, elsewhere, state="published"), 404, "not_found")
    assert Post.objects.get(pk=elsewhere.pk).state == "draft"


@pytest.mark.django_db
@VERSIONED
def test_a_v0_delete_is_checked_by_rbac_and_labelled(
    served, post_policy, client, received
):
    client.force_login(assign_role(READ, "a"))
    post = _draft("t")
    _legacy_error(client.delete(f"/v0/posts/{post.pk}/"), 403, "permission_denied")
    assert Post.objects.filter(pk=post.pk).exists()
    assert received == []

    client.force_login(assign_role({**READ, "http.DELETE": [POST]}, "a"))
    response = client.delete(f"/v0/posts/{post.pk}/")
    assert response.status_code == 204, response.content
    assert not Post.objects.filter(pk=post.pk).exists()
    (sent,) = received
    assert sent["action"] == "DELETE"
    assert sent["api_label"] == "v0"


@pytest.mark.django_db
@VERSIONED
def test_write_raises_the_own_model_routes_exceptions(served, post_policy):
    # Not translated: an RBAC refusal is scoped-rbac's AccessDenied (or
    # ObjectNotFound when hidden), a workflow refusal scrud's
    # WorkflowTransitionError, as tests.own_models' routes raise them.
    workflow = _v0_workflow()
    reader = assign_role(READ, "a")
    post = _draft("")
    with pytest.raises(access.AccessDenied):
        workflow.write(
            _request(reader, "post"),
            instance=post,
            values={"state": "published"},
            save=_updater(post, {"state": "published"}),
        )
    hidden = Post.objects.create(title="t", state="draft", rbac_context="b")
    with pytest.raises(access.ObjectNotFound):
        workflow.write(
            _request(assign_role({**READ, "http.PUT": [POST]}, "a"), "post"),
            instance=hidden,
            values={"state": "published"},
            save=_updater(hidden, {"state": "published"}),
        )
    with pytest.raises(access.AccessDenied):
        workflow.delete(_request(reader, "delete"), instance=post)
    writer = assign_role(WRITER, "a")
    with pytest.raises(WorkflowTransitionError) as raised:
        workflow.write(
            _request(writer, "patch"),
            instance=post,
            values={"state": "published"},
            save=_updater(post, {"state": "published"}),
        )
    assert not isinstance(raised.value, HiddenWorkflowTransitionError)
    assert Post.objects.get(pk=post.pk).state == "draft"
    # Allowed through a PATCH, checked as a PUT on a copy: the request the
    # route got is left as it was.
    titled = _draft("t")
    request = _request(writer, "patch")
    saved = workflow.write(
        request,
        instance=titled,
        values={"state": "published"},
        save=_updater(titled, {"state": "published"}),
        api_label="v0",
    )
    assert saved.state == Post.objects.get(pk=titled.pk).state == "published"
    assert request.method == "PATCH"


@pytest.mark.django_db
@VERSIONED
def test_a_save_that_saves_other_content_than_checked_is_refused(
    served, post_policy, received
):
    workflow = _v0_workflow()
    post = _draft("t")

    def archived():
        post.state = "archived"
        post.save()
        return post

    with pytest.raises(CheckedBodyMismatch):
        workflow.write(
            _request(assign_role(WRITER, "a"), "post"),
            instance=post,
            values={"state": "published"},
            save=archived,
        )
    assert Post.objects.get(pk=post.pk).state == "draft"
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_a_save_changing_a_field_the_policy_reads_beyond_the_values_is_refused(
    served, post_policy, received
):
    # values publish a titled draft (allowed); the save also empties the
    # title, which values do not name: the saved state is the values' on
    # the saved row, but its transition is not the checked one (an
    # untitled post is in no state).
    workflow = _v0_workflow()
    post = _draft("t")

    def untitled():
        post.state = "published"
        post.title = ""
        post.save()
        return post

    with pytest.raises(CheckedBodyMismatch) as raised:
        workflow.write(
            _request(assign_role(WRITER, "a"), "post"),
            instance=post,
            values={"state": "published"},
            save=untitled,
        )
    assert "other workflow transitions" in raised.value.diagnosis
    stored = Post.objects.get(pk=post.pk)
    assert (stored.state, stored.title) == ("draft", "t")
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_a_v0_save_writing_other_than_checked_answers_no_internals(
    served, post_policy, writer, received, monkeypatch, caplog
):
    # A Model.save override rewriting a checked value: the route's bug, a
    # 500 whose message (the model, its key, the type IRI, the fields) is
    # logged, never answered.
    original = Post.save

    def rewriting(self, *args, **kwargs):
        self.body = "rewritten"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Post, "save", rewriting)
    with caplog.at_level(logging.ERROR):
        response = writer.post(
            "/v0/posts/",
            {"title": "t", "body": "text", "state": "draft", "rbac_context": "a"},
            content_type="application/json",
        )
    body = _legacy_error(response, 500, "checked_body_mismatch")
    assert body["message"] == CheckedBodyMismatch.default_detail, body
    for internal in ("tests.Post", POST, "body"):
        assert internal not in body["message"], body
    # Logged once, where it was raised (scrud_django.errors), not by the
    # route.
    (logged,) = [r for r in caplog.records if "tests.Post" in r.getMessage()]
    assert logged.name == "scrud_django.errors"
    assert logged.levelno == logging.ERROR
    assert POST in logged.getMessage()
    assert Post.objects.count() == 0
    assert received == []


@pytest.mark.django_db
@VERSIONED
def test_the_legacy_api_is_no_scrud_api(served):
    from tests.versioned_urls import V0

    assert V0.urls_namespace == "legacy"
    assert "legacy" not in api_namespaces()
    assert {"scrud-v1", "scrud-v2"} <= set(api_namespaces())
    assert check_api_namespaces(None) == []
    assert check_drf_registrations_routed(None) == []
    # Its routes share v1's names, in its own namespace: neither the UI's
    # route lookup nor a request resolved there lands in it.
    match = resolve("/v0/posts/1/")
    assert (match.namespace, match.url_name) == ("legacy", "post-detail")
    request = RequestFactory().get("/v0/posts/1/")
    request.resolver_match = match
    assert serving_api_namespace(request) is _NO_API
    for kind in ("list", "detail"):
        # Unbound, the lookup tries no version's namespace (a version's
        # route is found by naming it), so it finds nothing here: neither
        # v1's route by trial nor the legacy one.
        assert api_route_name("post", kind) is None
        # Named, each version's route is found within it, never legacy's.
        assert api_route_name("post", kind, namespace="scrud-v1") == (
            f"scrud-v1:post-{kind}"
        )
        assert api_route_name("post", kind, namespace="scrud-v2") == (
            f"x:scrud-v2:post-{kind}"
        )


@pytest.mark.django_db
@VERSIONED
def test_a_v0_write_records_its_outbox_event_labelled_and_a_refused_one_none(
    served, post_policy, writer, settings
):
    from scrud_django.outbox.models import OutboxEvent

    settings.SCRUD_OUTBOX = {"TYPES": [POST]}
    titled, untitled = _draft("t"), _draft("")
    assert _v0_update(writer, titled, state="published").status_code == 200
    (event,) = OutboxEvent.objects.all()
    assert event.api_label == "v0"
    assert event.type_uri == POST
    assert event.resource_pk == str(titled.pk)
    assert (event.action, event.checked) == ("UPDATE", True)
    # A refused write (the policy's, or RBAC's) records nothing.
    _legacy_error(_v0_update(writer, untitled, state="published"), 400, WORKFLOW_CODE)
    response = writer.post(
        "/v0/posts/",
        {"title": "t", "state": "draft", "rbac_context": "b"},
        content_type="application/json",
    )
    _legacy_error(response, 403, "permission_denied")
    assert OutboxEvent.objects.count() == 1


@pytest.mark.django_db
@VERSIONED
@pytest.mark.parametrize("api_label", ["v" * 65, 0, ""])
def test_a_label_the_outbox_cannot_record_is_refused_before_anything(
    served, post_policy, received, api_label
):
    # The outbox records the label in a 64-character column: a longer one
    # (or no string) would fail the insert inside the write's transaction,
    # on PostgreSQL and MySQL; it is refused first, nothing checked or saved.
    workflow = _v0_workflow()
    post = _draft("t")
    request = _request(assign_role(WRITER, "a"), "post")
    with pytest.raises(ValueError, match="api_label"):
        workflow.write(
            request,
            instance=post,
            values={"state": "published"},
            save=_updater(post, {"state": "published"}),
            api_label=api_label,
        )
    with pytest.raises(ValueError, match="api_label"):
        workflow.delete(request, instance=post, api_label=api_label)
    assert Post.objects.get(pk=post.pk).state == "draft"
    assert received == []
    # The longest label the column holds is written.
    saved = workflow.write(
        request,
        instance=post,
        values={"state": "published"},
        save=_updater(post, {"state": "published"}),
        api_label="v" * 64,
    )
    assert saved.state == "published"
    assert [sent["api_label"] for sent in received] == ["v" * 64]


EVENTS = pytest.mark.urls("tests.legacy_events_urls")


def _event_writer():
    from tests.legacy_events_urls import EVENT

    return assign_role(
        {"http.GET": [EVENT], "http.PUT": [EVENT], "http.POST": [EVENT]}, "a"
    )


def _event():
    from tests.legacy_events_urls import EVENT_WORKFLOW  # noqa: F401 (governs Event)

    from .models import Event

    with transitions.checked_save(Event):
        return Event.objects.create(title="t", rbac_context="a")


@pytest.mark.django_db
@EVENTS
def test_values_the_database_normalizes_are_the_checked_values(client):
    # An aware datetime at +02:00 is read back in UTC, and 1.5 at the
    # field's scale, 1.50: the saved state (EventOut's JSON) differs in its
    # text from the values' and is the same write.
    from .models import Event

    client.force_login(_event_writer())
    event = _event()
    response = client.post(
        f"/events/{event.pk}/",
        {"starts_at": "2026-11-24T10:00:00+02:00", "price": "1.5"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["starts_at"] == "2026-11-24T08:00:00Z"
    assert response.json()["price"] == "1.50"
    stored = Event.objects.get(pk=event.pk)
    assert stored.starts_at.isoformat() == "2026-11-24T08:00:00+00:00"
    assert str(stored.price) == "1.50"


@pytest.mark.django_db
@EVENTS
def test_save_checked_takes_values_the_field_normalizes():
    # The released own-model path, with values as a hand-written router may
    # pass them: an offset datetime, a decimal below the scale, a date as a
    # string the field parses.
    import datetime
    import decimal

    from tests.legacy_events_urls import EVENT_WORKFLOW

    from .models import Event

    event = _event()
    values = {
        "starts_at": datetime.datetime(
            2026, 11, 24, 10, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
        ),
        "price": decimal.Decimal("1.5"),
    }

    def save():
        for name, value in values.items():
            setattr(event, name, value)
        event.save()
        return event

    saved = EVENT_WORKFLOW.save_checked(
        _request(_event_writer(), "put"), instance=event, values=values, save=save
    )
    assert saved.price == decimal.Decimal("1.50")
    assert Event.objects.get(pk=event.pk).starts_at == values["starts_at"]
    # Another instant, or another amount, is another body.
    for name, other in (
        ("starts_at", values["starts_at"] + datetime.timedelta(minutes=1)),
        ("price", decimal.Decimal("1.51")),
    ):

        def drifted(name=name, other=other):
            for key, value in values.items():
                setattr(event, key, value)
            setattr(event, name, other)
            event.save()
            return event

        with pytest.raises(CheckedBodyMismatch) as raised:
            EVENT_WORKFLOW.save_checked(
                _request(_event_writer(), "put"),
                instance=event,
                values=values,
                save=drifted,
            )
        assert f"differs in {name}" in raised.value.diagnosis


@pytest.mark.django_db
@EVENTS
def test_the_legacy_event_route_answers_each_refusal_its_own_status(
    client, monkeypatch, caplog
):
    # A row the user may not read is a 404, not every AccessError a 403; a
    # save writing other than it checked is the route's 500, its diagnosis
    # logged and never answered.
    from tests.legacy_events_urls import EVENT

    from .models import Event

    client.force_login(_event_writer())
    with transitions.checked_save(Event):
        hidden = Event.objects.create(title="t", rbac_context="b")
    response = client.post(
        f"/events/{hidden.pk}/", {"title": "u"}, content_type="application/json"
    )
    assert response.status_code == 404, response.content
    assert response.json()["error"] == "not_found"
    client.force_login(assign_role({"http.GET": [EVENT], "http.POST": [EVENT]}, "a"))
    response = client.post(
        f"/events/{_event().pk}/", {"title": "u"}, content_type="application/json"
    )
    assert response.status_code == 403, response.content
    assert response.json()["error"] == "permission_denied"

    client.force_login(_event_writer())
    event = _event()
    original = Event.save

    def rewriting(self, *args, **kwargs):
        self.title = "rewritten"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Event, "save", rewriting)
    with caplog.at_level(logging.ERROR):
        response = client.post(
            f"/events/{event.pk}/", {"title": "u"}, content_type="application/json"
        )
    assert response.status_code == 500, response.content
    assert response.json() == {
        "error": "checked_body_mismatch",
        "message": CheckedBodyMismatch.default_detail,
    }
    assert "tests.Event" not in response.content.decode()
    (logged,) = [r for r in caplog.records if "tests.Event" in r.getMessage()]
    assert (logged.name, logged.levelno) == ("scrud_django.errors", logging.ERROR)
    assert Event.objects.get(pk=event.pk).title == "t"


def _rewriting_event_save(monkeypatch):
    """`Event.save` rewriting the title the route checked: every checked
    update of an event is a mismatch."""
    from .models import Event

    original = Event.save

    def rewriting(self, *args, **kwargs):
        self.title = "rewritten"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Event, "save", rewriting)


@pytest.mark.django_db
@EVENTS
def test_an_uncaught_mismatch_leaves_its_diagnosis_in_the_log_once(monkeypatch, caplog):
    # A plain NinjaAPI route that catches nothing: ninja re-raises the
    # error (DEBUG off) and Django answers its 500, whose traceback ends in
    # str(e), the generic detail. The diagnosis (the model, the key, the
    # IRI, the field) is in the log all the same, once, from the raise.
    from django.test import Client

    from tests.legacy_events_urls import EVENT

    from .models import Event

    event = _event()
    _rewriting_event_save(monkeypatch)
    client = Client(raise_request_exception=False)
    client.force_login(_event_writer())
    # (The test settings propagate a view's exception; served, it is a 500.)
    with (
        override_settings(DEBUG_PROPAGATE_EXCEPTIONS=False),
        caplog.at_level(logging.ERROR),
    ):
        response = client.put(
            f"/events/{event.pk}/", {"title": "u"}, content_type="application/json"
        )
    assert response.status_code == 500
    assert isinstance(response.exc_info[1], CheckedBodyMismatch)
    assert str(response.exc_info[1]) == CheckedBodyMismatch.default_detail
    assert "tests.Event" not in response.content.decode()
    diagnosed = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR
        and f"tests.Event pk {event.pk}" in r.getMessage()
        and EVENT in r.getMessage()
        and "differs in title" in r.getMessage()
    ]
    assert [r.name for r in diagnosed] == ["scrud_django.errors"]
    # Django's own record of the 500 names the path, not the diagnosis.
    assert any(r.name == "django.request" for r in caplog.records)
    assert Event.objects.get(pk=event.pk).title == "t"


@pytest.mark.django_db
@pytest.mark.drf
@EVENTS
def test_a_raised_mismatch_answered_by_scruds_handlers_logs_once(monkeypatch, caplog):
    # Raised once, answered by ninja's core answer and DRF's scrud handler,
    # each twice: one ERROR record, from the raise; answering adds none.
    from rest_framework.renderers import JSONRenderer
    from rest_framework.request import ForcedAuthentication, Request

    from scrud_django.core.errors import error_answer
    from scrud_django.drf.exceptions import scrud_exception_handler
    from tests.legacy_events_urls import EVENT_WORKFLOW

    event = _event()
    _rewriting_event_save(monkeypatch)
    values = {"title": "u"}
    user = _event_writer()

    def save():
        event.title = "u"
        event.save()
        return event

    with caplog.at_level(logging.ERROR):
        with pytest.raises(CheckedBodyMismatch) as raised:
            EVENT_WORKFLOW.write(
                _request(user, "post"),
                instance=event,
                values=values,
                save=save,
            )
        for _ in range(2):
            request = RequestFactory().get("/")
            request.user = user
            status, body, _headers = error_answer(raised.value, request)
            assert (status, body["detail"]) == (500, CheckedBodyMismatch.default_detail)
            drf_request = Request(
                RequestFactory().get("/"),
                authenticators=[ForcedAuthentication(user, None)],
            )
            drf_request.accepted_renderer = JSONRenderer()
            drf_request.accepted_media_type = JSONRenderer.media_type
            response = scrud_exception_handler(
                raised.value, {"request": drf_request, "view": None}
            )
            assert response.status_code == 500
            assert response.data["detail"] == CheckedBodyMismatch.default_detail
    logged = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.name for r in logged] == ["scrud_django.errors"]
    assert raised.value.diagnosis in logged[0].getMessage()
