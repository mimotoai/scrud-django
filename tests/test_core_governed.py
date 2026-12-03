"""`scrud_django.core.transitions`' governed models: an app's own model
recorded with ``govern`` has its saves that skip the workflow check (any
save outside ``checked_save``) logged, as a resource's are, and its IRI is
one ``scrud_django.W006`` accepts."""

import logging

import pytest
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.urls import get_resolver
from django.utils.timezone import now
from django.utils.translation import gettext_lazy

from scrud_django.checks import check_workflow_action_types
from scrud_django.core import transitions
from scrud_django.core.transitions import (
    checked_save,
    contexts_of,
    govern,
    governed_type_iris,
)
from scrud_django.registration import (
    ResourceRegistration,
    workflow_policy_resource_type,
)

from .models import Article, Note
from .workflow_actions import article_on_save
from .workflow_defaults import (
    ARTICLE,
    article_contexts,
    article_state,
    read_workflow_policy,
)

NOTE_FLOW = "tests://NoteFlow"


@pytest.fixture
def registry(monkeypatch, db):
    """The registry of governed models as the test found it, restored
    afterwards (``Article`` is governed already: the URLconfs govern it).
    The URLconfs that govern it (``tests.urls``, and ``tests.own_model_urls``
    through ``tests.own_models``) are imported first, so that their own
    ``govern`` is not undone with the test's: each is imported once. The
    receivers ``govern`` connects stay connected: they consult the registry,
    so a model it no longer holds is left alone."""
    get_resolver().url_patterns  # noqa: B018 (governs the URLconf's models)
    import tests.own_model_urls  # noqa: F401 (tests.own_models governs Article)

    monkeypatch.setattr(transitions, "_GOVERNED", dict(transitions._GOVERNED))


@pytest.fixture
def governed_article(registry):
    govern(Article, ARTICLE, state_of=article_state, contexts_for=article_contexts)


def warnings_logged(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "scrud_django.workflow" and record.levelno == logging.WARNING
    ]


def draft_in_a():
    return Article.objects.create(title="t", state="draft", rbac_context="a")


@pytest.mark.django_db
def test_an_unchecked_invalid_save_of_a_governed_model_warns(governed_article, caplog):
    article = draft_in_a()
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save()
    found = warnings_logged(caplog)
    assert len(found) == 1
    assert found[0].startswith(
        f"Saving tests.Article pk {article.pk} of tests://Article skipped the "
        "workflow check, which it fails in context 'a'"
    )
    # Logged, not refused.
    assert Article.objects.get(pk=article.pk).state == "archived"


@pytest.mark.django_db
def test_an_unchecked_valid_save_does_not_warn(governed_article, caplog):
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article = draft_in_a()
        article.state = "published"
        article.save()
    assert warnings_logged(caplog) == []


@pytest.mark.django_db
def test_an_unchecked_create_in_no_initial_state_warns(governed_article, caplog):
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article = Article.objects.create(state="published", rbac_context="a")
    found = warnings_logged(caplog)
    assert len(found) == 1
    assert found[0].startswith(f"Saving tests.Article pk {article.pk} of ")


@pytest.mark.django_db
def test_the_prior_state_is_the_stored_row(governed_article, caplog):
    # The instance in hand is not the prior state: the stored row is.
    article = draft_in_a()
    Article.objects.filter(pk=article.pk).update(state="published")
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save()
    assert warnings_logged(caplog) == []


@pytest.mark.django_db
def test_a_checked_save_does_not_warn(governed_article, caplog):
    article = draft_in_a()
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        with checked_save(Article):
            article.save()
    assert warnings_logged(caplog) == []
    # Only while it is open.
    article.state = "draft"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save()
    assert len(warnings_logged(caplog)) == 1


@pytest.mark.django_db
def test_a_raw_save_does_not_warn(governed_article, caplog):
    # Fixture loading (``loaddata``) saves raw, as it does a resource, which
    # is not logged either.
    article = draft_in_a()
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save_base(raw=True)
    assert warnings_logged(caplog) == []


