"""`scrud_django.ninja.workflow_check`: an app's own model (``tests.Article``)
served by a hand-written ninja router (`tests.own_models`) gets scrud's
workflow check, its signals and its workflow actions, as a resource does."""

import logging
import pickle

import pytest
from django.db import connections
from django.db import router as db_router
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver
from ninja import Schema
from scoped_rbac import access

from scrud_django.core import transitions
from scrud_django.core.authz import _workflow_authorized
from scrud_django.core.signals import scrud_post_delete, scrud_post_save
from scrud_django.exceptions import (
    CheckedBodyMismatch,
    HiddenWorkflowTransitionError,
)
from scrud_django.ninja import ModelWorkflow, workflow_check
from scrud_django.ninja.errors import PROBLEM_JSON
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .factories import UserFactory
from .fixtures import admin_login, assign_role, user_with  # noqa: F401
from .models import Article
from .workflow_actions import article_calls
from .workflow_defaults import ARTICLE, article_state

pytestmark = [pytest.mark.urls("tests.own_model_urls"), pytest.mark.django_db]

LIST = "/api/articles/"
# The problem scrud answers a workflow error with (scrud's errors have no
# ``code`` member: the ``type`` tells them apart).
WORKFLOW_ERROR = "http://api.openteams.com/http-problem/workflow-transition-invalid"
DEFAULT_POLICY = {"resource_type": ARTICLE, "default": True}
WRITER = {
    "http.GET": [ARTICLE, f"{ARTICLE}/list"],
    "http.POST": [ARTICLE],
    "http.PUT": [ARTICLE],
    "http.DELETE": [ARTICLE],
}
READER = {"http.GET": [ARTICLE, f"{ARTICLE}/list"]}


def scrud_workflow(*transitions):
    """A grant conditioned on the ``scrud_workflow`` operator (the README's
    syntax): the workflow transitions it lists, and nothing else."""
    return {
        ARTICLE: {
            "condition": {
                "operator": "scrud_workflow",
                "authorized_transitions": list(transitions),
            }
        }
    }


def item(pk):
    return f"{LIST}{pk}/"


@pytest.fixture
def registry(monkeypatch, db):
    """The registry of governed models as the test found it, restored
    afterwards. Both URLconfs that govern ``Article`` are imported first, so
    that neither governs it into the copy the test discards."""
    get_resolver().url_patterns  # noqa: B018 (tests.urls governs Article)
    import tests.own_model_urls  # noqa: F401 (tests.own_models governs it)

    monkeypatch.setattr(transitions, "_GOVERNED", dict(transitions._GOVERNED))


@pytest.fixture
def calls():
    """`article_calls`, emptied before and after the test."""
    article_calls.clear()
    yield article_calls
    article_calls.clear()


@pytest.fixture
def writer(client):
    """A client logged in as a non-superuser who may read, list, create,
    update and delete articles in context "a" (superusers bypass the
    workflow)."""
    client.user = assign_role(WRITER, "a")
    client.force_login(client.user)
    return client


def draft_in_a():
    with transitions.checked_save(Article):
        return Article.objects.create(title="t", state="draft", rbac_context="a")


def assert_workflow_error(response):
    assert response.status_code == 400, response.content
    assert response["Content-Type"] == PROBLEM_JSON
    body = response.json()
    assert body["type"] == WORKFLOW_ERROR
    assert body["title"] == "Invalid workflow transition"
    assert body["status"] == 400
    return body


def own_models():
    from tests import own_models

    return own_models


def test_article_state_is_the_routers_state():
    # tests.urls governs Article with article_state, tests.own_models with
    # ArticleOut's dump: whichever is imported last governs, so they agree.
    article = draft_in_a()
    workflow = own_models().ARTICLE_WORKFLOW
    assert article_state(article) == workflow.state(article)
    unsaved = Article(title="u", state="published", rbac_context="b")
    assert article_state(unsaved) == workflow.state(unsaved)


