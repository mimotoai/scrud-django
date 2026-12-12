"""The stranded-instance check of an adoption (#62, spec
``2026-12-11-workflow-policy-revisions-design`` §3) covers an app's own
models governed under the policy's type IRI (``core.transitions.govern``):
``tests.Article``, governed as ``tests://Article`` by ``tests.urls`` and by
its ninja router (`tests.own_models`) alike. A row of it in the policy's
context in no state, or in several, of the policy put in effect is stranded,
named by its model and key, with no link (the core cannot reverse an app's
hand-written routes); one whose ``state_of`` or ``contexts_for`` raises is
stranded with its error's class; one in another context, or in none, is not
checked.

Each test runs on both front ends: a revisioned policy for ``tests://Article``
in "org" whose revisions an administrator drafts and adopts through the API."""

import json
from uuid import uuid4

import pytest
from django.db import DatabaseError, connections, transaction
from django.test import Client, override_settings
from django.urls import get_resolver
from django.utils.http import quote_etag
from django.utils.timezone import now

from scrud_django.core import adoption, transitions, writes
from scrud_django.models import Resource, ResourceType
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)
from scrud_django.workflow import WORKFLOW_POLICY_REVISION_SLUG

from .factories import UserFactory
from .front_ends import api_url
from .models import Article, Post
from .workflow_defaults import ARTICLE, article_contexts, article_state

STRANDED = "https://api.openteams.com/http-problem/workflow-policy-revision-stranded"

# Revision 1: an article is a draft or published.
REVISION_1 = {
    "initial_states": {"draft": 'state == "draft"'},
    "states": {"published": 'state == "published"'},
    "transitions": {"publish": {"from": "draft", "to": "published"}},
}
# Revision 2: "published" is gone; "done" articles are in two states.
REVISION_2 = {
    "initial_states": {"draft": 'state == "draft"'},
    "states": {
        "approved": 'state == "done"',
        "rejected": 'state == "done" || state == "refused"',
    },
    "transitions": {},
}


@pytest.fixture
def registry(monkeypatch, db):
    """The registry of governed models as the test found it, restored
    afterwards, ``tests.Article`` governed by both URLconfs that govern it
    (`tests.urls`, `tests.own_model_urls`) first."""
    get_resolver().url_patterns  # noqa: B018 (tests.urls governs Article)
    import tests.own_model_urls  # noqa: F401 (tests.own_models governs it)

    monkeypatch.setattr(transitions, "_GOVERNED", dict(transitions._GOVERNED))
    monkeypatch.setattr(transitions, "_SERVED_BY", dict(transitions._SERVED_BY))
    monkeypatch.setattr(transitions, "_CONFLICTS", dict(transitions._CONFLICTS))
    return transitions._GOVERNED


def admin():
    client = Client()
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    return client


def article_flow(front_end, *revisions):
    """A revisioned policy for ``tests://Article`` in "org" adopting
    nothing, each of `revisions` (state fields) drafted for it through the
    API, numbered from 1."""
    workflow_policy_resource_type()
    policy = ResourceRegistration.register(
        {"resource_type": ARTICLE, "rbac_context": "org", "name": "flow"},
        "workflow-policies",
    )
    client = admin()
    for number, fields in enumerate(revisions, start=1):
        response = client.post(
            api_url(front_end, f"{WORKFLOW_POLICY_REVISION_SLUG}-list"),
            json.dumps(
                {
                    "policy": str(policy.pk),
                    "rbac_context": "org",
                    "revision": number,
                    **fields,
                }
            ),
            content_type="application/json",
        )
        assert response.status_code == 201, response.content
    return policy


def put_policy(front_end, policy, **changes):
    """An administrator's PUT of `policy` as stored, with `changes`."""
    stored = Resource.objects.get(pk=policy.pk)
    return admin().put(
        api_url(front_end, "workflow-policies-detail", args=[policy.pk]),
        json.dumps(dict(stored.content, **changes)),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(stored.etag),
    )


def adopted_of(policy):
    return Resource.objects.get(pk=policy.pk).content.get("adopted")


def article(state, context="org", title="t"):
    """A ``tests.Article`` in `state` and `context`, saved as checked (an
    unchecked save would log the workflow errors of the settings default)."""
    with transitions.checked_save(Article):
        return Article.objects.create(title=title, state=state, rbac_context=context)