@pytest.mark.django_db
def test_an_ungoverned_model_is_left_alone(registry, caplog):
    transitions._GOVERNED.pop(Article, None)
    article = draft_in_a()
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save()
    assert warnings_logged(caplog) == []
    assert ARTICLE not in governed_type_iris()


def note_state(note):
    return {"state": note.text, "rbac_context": note.rbac_context}


def note_contexts(note):
    return [note.rbac_context]


@pytest.mark.django_db
def test_a_nested_save_of_another_governed_model_still_warns(governed_article, caplog):
    # A stored policy for Note's own IRI, shaped as Article's.
    workflow_policy_resource_type()
    policy = read_workflow_policy("tests.static.article_flow", "workflow.json")
    ResourceRegistration.register(
        {**policy, "resource_type": NOTE_FLOW, "rbac_context": "a"},
        "workflow-policies",
    )
    govern(Note, NOTE_FLOW, state_of=note_state, contexts_for=note_contexts)
    note = Note.objects.create(
        text="draft", rbac_context="a", etag="e", modified_at=now()
    )
    article = draft_in_a()
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        with checked_save(Article):
            # As a save() override of Article saving a second model would.
            article.state = "archived"
            article.save()
            note.text = "archived"
            note.save()
    found = warnings_logged(caplog)
    assert len(found) == 1
    assert found[0].startswith(
        f"Saving tests.Note pk {note.pk} of tests://NoteFlow skipped the "
        "workflow check, which it fails in context 'a'"
    )


@pytest.mark.django_db
def test_governing_a_model_under_a_second_iri_is_refused(governed_article):
    with pytest.raises(ImproperlyConfigured, match="tests.Article"):
        govern(
            Article,
            "tests://Other",
            state_of=article_state,
            contexts_for=article_contexts,
        )
    # The same IRI again (a URLconf imported twice) replaces the callables.
    govern(Article, ARTICLE, state_of=note_state, contexts_for=article_contexts)
    assert transitions._GOVERNED[Article].state_of is note_state
    assert governed_type_iris() == frozenset(
        governed.iri for governed in transitions._GOVERNED.values()
    )
    assert ARTICLE in governed_type_iris()
    assert "tests://Other" not in governed_type_iris()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model",
    [object(), "tests.Article", None, Article()],
    ids=["object", "str", "None", "instance"],
)
def test_govern_checks_its_label_and_model_before_reading_them(
    registry, monkeypatch, model
):
    # A label no version could have is govern's own ValueError whatever the
    # model argument (formatting a non-model's name raised AttributeError
    # first), and a model argument that is not a Django model class is a
    # TypeError before anything is recorded or connected.
    monkeypatch.setattr(transitions, "_SERVED_BY", dict(transitions._SERVED_BY))
    governed = dict(transitions._GOVERNED)
    served = dict(transitions._SERVED_BY)
    with pytest.raises(ValueError, match="label"):
        govern(
            model,
            "tests://NotAModel",
            state_of=article_state,
            contexts_for=article_contexts,
            label="v1\n",
        )
    for label in (None, "v1"):
        with pytest.raises(TypeError, match="model class"):
            govern(
                model,
                "tests://NotAModel",
                state_of=article_state,
                contexts_for=article_contexts,
                label=label,
            )
    assert transitions._GOVERNED == governed
    assert transitions._SERVED_BY == served
    assert "tests://NotAModel" not in governed_type_iris()


def w006(found):
    return [(m.id, m.level, m.obj) for m in found if m.id == "scrud_django.W006"]


