"""One canonical workflow state per governed own model across API versions
(`tests.versioned_urls`: v1 at ``/v1/``, v2 at ``/x/v2/``): ``tests.Post``
is served by both, v1 as ``title``/``state`` and v2 as ``headline``/
``status``, and governed once (`tests.versioned.POST_WORKFLOW`, its
``state_of`` over the model's fields), so one stored policy and one set of
grants decide the same transitions whichever version carries the write.
Each version's representation has its own ``ETag``. Registering a model
from two versions with different states (``schema_out`` of each) is
``scrud_django.E017``, and the first registration keeps governing; an
unversioned re-registration still replaces, as before versions."""

import importlib
import sys

import pytest
from django.core import checks
from django.core.exceptions import ImproperlyConfigured

from scrud_django.checks import check_governed_versions
from scrud_django.core import transitions
from scrud_django.core.transitions import govern
from scrud_django.ninja import ModelWorkflow, workflow_check
from scrud_django.ninja.api import _reset_version
from scrud_django.workflow import WORKFLOW_POLICY_TYPE_URI

from .fixtures import assign_role, user_with
from .models import Article, Post
from .versioned import POST, PostOutV1, PostOutV2, post_state
from .versioned_fixtures import (  # noqa: F401 (fixtures)
    BASES,
    FIELDS,
    VERSIONED,
    _body,
    post_policy,
    served,
)
from .workflow_defaults import ARTICLE, article_contexts, article_state

CONFLICT_URLS = "tests.version_state_conflict_urls"

#: May read the stored policy too, so a refused transition names it and
#: its states (else the error is hidden).
WRITER = {
    "http.GET": [POST, f"{POST}/list", WORKFLOW_POLICY_TYPE_URI],
    "http.POST": [POST],
    "http.PUT": [POST],
}
READER = {"http.GET": [POST, f"{POST}/list"]}
WORKFLOW_ERROR = "http://api.openteams.com/http-problem/workflow-transition-invalid"


@pytest.fixture
def writer(client):
    """A non-superuser (a superuser's write overrides a refusal) who may
    read, list, create and update posts, and read workflow policies, in
    context "a"."""
    client.force_login(assign_role(WRITER, "a"))
    return client


@pytest.fixture
def isolated(monkeypatch):
    """The governed-model registries as the test found them, without
    ``Post``, restored afterwards."""

    def without_post(registry):
        return {model: entry for model, entry in registry.items() if model is not Post}

    monkeypatch.setattr(transitions, "_GOVERNED", without_post(transitions._GOVERNED))
    monkeypatch.setattr(transitions, "_SERVED_BY", without_post(transitions._SERVED_BY))
    monkeypatch.setattr(transitions, "_CONFLICTS", {})