def entry(row, *states, **more):
    """The ``stranded`` entry naming the article `row`, in `states`."""
    return {
        "model": "tests.Article",
        "key": str(row.pk),
        "href": None,
        "states": list(states),
        **more,
    }


def governing_article(registry, *, state_of=article_state, contexts_for=None):
    """``tests.Article`` governed as ``tests://Article`` with `state_of` and
    `contexts_for` (default `article_contexts`), for this test only."""
    registry[Article] = transitions.Governed(
        ARTICLE, state_of, contexts_for or article_contexts, state_of
    )


@pytest.mark.django_db
def test_a_stranded_article_is_named_by_model_and_key(front_end, registry):
    policy = article_flow(front_end, REVISION_1)
    article("draft")
    lost = article("lost")

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["type"] == STRANDED
    assert body["revision"] == 1
    assert body["count"] == 1
    assert body["stranded"] == [entry(lost)]
    assert body["detail"] == (
        f"Revision 1 of workflow policy 'flow' leaves 1 resource of {ARTICLE} "
        f"in context 'org' in no state or in several: tests.Article {lost.pk}."
    )
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_an_article_in_several_states_is_stranded(front_end, registry):
    policy = article_flow(front_end, REVISION_1, REVISION_2)
    article("draft")
    done = article("done")

    response = put_policy(front_end, policy, adopted=2)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(done, "approved", "rejected")]
    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_articles_in_another_context_or_none_are_not_checked(front_end, registry):
    # An article whose contexts_for gives none is under the settings default
    # only.
    governing_article(
        registry,
        contexts_for=lambda row: [] if row.title == "nowhere" else [row.rbac_context],
    )
    policy = article_flow(front_end, REVISION_1)
    article("draft")
    article("lost", context="elsewhere")
    article("lost", title="nowhere")

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 200, response.content
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_every_article_in_one_state_adopts(front_end, registry):
    policy = article_flow(front_end, REVISION_1)
    article("draft")
    article("published")

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 200, response.content
    assert adopted_of(policy) == 1


@pytest.mark.django_db
def test_a_raising_state_of_is_stranded_with_its_error(front_end, registry, caplog):
    def state_of(row):
        if row.title == "broken":
            raise ValueError("no state")
        return article_state(row)

    governing_article(registry, state_of=state_of)
    policy = article_flow(front_end, REVISION_1)
    article("draft")
    broken = article("draft", title="broken")

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(broken, error="ValueError")]
    assert adopted_of(policy) is None
    # Logged with its traceback, not only named.
    (record,) = [
        record for record in caplog.records if record.name == "scrud_django.workflow"
    ]
    assert record.levelname == "WARNING"
    assert record.getMessage() == (
        f"Adopting a policy for {ARTICLE}: the governed row tests.Article pk "
        f"{broken.pk} could not be checked in context 'org' (its contexts_for "
        "or state_of raised); it is stranded."
    )
    assert record.exc_info[0] is ValueError