@pytest.mark.django_db
def test_w006_accepts_a_governed_models_iri(governed_article, monkeypatch):
    import tests.workflow_actions

    # SCRUD_WORKFLOW_ACTIONS names mappings by dotted path.
    monkeypatch.setattr(
        tests.workflow_actions,
        "governed_and_unknown",
        {
            ARTICLE: {"on_save": article_on_save},
            "tests://NoSuchType": {"on_save": article_on_save},
        },
        raising=False,
    )
    with override_settings(
        SCRUD_WORKFLOW_ACTIONS=["tests.workflow_actions.governed_and_unknown"]
    ):
        found = check_workflow_action_types(None, databases=["default"])
        assert w006(found) == [
            ("scrud_django.W006", checks.WARNING, "tests://NoSuchType")
        ]
        # Not governed, nor a registered resource type: warned of.
        del transitions._GOVERNED[Article]
        found = check_workflow_action_types(None, databases=["default"])
        assert [obj for (_, _, obj) in w006(found)] == [ARTICLE, "tests://NoSuchType"]


@pytest.mark.django_db
def test_a_model_in_no_context_is_checked_under_the_default_policy(registry, caplog):
    # contexts_for gives none: the settings default applies under context
    # None, as for a resource in no context.
    govern(Article, ARTICLE, state_of=article_state, contexts_for=lambda obj: [])
    article = draft_in_a()
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save()
    found = warnings_logged(caplog)
    assert len(found) == 1
    assert found[0].startswith(
        f"Saving tests.Article pk {article.pk} of tests://Article skipped the "
        "workflow check, which it fails in context None"
    )


@pytest.mark.django_db
def test_an_unchecked_save_in_a_bare_string_context_is_logged_there(registry, caplog):
    # A contexts_for giving a bare str names one context for a save that
    # skipped the workflow check too (contexts_of), as the workflow check
    # and scoped-rbac read it: "ab", not "a" and "b", before and after.
    govern(
        Article,
        ARTICLE,
        state_of=article_state,
        contexts_for=lambda obj: obj.rbac_context,
    )
    article = Article.objects.create(title="t", state="draft", rbac_context="ab")
    article.state = "archived"
    with caplog.at_level(logging.WARNING, logger="scrud_django.workflow"):
        article.save()
    found = warnings_logged(caplog)
    assert len(found) == 1, found
    assert found[0].startswith(
        f"Saving tests.Article pk {article.pk} of tests://Article skipped the "
        "workflow check, which it fails in context 'ab'"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "given, said", [(5, "gave int"), (["a", 5], "gave list holding int")]
)
def test_an_unchecked_save_whose_contexts_are_no_str_fails(registry, given, said):
    # A contexts_for giving no str contexts fails the save that skipped the
    # workflow check (a TypeError naming the model), as one that raises
    # does: never logged in some other context. ["a", 5] was logged in "a"
    # (and 5) before.
    article = Article.objects.create(title="t", state="draft", rbac_context="a")
    govern(Article, ARTICLE, state_of=article_state, contexts_for=lambda obj: given)
    article.state = "archived"
    with pytest.raises(TypeError, match=f"contexts_for of tests.Article {said}"):
        article.save()
    assert Article.objects.get(pk=article.pk).state == "draft"


def test_contexts_of_reads_contexts_as_scoped_rbac_does():
    # A str is one context, an iterable of str its items; [None] (scoped-
    # rbac's object_contexts of a nullable rbac_context without a value)
    # names no context. Anything else fails closed, naming the model.
    article = Article(title="t")
    assert contexts_of(lambda obj: "ab", article) == ["ab"]
    assert contexts_of(lambda obj: ("a", "b"), article) == ["a", "b"]
    assert contexts_of(lambda obj: (c for c in "ab"), article) == ["a", "b"]
    assert contexts_of(lambda obj: [], article) == []
    assert contexts_of(lambda obj: [None], article) == [None]
    for given in (None, 5, article, ["a", 5], gettext_lazy("a"), b"a", [b"a"]):
        with pytest.raises(TypeError, match="contexts_for of tests.Article gave"):
            contexts_of(lambda obj, given=given: given, article)
    # The message names the offending item's type, even when it is the
    # container's own.
    for given, said in (
        (["a", ["b"]], "gave list holding list"),
        (["a", 5], "gave list holding int"),
        (5, "gave int:"),
    ):
        with pytest.raises(TypeError, match=said):
            contexts_of(lambda obj, given=given: given, article)