def _draft(writer, version, title):
    """A draft post created through `version`: its ``Location`` and
    ``ETag``."""
    response = writer.post(
        f"{BASES[version]}posts/",
        _body(version, title, "draft"),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    return response["Location"].removeprefix("http://testserver"), response["ETag"]


def _versionless(body, version):
    """`body` with the version's base removed from its links (a refused
    transition's policy URL is the version's own)."""
    base = f"http://testserver{BASES[version]}"
    return {
        name: value.replace(base, "/") if isinstance(value, str) else value
        for name, value in body.items()
    }


@pytest.mark.django_db
@VERSIONED
def test_the_same_policy_decides_through_every_version(served, post_policy, writer):
    answers = {}
    for version in BASES:
        titled, etag = _draft(writer, version, "t")
        allowed = writer.put(
            titled,
            _body(version, "t", "published"),
            content_type="application/json",
            HTTP_IF_MATCH=etag,
        )
        untitled, etag = _draft(writer, version, "")
        refused = writer.put(
            untitled,
            _body(version, "", "published"),
            content_type="application/json",
            HTTP_IF_MATCH=etag,
        )
        answers[version] = (allowed, refused)
        assert allowed.status_code == 200, (version, allowed.content)
        assert allowed.json()[FIELDS[version][1]] == "published"
        assert refused.status_code == 400, (version, refused.content)
        assert refused.json()["type"] == WORKFLOW_ERROR
        # The refused one is not written.
        pk = int(untitled.rstrip("/").rsplit("/", 1)[1])
        assert Post.objects.get(pk=pk).state == "draft"
        assert refused.json()["policy"].startswith(
            f"http://testserver{BASES[version]}workflow-policies/"
        )
    # v2 represents no title and no state, yet its writes are decided on the
    # same canonical state as v1's: the same error, but for the version's
    # own policy URL.
    assert "title" not in PostOutV2.model_fields
    assert _versionless(answers["v1"][1].json(), "v1") == _versionless(
        answers["v2"][1].json(), "v2"
    )
    assert Post.objects.filter(state="published").count() == 2


@pytest.mark.django_db
@VERSIONED
def test_the_versions_govern_post_with_one_canonical_state(served):
    governed = transitions._GOVERNED[Post]
    assert governed.iri == POST
    assert governed.source is post_state
    assert Post not in transitions._CONFLICTS
    assert set(transitions._SERVED_BY[Post]) >= {"v1", "v2"}
    post = Post(title="t", body="b", state="draft", rbac_context="a")
    assert governed.state_of(post) == {"state": "draft", "title": "t"}
    assert not [e for e in check_governed_versions(None) if e.obj is Post]


@pytest.mark.django_db
@VERSIONED
def test_etags_are_per_representation(served, writer):
    location, created = _draft(writer, "v1", "t")
    pk = location.rstrip("/").rsplit("/", 1)[1]
    v1, v2 = f"/v1/posts/{pk}/", f"/x/v2/posts/{pk}/"
    first = writer.get(v1)
    other = writer.get(v2)
    assert first.status_code == other.status_code == 200
    assert first["ETag"] and other["ETag"]
    assert first["ETag"] != other["ETag"]
    assert first["ETag"] == created

    changed = writer.put(
        v2,
        {"headline": "u"},
        content_type="application/json",
        HTTP_IF_MATCH=other["ETag"],
    )
    assert changed.status_code == 200, changed.content
    stale = writer.put(
        v1,
        {"title": "w"},
        content_type="application/json",
        HTTP_IF_MATCH=first["ETag"],
    )
    assert stale.status_code == 412, stale.content
    assert Post.objects.get(pk=pk).title == "u"
    # v1's current ETag is accepted.
    fresh = writer.get(v1)
    assert fresh["ETag"] != first["ETag"]
    assert (
        writer.put(
            v1,
            {"title": "w"},
            content_type="application/json",
            HTTP_IF_MATCH=fresh["ETag"],
        ).status_code
        == 200
    )


@pytest.mark.django_db
@pytest.mark.urls(CONFLICT_URLS)
def test_differing_schema_out_without_state_of_is_e017(isolated, monkeypatch):
    # Built afresh under the isolated registries: state-a governs Post first.
    monkeypatch.delitem(sys.modules, CONFLICT_URLS, raising=False)
    importlib.import_module(CONFLICT_URLS)

    governed = transitions._GOVERNED[Post]
    assert governed.source is PostOutV1
    assert list(transitions._CONFLICTS[Post]) == ["state-b"]
    assert transitions._CONFLICTS[Post]["state-b"].source is PostOutV2

    errors = check_governed_versions(None)
    assert [e.id for e in errors] == ["scrud_django.E017"], errors
    (error,) = errors
    assert error.is_serious(), error
    assert error.obj is Post
    assert "tests.Post" in error.msg, error.msg
    assert "'state-a' and 'state-b'" in error.msg, error.msg
    assert "state_of" in error.msg, error.msg
    ran = checks.run_checks(tags=[checks.Tags.urls])
    assert "scrud_django.E017" in {message.id for message in ran}, ran

    # Built again (the URLconf imported twice): state-a still governs, and
    # the conflict is reported once.
    monkeypatch.delitem(sys.modules, CONFLICT_URLS)
    importlib.import_module(CONFLICT_URLS)
    assert transitions._GOVERNED[Post].source is PostOutV1
    assert [e.id for e in check_governed_versions(None)] == ["scrud_django.E017"]

    # The governing state is state-a's, PostOutV1's JSON, which an unsaved
    # post (no id yet) cannot give.
    unsaved = Post(title="t", state="draft", rbac_context="a")
    with pytest.raises(TypeError, match="PostOutV1"):
        transitions._GOVERNED[Post].state_of(unsaved)


@pytest.mark.django_db
@pytest.mark.urls(CONFLICT_URLS)
def test_a_conflicting_version_writes_under_the_governing_state(
    isolated, monkeypatch, post_policy, writer
):
    # E017 is a system check, which Django runs under neither WSGI nor ASGI:
    # whatever it reports, a write through state-b (whose own state is
    # PostOutV2's JSON, without "state" or "title") is decided on the
    # governing state, state-a's (PostOutV1's JSON), as through state-a.
    monkeypatch.delitem(sys.modules, CONFLICT_URLS, raising=False)
    importlib.import_module(CONFLICT_URLS)
    assert transitions._GOVERNED[Post].source is PostOutV1
    assert list(transitions._CONFLICTS[Post]) == ["state-b"]

    for title, status in (("t", 200), ("", 400)):
        with transitions.checked_save(Post):
            post = Post.objects.create(title=title, state="draft", rbac_context="a")
        path = f"/state-b/posts/{post.pk}/"
        response = writer.put(
            path,
            {"headline": title, "status": "published", "rbac_context": "a"},
            content_type="application/json",
            HTTP_IF_MATCH=writer.get(path)["ETag"],
        )
        assert response.status_code == status, (title, response.content)
        expected = "published" if status == 200 else "draft"
        assert Post.objects.get(pk=post.pk).state == expected
    # The refusal is the policy's on the governing state: a title is
    # required to publish.
    assert response.json()["type"] == WORKFLOW_ERROR


@pytest.mark.django_db
def test_versions_agreeing_on_the_state_are_no_conflict(isolated):
    first = workflow_check(POST, model=Post, state_of=post_state, label="agree-a")
    workflow_check(POST, model=Post, state_of=post_state, label="agree-b")
    workflow_check(POST, model=Post, state_of=post_state, label="agree-a")
    workflow_check(POST, model=Post, schema_out=PostOutV1, label="agree-c")
    workflow_check(POST, model=Post, schema_out=PostOutV1, label="agree-d")
    assert transitions._GOVERNED[Post].source is post_state
    assert transitions._GOVERNED[Post].contexts_for is first.contexts_for
    # Only agree-c and agree-d differ from the first (agree-a): one error.
    assert list(transitions._CONFLICTS[Post]) == ["agree-c", "agree-d"]
    (error,) = check_governed_versions(None)
    assert "'agree-a', 'agree-c' and 'agree-d'" in error.msg, error.msg
    # A different contexts_for is a conflict too (another version's).
    workflow_check(
        POST,
        model=Post,
        state_of=post_state,
        contexts_for=lambda post: [post.rbac_context],
        label="agree-e",
    )
    assert list(transitions._CONFLICTS[Post]) == ["agree-c", "agree-d", "agree-e"]
    # A version registering again with another state is refused: its
    # declaration is fixed for the process, its conflict kept.
    with pytest.raises(ImproperlyConfigured, match="'agree-c'"):
        workflow_check(POST, model=Post, state_of=post_state, label="agree-c")
    with pytest.raises(ImproperlyConfigured, match="'agree-b'"):
        workflow_check(
            POST,
            model=Post,
            state_of=post_state,
            contexts_for=lambda post: [post.rbac_context],
            label="agree-b",
        )
    assert list(transitions._CONFLICTS[Post]) == ["agree-c", "agree-d", "agree-e"]
    # Reset (a test's) and declared afresh with the first's state, the
    # versions no longer conflict.
    for label in ("agree-c", "agree-d", "agree-e"):
        _reset_version(label)
        workflow_check(POST, model=Post, state_of=post_state, label=label)
    assert Post not in transitions._CONFLICTS
    assert not check_governed_versions(None)


@pytest.mark.django_db
def test_an_unversioned_reregistration_still_replaces(isolated):
    def other_state(article):
        return {"state": article.state}

    govern(Article, ARTICLE, state_of=article_state, contexts_for=article_contexts)
    govern(Article, ARTICLE, state_of=other_state, contexts_for=article_contexts)
    assert transitions._GOVERNED[Article].state_of is other_state
    assert transitions._GOVERNED[Article].source is other_state
    assert Article not in transitions._SERVED_BY
    assert Article not in transitions._CONFLICTS
    # Through workflow_check too: the last one governs, and nothing is
    # reported.
    workflow_check(ARTICLE, model=Article, state_of=article_state)
    last = workflow_check(ARTICLE, model=Article, state_of=other_state)
    article = Article(title="t", state="draft", rbac_context="a")
    assert transitions._GOVERNED[Article].source is other_state
    assert transitions._GOVERNED[Article].state_of(article) == last.state(article)
    assert not check_governed_versions(None)


@pytest.mark.django_db
def test_an_unversioned_registration_after_a_versioned_one_is_a_version(isolated):
    workflow_check(POST, model=Post, state_of=post_state, label="mixed-a")
    workflow_check(POST, model=Post, schema_out=PostOutV1)
    assert transitions._GOVERNED[Post].source is post_state
    assert list(transitions._CONFLICTS[Post]) == [None]
    (error,) = check_governed_versions(None)
    assert "'mixed-a' and an unversioned API" in error.msg, error.msg


@pytest.fixture
def received():
    """Every ``scrud_post_save`` and ``scrud_post_delete`` sent while the
    test runs, as keyword dicts."""
    from scrud_django.core.signals import scrud_post_delete, scrud_post_save

    sent = []

    def receiver(sender, **kwargs):
        sent.append(kwargs)

    for signal in (scrud_post_save, scrud_post_delete):
        signal.connect(receiver, weak=False, dispatch_uid="test-api-label")
    yield sent
    for signal in (scrud_post_save, scrud_post_delete):
        signal.disconnect(dispatch_uid="test-api-label")


@pytest.mark.django_db
@VERSIONED
def test_a_writes_signals_and_decision_carry_the_version(
    served, post_policy, writer, received
):
    for version in BASES:
        path, etag = _draft(writer, version, "t")
        received.clear()
        response = writer.put(
            path,
            _body(version, "t", "published"),
            content_type="application/json",
            HTTP_IF_MATCH=etag,
        )
        assert response.status_code == 200, response.content
        (sent,) = received
        # The version's label, not the outer namespace ("x" for v2).
        assert sent["api_label"] == version
        assert sent["decision"].api_label == version
        assert sent["decision"].checked is True


@pytest.mark.django_db
@VERSIONED
def test_a_deletes_signal_carries_the_version(served, received, rf):
    from scrud_django.core.versions import serving_as

    from .versioned import POST_WORKFLOW

    post = Post.objects.create(title="t", state="draft", rbac_context="a")
    with serving_as("v1"):
        POST_WORKFLOW(label="v1").delete_checked(rf.delete("/"), instance=post)
    (sent,) = received
    assert sent["action"] == "DELETE"
    assert sent["api_label"] == "v1"


@pytest.mark.django_db
@pytest.mark.urls("tests.own_model_urls")
def test_an_unversioned_write_has_no_label(received, client):
    from tests.own_models import ARTICLE_WORKFLOW  # noqa: F401 (governs Article)

    from .fixtures import assign_role as role

    client.force_login(
        role(
            {
                "http.GET": [ARTICLE, f"{ARTICLE}/list"],
                "http.POST": [ARTICLE],
                "http.DELETE": [ARTICLE],
            },
            "a",
        )
    )
    response = client.post(
        "/api/articles/",
        {"title": "t", "state": "draft", "rbac_context": "a"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    response = client.delete(f"/api/articles/{response.json()['id']}/")
    assert response.status_code == 204, response.content
    saved, deleted = received
    assert saved["api_label"] is None
    assert saved["decision"].api_label is None
    assert deleted["api_label"] is None


@pytest.mark.django_db
@VERSIONED
def test_the_outbox_records_the_label(served, post_policy, writer, settings):
    from scrud_django.outbox.models import OutboxEvent

    settings.SCRUD_OUTBOX = {"TYPES": [POST]}
    for version in BASES:
        _draft(writer, version, "t")
    labels = list(
        OutboxEvent.objects.order_by("pk").values_list("api_label", flat=True)
    )
    assert labels == ["v1", "v2"]


@pytest.fixture
def label_calls():
    """`tests.workflow_actions.label_calls`, emptied before and after."""
    from .workflow_actions import label_calls

    label_calls.clear()
    yield label_calls
    label_calls.clear()


def _nested_labels(received):
    """The ``api_label`` each save the ``publish`` action made recorded
    (`tests.workflow_actions.record_publish_labels`)."""
    from .workflow_actions import NESTED_POLICY_TYPE

    return [
        sent["api_label"]
        for sent in received
        if sent.get("instance") is not None
        and getattr(sent["instance"], "content", {}).get("resource_type")
        == NESTED_POLICY_TYPE
    ]


@pytest.mark.django_db
@VERSIONED
def test_an_action_run_on_commit_serves_the_writes_label(
    served,
    post_policy,
    writer,
    received,
    label_calls,
    settings,
    django_capture_on_commit_callbacks,
):
    # The publish action runs once the transaction commits: under
    # ATOMIC_REQUESTS (as here, the test's transaction) that is after the
    # version's serving_as has ended. It runs serving the write's label all
    # the same, so its lookups are the version's and a save it makes
    # records the label.
    from scrud_django.core.versions import audit_label, serving_label

    settings.SCRUD_WORKFLOW_ACTIONS = ["tests.workflow_actions.labelled_posts"]
    for version in BASES:
        path, etag = _draft(writer, version, "t")
        received.clear()
        label_calls.clear()
        with django_capture_on_commit_callbacks(execute=True):
            response = writer.put(
                path,
                _body(version, "t", "published"),
                content_type="application/json",
                HTTP_IF_MATCH=etag,
            )
            assert response.status_code == 200, response.content
            assert serving_label() is None
            assert label_calls == []
        assert label_calls == [(version, version)]
        assert _nested_labels(received) == [version]
        assert serving_label() is None and audit_label() is None


@pytest.mark.django_db
@VERSIONED
def test_an_action_run_on_commit_records_a_routes_audit_label(
    served,
    post_policy,
    writer,
    received,
    label_calls,
    settings,
    django_capture_on_commit_callbacks,
):
    # The legacy route's write is labelled "v0" for audit: its action, run
    # on commit, records "v0" and serves no version (v0 is none).
    settings.SCRUD_WORKFLOW_ACTIONS = ["tests.workflow_actions.labelled_posts"]
    with transitions.checked_save(Post):
        post = Post.objects.create(title="t", state="draft", rbac_context="a")
    with django_capture_on_commit_callbacks(execute=True):
        response = writer.post(
            f"/v0/posts/{post.pk}/",
            {"state": "published"},
            content_type="application/json",
        )
    assert response.status_code == 200, response.content
    assert label_calls == [(None, "v0")]
    assert _nested_labels(received) == ["v0"]


@pytest.mark.django_db
@VERSIONED
def test_a_routes_api_label_is_recorded_without_changing_the_lookups(
    served, post_policy, received, rf
):
    # write(api_label=...) and delete(api_label=...) label what the write
    # records (its decision, its signal, its outbox row) only: the lookups
    # (slugs, hooks, the catalog) still read the version serving the
    # request, if any, never the one the label names.
    from scrud_django.core.versions import serving_as, serving_label

    from .versioned import POST_WORKFLOW

    workflow = POST_WORKFLOW(label="v1")
    user = assign_role({**WRITER, "http.DELETE": [POST]}, "a")

    def request(method):
        made = getattr(rf, method)("/v0/posts/")
        made.user = user
        made._dont_enforce_csrf_checks = True
        return made

    for serving, label in ((None, "v1"), ("v2", "v0")):
        with transitions.checked_save(Post):
            post = Post.objects.create(title="t", state="draft", rbac_context="a")
        seen = []

        def save(post=post, seen=seen):
            seen.append(serving_label())
            post.state = "published"
            post.save()
            return post

        received.clear()
        with serving_as(serving):
            workflow.write(
                request("post"),
                instance=post,
                values={"state": "published"},
                save=save,
                api_label=label,
            )

            def delete(post=post, seen=seen):
                seen.append(serving_label())
                post.delete()

            workflow.delete(
                request("delete"), instance=post, delete=delete, api_label=label
            )
        assert seen == [serving, serving]
        saved, deleted = received
        assert saved["decision"].api_label == saved["api_label"] == label
        assert deleted["api_label"] == label


def _contexts_closing_over(value):
    return lambda post: [post.rbac_context] if value else []


@pytest.mark.django_db
def test_a_version_registered_again_with_an_equal_other_typed_contexts_is_refused(
    isolated,
):
    label = "strict-contexts"
    try:
        workflow_check(
            POST,
            model=Post,
            state_of=post_state,
            contexts_for=_contexts_closing_over(1),
            label=label,
        )
        workflow_check(
            POST,
            model=Post,
            state_of=post_state,
            contexts_for=_contexts_closing_over(1),
            label=label,
        )
        with pytest.raises(ImproperlyConfigured, match=f"'{label}'"):
            workflow_check(
                POST,
                model=Post,
                state_of=post_state,
                contexts_for=_contexts_closing_over(True),
                label=label,
            )
    finally:
        _reset_version(label)


#: Whether the writer in "a" may also read posts in "b": a write to a row
#: moved there is then refused with 403, else 404 (the row is hidden), as
#: the unversioned README router answers
#: (`tests.test_ninja_own_models`).
READS_B = pytest.mark.parametrize(
    "reads_b, status", [(False, 404), (True, 403)], ids=["unreadable", "readable"]
)


@pytest.mark.django_db
@VERSIONED
@READS_B
@pytest.mark.parametrize("version", list(BASES))
def test_a_put_to_a_row_moved_after_its_load_is_refused(
    served, client, monkeypatch, version, reads_b, status
):
    # The route's load allowed the PUT on the row in "a"; another request
    # moved it to "b", where the writer may not write, before the lock. The
    # router checks the row again as locked (check_stored=), so a PUT
    # sending the old context back does not move it out of "b".
    grants = [(WRITER, "a"), (READER, "b")] if reads_b else [(WRITER, "a")]
    client.force_login(user_with(*grants))
    location, etag = _draft(client, version, "t")
    pk = int(location.rstrip("/").rsplit("/", 1)[1])
    save_checked = ModelWorkflow._save_checked

    def moved_first(self, *args, **kwargs):
        with transitions.checked_save(Post):
            Post.objects.filter(pk=pk).update(rbac_context="b")
        return save_checked(self, *args, **kwargs)

    monkeypatch.setattr(ModelWorkflow, "_save_checked", moved_first)
    response = client.put(
        location,
        _body(version, "x", "draft"),
        content_type="application/json",
        HTTP_IF_MATCH=etag,
    )
    assert response.status_code == status, response.content
    stored = Post.objects.get(pk=pk)
    assert (stored.title, stored.rbac_context) == ("t", "b")