@pytest.mark.django_db
def test_a_raising_contexts_for_is_stranded_with_its_error(front_end, registry):
    def contexts_for(row):
        if row.title == "broken":
            raise LookupError("no contexts")
        return [row.rbac_context]

    governing_article(registry, contexts_for=contexts_for)
    policy = article_flow(front_end, REVISION_1)
    article("draft")
    broken = article("draft", title="broken")
    # A contexts_for giving no str contexts is refused as a write's is.
    governing_article(
        registry,
        contexts_for=lambda row: 7 if row.title == "seven" else contexts_for(row),
    )
    seven = article("draft", title="seven")

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [
        entry(broken, error="LookupError"),
        entry(seven, error="TypeError"),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("raising", ["state_of", "contexts_for"])
def test_a_database_error_is_raised_not_reported(front_end, registry, raising):
    """A ``DatabaseError`` from ``state_of`` or ``contexts_for`` is no
    stranded row: it is raised, failing the adoption (a 500 outside the
    tests, which propagate it), not refused as the 409 naming stranded rows;
    the adoption changes nothing."""
    policy = article_flow(front_end, REVISION_1)
    article("draft")
    article("draft", title="broken")

    def broken(row):
        if row.title == "broken":
            raise DatabaseError("the database went away")
        hook = article_state if raising == "state_of" else article_contexts
        return hook(row)

    governing_article(registry, **{raising: broken})

    with pytest.raises(DatabaseError, match="the database went away"):
        put_policy(front_end, policy, adopted=1)

    assert adopted_of(policy) is None


@pytest.mark.django_db
def test_rows_are_locked_in_batches(front_end, registry, monkeypatch):
    """Both scans, of the type's resources and of the governed rows, lock
    their candidates by key (``locking_by_key``, ``select_for_update``),
    `LOCK_BATCH_SIZE` at a time, in key order."""
    monkeypatch.setattr(adoption, "LOCK_BATCH_SIZE", 2)
    policy = article_flow(front_end, REVISION_1)
    # Resources of the type IRI too (stored past the API).
    article_type = ResourceType.objects.create(
        type_uri=ARTICLE,
        slug="adoption-batched-articles",
        modified_at=now(),
        etag=uuid4().hex,
        revision="1",
    )
    resources = [
        Resource.objects.create(
            resource_type=article_type,
            content={"rbac_context": "org", "state": "lost"},
            etag=uuid4().hex,
            modified_at=now(),
        )
        for _ in range(3)
    ]
    lost = [article("lost") for _ in range(5)]
    batches = []
    lock = adoption.locking_by_key

    def spied(model, keys, using, *, batch_size):
        for queryset in lock(model, keys, using, batch_size=batch_size):
            # Evaluated here (its rows cached for the caller): the batch.
            locked = [row.pk for row in queryset]
            batches.append(
                (model._meta.label, queryset.query.select_for_update, locked)
            )
            yield queryset

    monkeypatch.setattr(adoption, "locking_by_key", spied)

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    stranded = response.json()["stranded"]
    assert [found["key"] for found in stranded[:3]] == [
        str(resource.pk) for resource in resources
    ]
    assert stranded[3:] == [entry(row) for row in lost]
    keys = [resource.pk for resource in resources]
    rows = [row.pk for row in lost]
    assert batches == [
        ("scrud_django.Resource", True, keys[:2]),
        ("scrud_django.Resource", True, keys[2:]),
        ("tests.Article", True, rows[:2]),
        ("tests.Article", True, rows[2:4]),
        ("tests.Article", True, rows[4:]),
    ]


@pytest.mark.django_db
def test_resources_first_then_rows_under_one_count_and_cap(
    front_end, registry, monkeypatch
):
    """The resources of the type come first, then the governed rows, under
    one ``count`` and the one cap."""
    policy = article_flow(front_end, REVISION_1)
    lost = article("lost")
    resources = [
        {"key": str(key), "href": None, "states": []}
        for key in range(adoption.STRANDED_CAP)
    ]
    monkeypatch.setattr(
        adoption, "stranded_resources", lambda *args, **kwargs: iter(resources)
    )

    response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    body = response.json()
    assert body["count"] == adoption.STRANDED_CAP + 1
    assert body["stranded"] == resources
    assert body["detail"].endswith(f"{adoption.STRANDED_CAP - 1}, and 1 more."), body
    assert f"tests.Article {lost.pk}" not in body["detail"]


@pytest.mark.django_db
def test_governed_models_answers_the_governing_registration(registry):
    governed = registry[Article]

    assert transitions.governed_models(ARTICLE) == [(Article, governed)]
    assert transitions.governed_models("tests://Nothing") == []


@pytest.mark.django_db
def test_governed_models_answers_the_first_version_registration(registry):
    """A model API versions govern is checked with its governing
    registration, the first (``scrud_django.E017`` reports the others)."""
    iri = "tests://GovernedModelsPost"
    registry.pop(Post, None)
    transitions._SERVED_BY.pop(Post, None)
    transitions._CONFLICTS.pop(Post, None)

    def first_state(row):
        return {"state": row.state}

    def other_state(row):
        return {"state": row.state, "title": row.title}

    transitions.govern(
        Post, iri, state_of=first_state, contexts_for=article_contexts, label="gm-1"
    )
    transitions.govern(
        Post, iri, state_of=other_state, contexts_for=article_contexts, label="gm-2"
    )

    ((model, governed),) = transitions.governed_models(iri)
    assert model is Post
    assert governed.state_of is first_state
    assert governed == transitions.governing(Post, iri, versioned=True)


class ArticlesOnOther:
    """A database router writing ``tests.Article``'s rows on "other" (and
    nothing else: the policy, its revisions and the resources stay on
    "default")."""

    def db_for_write(self, model, **hints):
        return "other" if model is Article else None

    db_for_read = db_for_write


@pytest.mark.django_db(databases=["default", "other"])
def test_rows_are_checked_on_their_models_database(front_end, registry):
    """A governed model's rows are scanned and locked where the model is
    written (``router.db_for_write``), not on the policy's database."""
    policy = article_flow(front_end, REVISION_1)
    with override_settings(DATABASE_ROUTERS=[ArticlesOnOther()]):
        article("draft")
        lost = article("lost")
        assert not Article.objects.using("default").exists()

        response = put_policy(front_end, policy, adopted=1)

    assert response.status_code == 409, response.content
    assert response.json()["stranded"] == [entry(lost)]
    assert adopted_of(policy) is None


@pytest.mark.django_db(transaction=True, databases=["default", "other"])
def test_rows_on_another_database_stay_locked_until_the_adoption_commits(
    committed_types, front_end, registry, monkeypatch
):
    """The rows of a model written on another database than the policy's
    are locked in a transaction there that encloses the policy write's: it
    commits after the policy's, so that an update of one of them waits for
    the adoption to commit."""
    policy = article_flow(front_end, REVISION_1)
    client = admin()
    events = []

    def recording(alias):
        connection = connections[alias]
        commit = connection.commit

        def recorded():
            events.append(("commit", alias))
            commit()

        monkeypatch.setattr(connection, "commit", recorded)

    lock = adoption.locking_by_key

    def spied(model, keys, using, **kwargs):
        events.append(("lock", model._meta.label, using))
        assert connections[using].in_atomic_block
        return lock(model, keys, using, **kwargs)

    with override_settings(DATABASE_ROUTERS=[ArticlesOnOther()]):
        article("draft")
        stored = Resource.objects.get(pk=policy.pk)
        recording("default")
        recording("other")
        monkeypatch.setattr(adoption, "locking_by_key", spied)

        response = client.put(
            api_url(front_end, "workflow-policies-detail", args=[policy.pk]),
            json.dumps(dict(stored.content, adopted=1)),
            content_type="application/json",
            HTTP_IF_MATCH=quote_etag(stored.etag),
        )

    assert response.status_code == 200, response.content
    locked = events.index(("lock", "tests.Article", "other"))
    assert events[locked + 1 :] == [("commit", "default"), ("commit", "other")]
    assert adopted_of(policy) == 1


@pytest.mark.django_db(databases=["default", "other"])
def test_enclosing_ends_with_the_outermost_write_transaction():
    """`enclosing` opens a transaction on each other database that ends
    with the outermost ``write_transaction`` on the write's database; with
    the block itself outside one, or when a transaction opened there since
    is still open (ending it first would close them out of order)."""
    default, other = connections["default"], connections["other"]
    depth, default_depth = len(other.atomic_blocks), len(default.atomic_blocks)
    with writes.write_transaction("default"):
        with transaction.atomic(using="other"):
            with writes.enclosing(["other"], "default"):
                assert len(other.atomic_blocks) == depth + 2
            # Opened while another opened since is open: the block's own.
            assert len(other.atomic_blocks) == depth + 1
        with writes.enclosing(["other", "default"], "default"):
            assert len(other.atomic_blocks) == depth + 1
            assert len(default.atomic_blocks) == default_depth + 1
        # Still open: it ends after the write transaction.
        assert len(other.atomic_blocks) == depth + 1
        with writes.write_transaction("default"):
            # Not the outermost: the outermost's, opened once.
            with writes.enclosing(["other"], "default"):
                assert len(other.atomic_blocks) == depth + 1
        assert len(other.atomic_blocks) == depth + 1
    assert len(other.atomic_blocks) == depth
    with writes.enclosing(["other"], "default"):
        assert len(other.atomic_blocks) == depth + 1
    assert len(other.atomic_blocks) == depth