def test_an_allowed_create_and_transition(writer):
    response = writer.post(
        LIST,
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    pk = response.json()["id"]
    assert Article.objects.get(pk=pk).state == "draft"

    response = writer.put(
        item(pk), {"state": "published"}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    assert response.json()["state"] == "published"
    assert Article.objects.get(pk=pk).state == "published"


def test_a_refused_transition_is_the_workflow_error(writer):
    article = draft_in_a()
    response = writer.put(
        item(article.pk), {"state": "archived"}, content_type="application/json"
    )
    body = assert_workflow_error(response)
    # As the resource routes answer it: the writer may read the article, so
    # the error names the settings default and the states.
    assert body == {
        "type": WORKFLOW_ERROR,
        "title": "Invalid workflow transition",
        "detail": DEFAULT_POLICY,
        "policy": DEFAULT_POLICY,
        "prior_state": "draft",
        "proposed_state": "archived",
        "message": "Invalid workflow transition",
        "status": 400,
    }
    article.refresh_from_db()
    assert (article.state, article.rbac_context) == ("draft", "a")


def test_a_refused_initial_state(writer):
    response = writer.post(
        LIST,
        {"title": "t", "state": "published", "rbac_context": "a"},
        content_type="application/json",
    )
    body = assert_workflow_error(response)
    assert body["message"] == "The request is not a valid initial state."
    assert body["policy"] == DEFAULT_POLICY
    assert not Article.objects.exists()


def test_a_hidden_error_for_a_writer_who_may_not_read(client):
    client.force_login(assign_role({"http.PUT": [ARTICLE]}, "a"))
    article = draft_in_a()
    response = client.put(
        item(article.pk), {"state": "archived"}, content_type="application/json"
    )
    body = assert_workflow_error(response)
    assert body["message"] == HiddenWorkflowTransitionError.MESSAGE
    assert body["detail"] == HiddenWorkflowTransitionError.MESSAGE
    assert body["policy"] is None
    assert body["prior_state"] is None
    assert body["proposed_state"] is None
    assert "draft" not in response.content.decode()
    article.refresh_from_db()
    assert article.state == "draft"


def test_signals_and_actions_fire_on_commit(
    writer, calls, django_capture_on_commit_callbacks, caplog
):
    db = db_router.db_for_write(Article)
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        with django_capture_on_commit_callbacks(execute=True):
            response = writer.post(
                LIST,
                {"title": "t", "state": "draft", "rbac_context": "a"},
                content_type="application/json",
            )
            assert response.status_code == 201, response.content
            pk = response.json()["id"]
        with django_capture_on_commit_callbacks(execute=True):
            response = writer.put(
                item(pk), {"state": "published"}, content_type="application/json"
            )
            assert response.status_code == 200, response.content
    assert [kind for kind, _ in calls] == ["on_save", "on_save"]
    for (_, kwargs), action in zip(calls, ["CREATE", "UPDATE"], strict=True):
        assert kwargs["resource_type_uri"] == ARTICLE
        assert isinstance(kwargs["instance"], Article)
        assert kwargs["instance"].pk == pk
        assert kwargs["action"] == action
        assert kwargs["using"] == db
        assert kwargs["update_fields"] is None
        assert kwargs["transition_error"] is None
    created, updated = (kwargs for _, kwargs in calls)
    assert created["transition_data"].transition == "__INITIALIZE__"
    assert created["transition_data"].proposed_state == "draft"
    assert dict(created["transitions"]) == {"a": created["transition_data"]}
    assert updated["transition_data"].prior_state == "draft"
    assert updated["transition_data"].proposed_state == "published"
    assert updated["transition_data"].transition == "publish"
    # The toolkit's saves checked the workflow: none is logged as skipping it.
    assert [r for r in caplog.records if r.name == "scrud_django.workflow"] == []

    with django_capture_on_commit_callbacks(execute=True):
        response = writer.delete(item(pk))
        assert response.status_code == 204, response.content
    assert not Article.objects.filter(pk=pk).exists()
    assert len(calls) == 3
    kind, kwargs = calls[2]
    assert kind == "on_delete"
    assert kwargs["pk"] == pk
    assert kwargs["resource_type_uri"] == ARTICLE
    assert kwargs["action"] == "DELETE"
    assert kwargs["using"] == db
    assert isinstance(kwargs["instance"], Article)


def put_request(user, method="put"):
    request = getattr(RequestFactory(), method)("/api/articles/")
    request.user = user
    # As Django's test client does: the session's CSRF check passes.
    request._dont_enforce_csrf_checks = True
    return request


def test_nothing_fires_when_the_write_rolls_back(
    calls, django_capture_on_commit_callbacks
):
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"))
    article = draft_in_a()

    def moved_to_b():
        # The workflow check passes in "a"; scoped-rbac's post-save check
        # refuses the move to "b", where the user holds no grant.
        article.state = "published"
        article.rbac_context = "b"
        article.save()
        return article

    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(access.AccessDenied):
            workflow.save_checked(
                request,
                instance=article,
                values={"state": "published"},
                save=moved_to_b,
            )
    stored = Article.objects.get(pk=article.pk)
    assert (stored.state, stored.rbac_context) == ("draft", "a")
    assert calls == []
    # The workflow check's mark did not outlive the refused write.
    assert not _workflow_authorized(request, type_iri=ARTICLE, stored_pk=article.pk)

    # A second, valid write on the same request is checked afresh.
    def published():
        stored.state = "published"
        stored.save()
        return stored

    with django_capture_on_commit_callbacks(execute=True):
        saved = workflow.save_checked(
            request, instance=stored, values={"state": "published"}, save=published
        )
    assert Article.objects.get(pk=article.pk).state == "published"
    assert saved.pk == article.pk
    assert [kind for kind, _ in calls] == ["on_save"]
    assert calls[0][1]["transition_data"].proposed_state == "published"
    assert not _workflow_authorized(request, type_iri=ARTICLE, stored_pk=article.pk)


def test_a_stored_policy_governs_the_model(writer):
    # In context "a", a stored policy whose only transition is draft ->
    # archived (the settings default's are draft -> published -> archived).
    workflow_policy_resource_type()
    ResourceRegistration.register(
        {
            "resource_type": ARTICLE,
            "rbac_context": "a",
            "initial_states": {"draft": 'state == "draft"'},
            "states": {
                "published": 'state == "published"',
                "archived": 'state == "archived"',
            },
            "transitions": {"archive": {"from": "draft", "to": "archived"}},
        },
        "workflow-policies",
    )
    first, second = draft_in_a(), draft_in_a()
    response = writer.put(
        item(first.pk), {"state": "archived"}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    assert Article.objects.get(pk=first.pk).state == "archived"

    response = writer.put(
        item(second.pk), {"state": "published"}, content_type="application/json"
    )
    assert_workflow_error(response)
    assert Article.objects.get(pk=second.pk).state == "draft"


def test_state_of_must_give_a_mapping(registry):
    workflow = workflow_check(
        ARTICLE, model=Article, state_of=lambda article: article.state
    )
    assert isinstance(workflow, ModelWorkflow)
    request = put_request(assign_role(WRITER, "a"))
    with pytest.raises(TypeError, match="tests.Article"):
        workflow.save_checked(
            request,
            instance=None,
            values={"title": "t", "state": "draft", "rbac_context": "a"},
            save=lambda: Article.objects.create(
                title="t", state="draft", rbac_context="a"
            ),
        )
    assert not Article.objects.exists()


def test_workflow_check_takes_one_of_schema_out_or_state_of(registry):
    with pytest.raises(TypeError, match="schema_out"):
        workflow_check(ARTICLE, model=Article)
    with pytest.raises(TypeError, match="schema_out"):
        workflow_check(
            ARTICLE,
            model=Article,
            schema_out=own_models().ArticleOut,
            state_of=article_state,
        )


def test_options_allow(writer, client):
    article = draft_in_a()
    response = writer.options(item(article.pk))
    assert response.status_code == 204, response.content
    allowed = {method.strip() for method in response["Allow"].split(",")}
    assert allowed == {"GET", "PUT", "DELETE", "HEAD", "OPTIONS"}

    client.force_login(assign_role(READER, "a"))
    response = client.options(item(article.pk))
    assert response.status_code == 204, response.content
    allowed = {method.strip() for method in response["Allow"].split(",")}
    assert allowed == {"GET", "HEAD", "OPTIONS"}


def test_a_stale_put_applies_to_the_current_row(
    calls, django_capture_on_commit_callbacks
):
    # Two writers load a draft; the first publishes and commits; the second
    # PUTs only a title, from the row it loaded before.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"))
    stale = Article.objects.get(pk=draft_in_a().pk)
    Article.objects.filter(pk=stale.pk).update(state="published")
    values = {"title": "x"}
    db = db_router.db_for_write(Article)
    with django_capture_on_commit_callbacks(execute=True):
        with CaptureQueriesContext(connections[db]) as queries:
            saved = workflow.save_checked(
                request,
                instance=stale,
                values=values,
                save=own_models().updater(stale, values),
            )
    stored = Article.objects.get(pk=stale.pk)
    # Not reverted to the draft the second writer loaded.
    assert (stored.state, stored.title) == ("published", "x")
    assert saved.state == "published"
    [(kind, kwargs)] = calls
    assert kind == "on_save"
    data = kwargs["transition_data"]
    assert (data.prior_state, data.proposed_state) == ("published", "published")
    assert data.transition == "__SAME_STATE__"
    if connections[db].features.has_select_for_update:
        # Read again under a lock held until the write commits (SQLite
        # ignores FOR UPDATE, and Django leaves it out there).
        assert any("FOR UPDATE" in query["sql"] for query in queries), [
            query["sql"] for query in queries
        ]


def test_a_row_deleted_meanwhile_is_missing(calls, django_capture_on_commit_callbacks):
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"))
    stale = draft_in_a()
    Article.objects.filter(pk=stale.pk).delete()
    values = {"state": "published"}
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(access.ObjectNotFound):
            workflow.save_checked(
                request,
                instance=stale,
                values=values,
                save=own_models().updater(stale, values),
            )
    assert not Article.objects.exists()
    assert calls == []


def test_a_scrud_workflow_grant_allows_its_transitions(client):
    # The README's per-transition grants, for an own model: a create into
    # the initial state, and the publish transition, nothing else.
    client.force_login(
        assign_role(
            {
                "http.GET": [ARTICLE, f"{ARTICLE}/list"],
                "http.POST": scrud_workflow("__INITIALIZE__"),
                "http.PUT": scrud_workflow("publish"),
            },
            "a",
        )
    )
    response = client.post(
        LIST,
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    pk = response.json()["id"]

    response = client.options(item(pk))
    allowed = {method.strip() for method in response["Allow"].split(",")}
    # As on the resource routes: a PUT the grant may allow is listed; a
    # DELETE, which the workflow check does not cover, is not.
    assert allowed == {"GET", "PUT", "HEAD", "OPTIONS"}

    response = client.put(
        item(pk), {"state": "published"}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    assert Article.objects.get(pk=pk).state == "published"

    # The policy allows published -> archived; the grant does not.
    response = client.put(
        item(pk), {"state": "archived"}, content_type="application/json"
    )
    body = assert_workflow_error(response)
    assert body["message"] == (
        "The user isn't authorized to perform this state transition on this resource."
    )
    assert (body["prior_state"], body["proposed_state"]) == ("published", "archived")
    assert Article.objects.get(pk=pk).state == "published"
    assert client.delete(item(pk)).status_code == 403


class StrictArticleOut(Schema):
    id: int
    title: str
    state: str
    rbac_context: str


def test_a_schema_requiring_the_key_says_so_on_a_create(registry):
    workflow = workflow_check(ARTICLE, model=Article, schema_out=StrictArticleOut)
    request = put_request(assign_role(WRITER, "a"), method="post")
    values = {"title": "t", "state": "draft", "rbac_context": "a"}
    with pytest.raises(TypeError) as raised:
        workflow.save_checked(
            request,
            instance=None,
            values=values,
            save=lambda: Article.objects.create(**values),
        )
    message = str(raised.value)
    assert "StrictArticleOut" in message
    assert "tests.Article" in message
    assert "id: " in message
    assert "state_of=" in message
    assert not Article.objects.exists()
    # A saved row has its key: its state is the schema's JSON.
    article = draft_in_a()
    assert workflow.state(article) == article_state(article)


def test_a_save_that_raises_rolls_back(calls, django_capture_on_commit_callbacks):
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"), method="post")
    values = {"title": "t", "state": "draft", "rbac_context": "a"}
    marked = []

    def failing_save():
        # The workflow check passed and marked the request; the row is
        # written, then the save fails.
        marked.append(_workflow_authorized(request, type_iri=ARTICLE, stored_pk=None))
        Article.objects.create(**values)
        raise RuntimeError("the save failed")

    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError, match="the save failed"):
            workflow.save_checked(
                request, instance=None, values=values, save=failing_save
            )
    assert marked == [True]
    assert not Article.objects.exists()
    assert calls == []
    assert not _workflow_authorized(request, type_iri=ARTICLE, stored_pk=None)


def test_a_delete_of_a_row_deleted_meanwhile_is_missing(
    calls, django_capture_on_commit_callbacks
):
    # The route loaded the row; another request deleted it before this
    # delete's transaction began.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"), method="delete")
    stale = draft_in_a()
    Article.objects.filter(pk=stale.pk).delete()
    db = db_router.db_for_write(Article)
    with django_capture_on_commit_callbacks(execute=True):
        with CaptureQueriesContext(connections[db]) as queries:
            with pytest.raises(access.ObjectNotFound):
                workflow.delete_checked(request, instance=stale)
    # No scrud_post_delete, so no workflow action, for a delete of nothing.
    assert calls == []
    if connections[db].features.has_select_for_update:
        # Read again under a lock held until the delete commits.
        assert any("FOR UPDATE" in query["sql"] for query in queries), [
            query["sql"] for query in queries
        ]


def moved_before_the_lock(monkeypatch, article, context):
    """`article`'s row moved to `context` by another request's committed
    write after the route has loaded and authorized it (``rbac_load``),
    just before ``save_checked`` or ``delete_checked`` opens its transaction
    and reads the row again under the lock: the interleaving two concurrent
    requests can take, made deterministic."""

    def moved_first(write):
        def run(self, *args, **kwargs):
            with transitions.checked_save(Article):
                Article.objects.filter(pk=article.pk).update(rbac_context=context)
            return write(self, *args, **kwargs)

        return run

    for name in ("_save_checked", "_delete_checked"):
        monkeypatch.setattr(
            ModelWorkflow, name, moved_first(getattr(ModelWorkflow, name))
        )


#: Whether the writer in "a" may also read articles in "b": a write to a row
#: moved there is then refused with 403, else 404 (the row is hidden), as
#: ``rbac_load`` answers for a row it loads in "b".
READS_B = pytest.mark.parametrize(
    "reads_b, status", [(False, 404), (True, 403)], ids=["unreadable", "readable"]
)


def writer_in_a(client, reads_b):
    """`client` logged in as a non-superuser who may write articles in "a"
    only (and, with `reads_b`, read them in "b")."""
    grants = [(WRITER, "a"), (READER, "b")] if reads_b else [(WRITER, "a")]
    client.force_login(user_with(*grants))
    return client


@READS_B
@pytest.mark.parametrize(
    "body",
    [{"title": "x"}, {"title": "x", "rbac_context": "a"}],
    ids=["title", "old-context"],
)
def test_a_put_to_a_row_moved_after_its_load_is_refused(
    client, monkeypatch, reported, reads_b, status, body
):
    # The route's rbac_load allowed the PUT on the row in "a"; another
    # request moved it to "b", where the writer may not write, before the
    # lock. The route checks the row again as locked (check_stored=), so
    # a PUT sending the old context back does not move it out of "b".
    writer = writer_in_a(client, reads_b)
    article = draft_in_a()
    moved_before_the_lock(monkeypatch, article, "b")
    response = writer.put(item(article.pk), body, content_type="application/json")
    assert response.status_code == status, response.content
    stored = Article.objects.get(pk=article.pk)
    assert (stored.title, stored.rbac_context) == ("t", "b")
    assert reported == []


@READS_B
def test_a_delete_of_a_row_moved_after_its_load_is_refused(
    client, monkeypatch, reported_deletes, reads_b, status
):
    writer = writer_in_a(client, reads_b)
    article = draft_in_a()
    moved_before_the_lock(monkeypatch, article, "b")
    response = writer.delete(item(article.pk))
    assert response.status_code == status, response.content
    assert Article.objects.get(pk=article.pk).rbac_context == "b"
    assert reported_deletes == []


def test_a_put_and_delete_of_a_row_still_where_it_was_loaded_pass(
    client, reported, reported_deletes
):
    # The check of the locked row allows what rbac_load allowed when the row
    # has not moved.
    writer = writer_in_a(client, reads_b=False)
    article = draft_in_a()
    response = writer.put(
        item(article.pk), {"title": "x"}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    assert Article.objects.get(pk=article.pk).title == "x"
    assert len(reported) == 1
    assert writer.delete(item(article.pk)).status_code == 204
    assert not Article.objects.filter(pk=article.pk).exists()
    assert len(reported_deletes) == 1


def test_check_stored_runs_on_the_locked_row_before_the_write(reported):
    # save_checked and delete_checked run check_stored on the row as read
    # again under the lock (a fresh instance, not the caller's), before the
    # workflow check, the save or the delete; a refusal there leaves the
    # row and the caller's instance as they were and sends nothing.
    workflow = own_models().ARTICLE_WORKFLOW
    article = draft_in_a()
    stale = Article.objects.get(pk=article.pk)
    Article.objects.filter(pk=article.pk).update(rbac_context="b")
    seen = []

    def refuse(stored):
        seen.append((stored is stale, stored.pk, stored.rbac_context))
        raise access.AccessDenied()

    values = {"title": "x"}
    with pytest.raises(access.AccessDenied):
        workflow.save_checked(
            put_request(assign_role(WRITER, "a")),
            instance=stale,
            values=values,
            save=own_models().updater(stale, values),
            check_stored=refuse,
        )
    with pytest.raises(access.AccessDenied):
        workflow.delete_checked(
            put_request(assign_role(WRITER, "a"), method="delete"),
            instance=stale,
            check_stored=refuse,
        )
    assert seen == [(False, article.pk, "b")] * 2
    assert (stale.title, stale.rbac_context) == ("t", "a")
    stored = Article.objects.get(pk=article.pk)
    assert (stored.title, stored.rbac_context) == ("t", "b")
    assert reported == []


@pytest.mark.parametrize("method", ["put", "delete"])
def test_the_routers_stored_check_refuses_any_reserved_context(method):
    # tests.own_models' stored_check (the README's) refuses, as
    # ModelWorkflow's own object check does, a row any of whose contexts
    # (contexts_for's: here object_contexts reading an rbac_contexts
    # attribute) is reserved, even to a superuser the object check would
    # allow (it drops reserved contexts).
    article = draft_in_a()
    request = put_request(UserFactory(is_staff=True, is_superuser=True), method)
    check = own_models().stored_check(request)
    check(article)  # The control: allowed in "a".
    article.rbac_contexts = ["a", "__reserved"]
    with pytest.raises(access.ObjectNotFound):
        check(article)


def test_a_create_with_a_stored_check_is_a_type_error(calls, reported):
    # A create has no stored row to run check_stored on: a route passing
    # its object check to a create meant it to run, so the call is refused
    # (TypeError), never skipped, before anything is checked or saved.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"), method="post")
    values = {"title": "t", "state": "draft", "rbac_context": "a"}
    ran = []

    def stored_check(stored):
        ran.append("check_stored")

    def save():
        ran.append("save")
        return Article.objects.create(**values)

    with pytest.raises(TypeError, match="check_stored"):
        workflow.save_checked(
            request, instance=None, values=values, save=save, check_stored=stored_check
        )
    assert ran == []
    assert not Article.objects.exists()
    assert (calls, reported) == ([], [])
    assert not _workflow_authorized(request, type_iri=ARTICLE, stored_pk=None)


def test_a_model_in_no_context_reports_under_the_default_policy(
    registry, calls, django_capture_on_commit_callbacks
):
    # contexts_for gives none: the workflow check applies the settings
    # default under context None, and the transitions are reported there,
    # as a resource's in no context are.
    workflow = workflow_check(
        ARTICLE, model=Article, state_of=article_state, contexts_for=lambda obj: []
    )
    request = put_request(UserFactory(is_staff=True, is_superuser=True), "post")
    values = {"title": "t", "state": "draft", "rbac_context": "a"}
    with django_capture_on_commit_callbacks(execute=True):
        workflow.save_checked(
            request,
            instance=None,
            values=values,
            save=lambda: Article.objects.create(**values),
        )
    [(kind, kwargs)] = calls
    assert kind == "on_save"
    data = kwargs["transition_data"]
    assert data is not None
    assert (data.proposed_state, data.transition) == ("draft", "__INITIALIZE__")
    assert dict(kwargs["transitions"]) == {None: data}
    assert kwargs["transition_error"] is None


def test_a_save_writing_other_than_the_checked_values_is_refused(
    calls, django_capture_on_commit_callbacks, caplog
):
    # The workflow check passed draft -> published; the router's save (or a
    # Model.save override) writes archived instead. Until 0.18 that was
    # saved and logged as a skipped check; now each field the checked
    # values name must hold its checked value in the saved row (as the
    # field stores it), and the transitions must be the authorized ones:
    # CheckedBodyMismatch, the write rolled back, nothing sent and nothing
    # logged.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"))
    article = draft_in_a()

    def archived():
        article.state = "archived"
        article.save()
        return article

    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(CheckedBodyMismatch) as raised:
                workflow.save_checked(
                    request,
                    instance=article,
                    values={"state": "published"},
                    save=archived,
                )
    # The diagnosis is on `diagnosis`; str() is the generic detail.
    assert f"tests.Article pk {article.pk}" in raised.value.diagnosis
    assert "differs in state" in raised.value.diagnosis
    assert str(raised.value) == CheckedBodyMismatch.default_detail
    assert raised.value.status_code == 500
    assert raised.value.saved["state"] == "archived"
    assert raised.value.checked["state"] == "published"
    assert [r for r in caplog.records if r.name == "scrud_django.workflow"] == []
    assert Article.objects.get(pk=article.pk).state == "draft"
    assert calls == []
    # The request's workflow mark is consumed all the same.
    assert not _workflow_authorized(request, type_iri=ARTICLE, stored_pk=article.pk)


def test_a_checked_body_mismatchs_args_and_repr_carry_no_diagnosis():
    # BaseException records the positional argument whatever __init__ does,
    # so a route logging or answering repr(e) or e.args would reveal the
    # diagnosis: they carry the generic detail, as str(e) does. Pickled (a
    # task queue, a multiprocessing pool), it keeps its diagnosis apart
    # (the test pickles its own error: nothing untrusted is loaded).
    diagnosis = "The save of tests.Article pk 7 (tests://Article) differs in state"
    error = CheckedBodyMismatch(diagnosis, checked={"state": "a"}, saved={"state": "b"})
    assert error.args == (CheckedBodyMismatch.default_detail,)
    for shown in (repr(error), str(error), str(error.args)):
        for internal in ("tests.Article", "tests://Article", "pk 7", "state"):
            assert internal not in shown, (internal, shown)
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is CheckedBodyMismatch
    assert copy.diagnosis == diagnosis
    assert (copy.checked, copy.saved) == ({"state": "a"}, {"state": "b"})
    assert copy.args == (CheckedBodyMismatch.default_detail,)
    assert str(copy) == copy.detail == CheckedBodyMismatch.default_detail
    assert copy.detail.code == "checked_body_mismatch"


def test_an_own_model_route_answers_a_mismatched_save_without_its_internals(
    writer, calls, monkeypatch, caplog
):
    # A Model.save override rewriting the checked state: the route's bug, a
    # 500 whose message (the model, its key, the type IRI, the fields) is
    # logged at ERROR, never answered: the body's detail is the generic
    # default_detail.
    article = draft_in_a()
    original = Article.save

    def rewriting(self, *args, **kwargs):
        if self.state == "published":
            self.state = "archived"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Article, "save", rewriting)
    with caplog.at_level(logging.ERROR):
        response = writer.put(
            item(article.pk), {"state": "published"}, content_type="application/json"
        )
    assert response.status_code == 500, response.content
    assert response["Content-Type"] == PROBLEM_JSON
    body = response.json()
    assert body["detail"] == CheckedBodyMismatch.default_detail, body
    assert body["status"] == 500
    for internal in ("tests.Article", ARTICLE, f"pk {article.pk}", "differs in"):
        assert internal not in response.content.decode(), (internal, body)
    # (Django's own django.request record of the 500 names the path only.)
    (logged,) = [r for r in caplog.records if r.name == "scrud_django.errors"]
    assert logged.levelno == logging.ERROR
    assert f"tests.Article pk {article.pk}" in logged.getMessage()
    assert ARTICLE in logged.getMessage()
    assert "differs in state" in logged.getMessage()
    assert Article.objects.get(pk=article.pk).state == "draft"
    assert calls == []


def test_a_save_writing_another_checked_value_in_the_same_state_is_refused(
    calls, django_capture_on_commit_callbacks
):
    # The same transitions (draft -> draft), another title than the checked
    # one: the saved body is not the checked body.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"))
    article = draft_in_a()

    def retitled():
        article.title = "not checked"
        article.save()
        return article

    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(CheckedBodyMismatch) as raised:
            workflow.save_checked(
                request, instance=article, values={"title": "u"}, save=retitled
            )
    assert "differs in title" in raised.value.diagnosis
    assert Article.objects.get(pk=article.pk).title == "t"
    assert calls == []


def test_a_save_must_return_one_instance(calls, django_capture_on_commit_callbacks):
    # scoped-rbac's save_checked takes a list for a create of many objects;
    # a workflow write is of one.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"), method="post")
    values = {"title": "t", "state": "draft", "rbac_context": "a"}
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(TypeError, match="save must return one tests.Article"):
            workflow.save_checked(
                request,
                instance=None,
                values=values,
                save=lambda: [Article.objects.create(**values)],
            )
    assert not Article.objects.exists()
    assert calls == []


@pytest.fixture
def reported():
    """The keyword arguments of each Article ``scrud_post_save``."""
    found = []

    def record(sender, resource_type_uri=None, **kwargs):
        if resource_type_uri == ARTICLE:
            found.append(kwargs)

    scrud_post_save.connect(record, weak=False, dispatch_uid="test-own-decisions")
    try:
        yield found
    finally:
        scrud_post_save.disconnect(dispatch_uid="test-own-decisions")


def test_an_own_model_create_sends_the_checked_decision(writer, reported):
    # ArticleOut.id was None when the create was checked, the saved row has
    # one: the check's decision is still what is sent.
    response = writer.post(
        LIST,
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    [kwargs] = reported
    decision = kwargs["decision"]
    assert decision.checked is True
    assert decision.stored_pk is None
    assert kwargs["transitions"] == decision.transitions
    assert kwargs["transition_data"] == decision.transition_data
    assert decision.transition_data.transition == "__INITIALIZE__"


def test_an_own_model_save_that_wrote_another_state_sends_nothing(reported, caplog):
    # Until 0.18 the decision recomputed from the saved state (checked
    # false) was sent and the invalid context logged; the save is refused
    # now (CheckedBodyMismatch), so nothing is sent or logged.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a"))
    article = draft_in_a()

    def archived():
        article.state = "archived"
        article.save()
        return article

    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        with pytest.raises(CheckedBodyMismatch):
            workflow.save_checked(
                request, instance=article, values={"state": "published"}, save=archived
            )
    assert reported == []
    assert [r for r in caplog.records if r.name == "scrud_django.workflow"] == []
    assert Article.objects.get(pk=article.pk).state == "draft"


def test_an_own_model_update_leaving_a_context_sends_the_checked_decision(reported):
    # The check and the recompute both decide the left context "a" as the
    # transition there, flagged leaving (#36): the same transitions, so the
    # checked decision is sent.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(assign_role(WRITER, "a", "b"))
    article = draft_in_a()

    def moved():
        article.rbac_context = "b"
        article.save()
        return article

    workflow.save_checked(
        request, instance=article, values={"rbac_context": "b"}, save=moved
    )
    [kwargs] = reported
    assert kwargs["decision"].checked is True
    left = kwargs["transitions"]["a"]
    assert left.leaving is True and kwargs["decision"].get("a").leaving is True
    assert (left.prior_state, left.proposed_state) == ("draft", "draft")
    assert left.transition != "__LEAVE__"


def test_an_own_model_superuser_override_is_reported_and_logged(
    client, admin_login, reported, caplog
):
    with transitions.checked_save(Article):
        article = Article.objects.create(title="t", state="bogus", rbac_context="a")
    client.force_login(admin_login)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        response = client.put(
            item(article.pk),
            {"title": "t", "state": "draft", "rbac_context": "a"},
            content_type="application/json",
        )
    assert response.status_code == 200, response.content
    [kwargs] = reported
    decision = kwargs["decision"]
    assert decision.checked is True
    assert kwargs["transitions"]["a"].transition == "__OVERRIDE__"
    assert decision.overrides == ("a",)
    records = [r for r in caplog.records if r.name == "scrud_django.workflow"]
    assert [r.levelno for r in records] == [logging.WARNING]
    message = records[0].getMessage()
    assert "skipped the workflow check" not in message
    assert "'a'" in message
    assert decision.get("a").overridden.message in message


def test_an_own_model_override_whose_save_drifted_is_refused(
    admin_login, reported, caplog
):
    # The superuser's override checked draft -> archived in "a" (refused by
    # the policy); the save wrote another invalid state there (draft ->
    # bogus): another write than the one overridden. Until 0.18 the
    # recompute was sent, unchecked, and logged as a skipped check; it is
    # refused now (CheckedBodyMismatch), and neither the override nor a
    # skipped check is logged.
    workflow = own_models().ARTICLE_WORKFLOW
    request = put_request(admin_login)
    article = draft_in_a()

    def bogus():
        article.state = "bogus"
        article.save()
        return article

    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        with pytest.raises(CheckedBodyMismatch) as raised:
            workflow.save_checked(
                request, instance=article, values={"state": "archived"}, save=bogus
            )
    assert "differs in state" in raised.value.diagnosis
    assert reported == []
    assert [r for r in caplog.records if r.name == "scrud_django.workflow"] == []
    assert Article.objects.get(pk=article.pk).state == "draft"


@pytest.fixture
def reported_deletes():
    found = []

    def record(sender, resource_type_uri=None, **kwargs):
        if resource_type_uri == ARTICLE:
            found.append(kwargs)

    scrud_post_delete.connect(record, weak=False, dispatch_uid="test-own-deletes")
    try:
        yield found
    finally:
        scrud_post_delete.disconnect(dispatch_uid="test-own-deletes")


def test_an_own_model_put_sends_its_user_and_prior_content(writer, reported):
    with transitions.checked_save(Article):
        article = Article.objects.create(title="t", state="draft", rbac_context="a")
    prior = own_models().ARTICLE_WORKFLOW.state(article)
    response = writer.put(
        item(article.pk), {"state": "published"}, content_type="application/json"
    )
    assert response.status_code == 200, response.content
    [kwargs] = reported
    assert kwargs["user"] == writer.user
    assert kwargs["prior_content"] == prior
    assert kwargs["prior_content"]["state"] == "draft"


def test_an_own_model_create_sends_its_user_and_no_prior(writer, reported):
    response = writer.post(
        LIST,
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    [kwargs] = reported
    assert kwargs["user"] == writer.user
    assert kwargs["prior_content"] is None


def test_an_own_models_receivers_act_for_the_writer(writer):
    """A ``scrud_post_save`` or ``scrud_post_delete`` receiver runs inside
    the write's ``acting_as``: the saves it makes are made for the writer."""
    from scrud_django.core.signals import acting_user

    actors = []

    def record(sender, resource_type_uri=None, **kwargs):
        if resource_type_uri == ARTICLE:
            actors.append(acting_user())

    scrud_post_save.connect(record, weak=False, dispatch_uid="test-own-actor")
    scrud_post_delete.connect(record, weak=False, dispatch_uid="test-own-actor")
    try:
        response = writer.post(
            LIST,
            {"title": "t", "state": "draft", "rbac_context": "a"},
            content_type="application/json",
        )
        assert response.status_code == 201, response.content
        pk = response.json()["id"]
        response = writer.put(
            item(pk), {"state": "published"}, content_type="application/json"
        )
        assert response.status_code == 200, response.content
        response = writer.delete(item(pk))
        assert response.status_code == 204, response.content
    finally:
        scrud_post_save.disconnect(dispatch_uid="test-own-actor")
        scrud_post_delete.disconnect(dispatch_uid="test-own-actor")
    assert actors == [writer.user] * 3
    assert acting_user() is None


def test_an_own_model_delete_sends_its_user(writer, reported_deletes):
    article = draft_in_a()
    response = writer.delete(item(article.pk))
    assert response.status_code == 204, response.content
    [kwargs] = reported_deletes
    assert kwargs["user"] == writer.user


def test_checked_values_compare_as_the_fields_store_them():
    # The checked body's comparison with the saved row (save_checked's
    # CheckedBodyMismatch): each value as its field stores it.
    import datetime
    import decimal

    from scrud_django.ninja.workflow import _same_field_value

    from .models import Event, Note, Person

    author = Person.objects.create()
    note = Note(
        text="t",
        etag="1",
        modified_at=datetime.datetime(2026, 11, 24, 8, tzinfo=datetime.UTC),
        author=author,
    )
    # A foreign key given as its id in text, by attname or as the instance.
    assert _same_field_value(Note, note, "author_id", str(author.pk))
    assert _same_field_value(Note, note, "author", author)
    assert not _same_field_value(Note, note, "author_id", str(author.pk + 1))
    # A datetime given as text at another offset: the same instant.
    assert _same_field_value(Note, note, "modified_at", "2026-11-24T10:00:00+02:00")
    assert not _same_field_value(Note, note, "modified_at", "2026-11-24T10:00:00Z")
    # A decimal at another scale: the same amount.
    event = Event(price=decimal.Decimal("1.50"))
    assert _same_field_value(Event, event, "price", "1.5")
    assert not _same_field_value(Event, event, "price", "1.05")
    # An attribute that is no concrete field is not stored with the row.
    assert _same_field_value(Note, note, "not_a_field", object())


def test_unmet_requirements_of_a_governed_model(client):
    """A governed model's policy (here the settings default, overridden)
    binds its transitions' requirements (#73): the 400 names the default's
    transition, and no policy or revision (it has neither), to a writer who
    may read the article; to one who may only update it, the messages
    alone; met, the move is made."""
    from django.test import override_settings

    from .workflow_defaults import read_workflow_policy, workflow_policies

    policy = read_workflow_policy("tests.static.article_flow", "workflow.json")
    retitle = {"if": 'title != "t"', "message": "Retitle before publishing."}
    transitions = dict(policy["transitions"])
    transitions["publish"] = dict(transitions["publish"], requires=[retitle])
    defaults = {**workflow_policies(), ARTICLE: dict(policy, transitions=transitions)}
    unmet = "https://api.openteams.com/http-problem/workflow-requirement-unmet"
    with override_settings(SCRUD_WORKFLOW={"DEFAULT_WORKFLOW_POLICIES": defaults}):
        article = draft_in_a()
        for grants, entry in (
            (
                WRITER,
                {
                    "policy": None,
                    "revision": None,
                    "transition": "publish",
                    "requirements": [{"message": "Retitle before publishing."}],
                },
            ),
            (
                {"http.PUT": [ARTICLE]},
                {"requirements": [{"message": "Retitle before publishing."}]},
            ),
        ):
            client.force_login(assign_role(grants, "a"))
            response = client.put(
                item(article.pk),
                {"state": "published"},
                content_type="application/json",
            )
            assert response.status_code == 400, response.content
            body = response.json()
            assert body["type"] == unmet, body
            assert body["unmet"] == [entry], body
            assert body["detail"] == "Retitle before publishing."
            article.refresh_from_db()
            assert article.state == "draft"

        client.force_login(assign_role(WRITER, "a"))
        response = client.put(
            item(article.pk),
            {"state": "published", "title": "u"},
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
        article.refresh_from_db()
        assert (article.title, article.state) == ("u", "published")
