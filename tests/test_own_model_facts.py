"""An app's own model reads the operation's facts as scrud's resource item
routes do (#60, follow-up ``own-model-stored-in-object-check``): its item
routes (``tests.own_models``, on scoped-rbac's blocks through
``ModelWorkflow.covered``) and the entry points ``ModelWorkflow.write`` and
``.delete`` defer, before the lookup, a condition reading ``stored`` (or
``prior_states``), and decide it on the row: ``stored`` is the row as the
workflow reads it (``state_of``, what a PUT records), never ``null``.

Every condition here is on ``tests.own_model_urls``, whose grants of
``http.GET`` cover ``ARTICLE`` and its list."""

import json

import pytest
from django.test import Client, RequestFactory
from scoped_rbac import access, iris
from scoped_rbac.policy import Permission

from scrud_django.core import facts, transitions

from .fixtures import user_with
from .models import Article
from .own_models import ARTICLE_WORKFLOW
from .versioned_fixtures import served  # noqa: F401 (a fixture)
from .workflow_defaults import ARTICLE

OWNS = "stored.title == requester.iri"
# The form the README advised for an own model's PUT while its request
# check could not defer: true for every holder wherever `stored` read null.
OWNS_OR_UNLOOKED = "stored == null || stored.title == requester.iri"
READS = {"http.GET": [ARTICLE, f"{ARTICLE}/list"]}
NOT_YOURS = "Only its owner may change it."


def cel(condition, message=None):
    grant = {"condition": condition}
    if message is not None:
        grant["message"] = message
    return grant


def iri_of(user):
    return iris.user_iri(RequestFactory().get("/"), user)


def client_for(user):
    client = Client()
    client.force_login(user)
    return client


def stored(title, *, context="a", state="draft"):
    with transitions.checked_save(Article):
        return Article.objects.create(title=title, state=state, rbac_context=context)


def url(article_or_pk):
    pk = getattr(article_or_pk, "pk", article_or_pk)
    return f"/api/articles/{pk}/"


def put(user, article, body):
    return client_for(user).put(
        url(article),
        json.dumps(body),
        content_type="application/json",
        HTTP_ACCEPT="application/json",
    )


def delete(user, article):
    return client_for(user).delete(url(article), HTTP_ACCEPT="application/json")


def row(article):
    return Article.objects.filter(pk=article.pk).values("title", "state").first()


def owners(condition, *, reads=True, message=None):
    """Two users granted ``http.PUT`` and ``http.DELETE`` on articles in
    "a" under `condition` (and the reads, with `reads`): ``(owner, other)``
    and an article in "a" titled with the owner's IRI."""
    grants = {
        "http.PUT": {ARTICLE: cel(condition, message)},
        "http.DELETE": {ARTICLE: cel(condition, message)},
    }
    if reads:
        grants.update(READS)
    owner, other = user_with((grants, "a")), user_with((grants, "a"))
    return owner, other, stored(iri_of(owner))


def body_of(article):
    return {"title": article.title, "state": "draft", "rbac_context": "a"}


# 1. The owner's PUT and DELETE succeed.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_the_owner_puts_and_deletes_under_a_plain_stored_condition():
    owner, _, article = owners(OWNS)
    response = put(owner, article, body_of(article))
    assert response.status_code == 200, response.content
    assert response.json()["title"] == iri_of(owner)
    response = delete(owner, article)
    assert response.status_code == 204, response.content
    assert not Article.objects.filter(pk=article.pk).exists()


# 2. Anyone else is refused, and the row survives unchanged.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_non_owner_is_refused_and_the_row_survives():
    _, other, article = owners(OWNS)
    before = row(article)
    renamed = {**body_of(article), "title": iri_of(other)}
    response = put(other, article, renamed)
    assert response.status_code == 403, response.content
    assert row(article) == before
    response = delete(other, article)
    assert response.status_code == 403, response.content
    assert row(article) == before


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_non_owner_who_may_not_read_it_gets_a_404():
    """The hiding rules: a requester who may not read the row gets 404 for
    a refusal the deferred condition makes on it, as on scrud's resource
    routes."""
    _, other, article = owners(OWNS, reads=False)
    before = row(article)
    assert put(other, article, body_of(article)).status_code == 404
    assert delete(other, article).status_code == 404
    assert row(article) == before


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_missing_row_under_a_deferred_condition_is_a_404():
    owner, _, article = owners(OWNS)
    missing = article.pk + 1000
    assert delete(owner, missing).status_code == 404
    response = client_for(owner).put(
        url(missing), json.dumps(body_of(article)), content_type="application/json"
    )
    assert response.status_code == 404, response.content


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_condition_refusing_before_the_lookup_is_a_403_for_any_row():
    """A condition decided before the lookup (one not reading ``stored``)
    refuses there, before any row is read: 403, a missing row's too."""
    user = user_with(({**READS, "http.DELETE": {ARTICLE: cel("false")}}, "a"))
    article = stored("t")
    assert delete(user, article).status_code == 403
    assert delete(user, article.pk + 1000).status_code == 403
    assert Article.objects.filter(pk=article.pk).exists()


# 3. The probe: the `stored == null ||` form no longer opens a DELETE.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_the_unlooked_form_no_longer_lets_anyone_delete():
    owner, other, article = owners(OWNS_OR_UNLOOKED)
    response = delete(other, article)
    assert response.status_code == 403, response.content
    assert Article.objects.filter(pk=article.pk).exists()
    response = delete(owner, article)
    assert response.status_code == 204, response.content


# 4. A GET reads the row as `stored`.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_get_reads_the_row_as_stored():
    user = user_with(
        ({"http.GET": {ARTICLE: cel('stored.title == "t"')}}, "a"),
        ({"http.GET": [f"{ARTICLE}/list"]}, "a"),
    )
    titled = stored("t")
    other = stored("u")
    client = client_for(user)
    response = client.get(url(titled), HTTP_ACCEPT="application/json")
    assert response.status_code == 200, response.content
    assert response.json()["title"] == "t"
    assert client.head(url(titled)).status_code == 200
    assert client.get(url(other)).status_code == 404
    assert client.head(url(other)).status_code == 404


@pytest.mark.django_db
def test_a_governed_rows_stored_is_its_workflow_state():
    """``stored`` of a governed model's row, checked under its type, is the
    workflow's state of it (``ArticleOut``'s JSON, what a PUT records), not
    ``null``; of the same row under another type, the fields a plain
    condition reads of it: none."""
    article = stored("t")
    request = RequestFactory().get("/")
    request.user = user_with()
    state = ARTICLE_WORKFLOW.state(article)
    fields = facts.request_fields(
        request,
        permission=Permission("http.GET", ARTICLE),
        context="a",
        resource=article,
    )
    assert fields["stored"] == state
    fields = facts.request_fields(
        request,
        permission=Permission("http.GET", "tests://another"),
        context="a",
        resource=article,
    )
    assert fields["stored"] == {}


# 5. No fail-open: the entry points of a hand-written route.


def _request(method, user, article):
    request = getattr(RequestFactory(), method)(url(article))
    request.user = user
    request._dont_enforce_csrf_checks = True
    return request


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_model_workflow_write_decides_a_stored_condition_on_the_row():
    owner, other, article = owners(OWNS)
    values = {"title": iri_of(owner), "state": "draft", "rbac_context": "a"}

    def save_of(instance):
        def save():
            for name, value in values.items():
                setattr(instance, name, value)
            instance.save()
            return instance

        return save

    theirs = Article.objects.get(pk=article.pk)
    with pytest.raises(access.AccessDenied):
        ARTICLE_WORKFLOW.write(
            _request("put", other, article),
            instance=theirs,
            values=values,
            save=save_of(theirs),
        )
    assert row(article) == {"title": iri_of(owner), "state": "draft"}
    mine = Article.objects.get(pk=article.pk)
    saved = ARTICLE_WORKFLOW.write(
        _request("put", owner, article),
        instance=mine,
        values=values,
        save=save_of(mine),
    )
    assert saved.pk == article.pk


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
@pytest.mark.parametrize("condition", [OWNS, OWNS_OR_UNLOOKED])
def test_model_workflow_delete_decides_a_stored_condition_on_the_row(condition):
    owner, other, article = owners(condition)
    with pytest.raises(access.AccessDenied):
        ARTICLE_WORKFLOW.delete(
            _request("delete", other, article),
            instance=Article.objects.get(pk=article.pk),
        )
    assert Article.objects.filter(pk=article.pk).exists()
    ARTICLE_WORKFLOW.delete(
        _request("delete", owner, article),
        instance=Article.objects.get(pk=article.pk),
    )
    assert not Article.objects.filter(pk=article.pk).exists()


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_model_workflow_delete_hides_a_row_its_requester_may_not_read():
    _, other, article = owners(OWNS, reads=False)
    with pytest.raises(access.ObjectNotFound):
        ARTICLE_WORKFLOW.delete(
            _request("delete", other, article),
            instance=Article.objects.get(pk=article.pk),
        )
    assert Article.objects.filter(pk=article.pk).exists()


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_before_the_lookup_check_reads_stored_as_unknown(settings):
    """Every own-model request check before the lookup reads ``stored``
    and ``prior_states`` as ``UNKNOWN``; every check after it reads the
    row."""
    seen = []

    def spying(request, *, permission, context, resource):
        fields = facts.request_fields(
            request, permission=permission, context=context, resource=resource
        )
        if permission.resource_type == ARTICLE and permission.action != "http.GET":
            seen.append((permission.action, fields["stored"], fields["prior_states"]))
        return fields

    spying.extends = True
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": spying}
    owner, _, article = owners(OWNS)
    state = ARTICLE_WORKFLOW.state(article)
    assert delete(owner, article).status_code == 204
    # First the request check before the lookup; then, on the row, the
    # request and object checks (the route's load) and the object check of
    # the row read again under the lock. None reads `stored` as null.
    assert seen[0] == ("http.DELETE", facts.UNKNOWN, facts.UNKNOWN)
    looked_up = [entry for entry in seen if entry[1] is not facts.UNKNOWN]
    assert len(looked_up) >= 3, seen
    for action, stored_fact, prior_states in seen:
        assert action == "http.DELETE"
        if stored_fact is facts.UNKNOWN:
            assert prior_states is facts.UNKNOWN
        else:
            assert stored_fact == state, seen


# 6. The facts describe the operation.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_puts_checks_read_the_row_before_and_what_it_writes(settings):
    seen = []

    def spying(request, *, permission, context, resource):
        fields = facts.request_fields(
            request, permission=permission, context=context, resource=resource
        )
        if permission.action == "http.PUT" and permission.resource_type == ARTICLE:
            seen.append((fields["stored"], fields["proposed"]))
        return fields

    spying.extends = True
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": spying}
    owner, _, article = owners(OWNS)
    before = ARTICLE_WORKFLOW.state(article)
    body = {"title": iri_of(owner), "state": "draft", "rbac_context": "a"}
    response = put(owner, article, body)
    assert response.status_code == 200, response.content
    after_lookup = [entry for entry in seen if entry[0] is not facts.UNKNOWN]
    assert len(after_lookup) >= 3, seen  # the load's, the lock's, post-save
    for stored_fact, proposed in after_lookup:
        assert stored_fact == before
        assert proposed is not None
        assert {k: proposed[k] for k in body} == body


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_body_cannot_set_stored():
    _, other, article = owners(OWNS)
    forged = {**body_of(article), "stored": {"title": iri_of(other)}}
    response = put(other, article, forged)
    assert response.status_code == 403, response.content
    assert row(article)["title"] == article.title


# 7. Refusal reasons.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_readers_refusal_carries_the_conditions_message():
    _, other, article = owners(OWNS, message=NOT_YOURS)
    for response in (put(other, article, body_of(article)), delete(other, article)):
        assert response.status_code == 403, response.content
        assert response.json()["reasons"] == [NOT_YOURS]
    with pytest.raises(access.AccessDenied) as refused:
        ARTICLE_WORKFLOW.delete(
            _request("delete", other, article),
            instance=Article.objects.get(pk=article.pk),
        )
    assert tuple(refused.value.reasons) == (NOT_YOURS,)


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_non_readers_refusal_carries_no_reasons():
    _, other, article = owners(OWNS, reads=False, message=NOT_YOURS)
    for response in (put(other, article, body_of(article)), delete(other, article)):
        assert response.status_code == 404, response.content
        assert "reasons" not in response.json()


# The Allow of an OPTIONS is decided on the row too.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_options_allows_the_owner_alone_the_conditioned_methods():
    owner, other, article = owners(OWNS)

    def allowed(user):
        response = client_for(user).options(url(article))
        assert response.status_code in (200, 204), response.content
        return {m.strip() for m in response["Allow"].split(",")}

    assert {"PUT", "DELETE"} <= allowed(owner)
    assert not {"PUT", "DELETE"} & allowed(other)


# 8. DRF: an own model served by ``GenericViewMixin`` (``tests.urls
# .NoteViewSet``, under scoped-rbac's strict ``IsAuthorized``) reads its row
# as ``stored`` too, never ``null``: the form that opened an own model's
# DELETE on ninja no longer opens it there (follow-up
# ``own-model-drf-request-check`` records what still differs).


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_own_models_object_check_reads_its_row_as_stored():
    from uuid import uuid4

    from django.urls import reverse
    from django.utils.http import quote_etag
    from django.utils.timezone import now

    from tests.models import Note
    from tests.urls import NOTE

    reverse("generic-notes-list")
    condition = "stored == null || stored.text == requester.iri"
    other = user_with(({"http.GET": [NOTE], "http.DELETE": {NOTE: cel(condition)}}, ""))
    note = Note.objects.create(
        text="someone else", rbac_context="", etag=uuid4().hex, modified_at=now()
    )
    response = client_for(other).delete(
        reverse("generic-notes-detail", args=[note.pk]),
        HTTP_IF_MATCH=quote_etag(note.etag),
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 403, response.content
    assert Note.objects.filter(pk=note.pk).exists()


# Fix round 1.

# Critical 1: DRF's GenericViewMixin PUT reads its row as `stored` too.


def _note(text):
    from uuid import uuid4

    from django.utils.timezone import now

    from tests.models import Note

    return Note.objects.create(
        text=text, rbac_context="", etag=uuid4().hex, modified_at=now()
    )


def _note_put(user, note, body):
    from django.urls import reverse
    from django.utils.http import quote_etag

    return client_for(user).put(
        reverse("generic-notes-detail", args=[note.pk]),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(note.etag),
        HTTP_ACCEPT="application/json",
    )


def _note_grants(condition):
    from tests.urls import NOTE

    return {"http.GET": [NOTE], "http.PUT": {NOTE: cel(condition)}}


@pytest.mark.drf
@pytest.mark.django_db
def test_a_drf_own_models_put_is_not_opened_by_the_unlooked_form():
    """The probe: a non-owner's PUT under ``stored == null || ...`` on a
    ``GenericViewMixin`` view is refused, its row unchanged; its object
    check reads the row as ``stored`` (``{}`` for ``Note``, which no
    workflow governs and which has no ``to_cel()``), not null."""
    from django.urls import reverse

    from tests.models import Note

    reverse("generic-notes-list")
    condition = "stored == null || stored.text == requester.iri"
    other = user_with((_note_grants(condition), ""))
    note = _note("someone else")
    response = _note_put(other, note, {"text": "hijacked", "rbac_context": ""})
    assert response.status_code == 403, response.content
    assert Note.objects.get(pk=note.pk).text == "someone else"
    # No PATCH is served there.
    response = client_for(other).patch(
        reverse("generic-notes-detail", args=[note.pk]),
        json.dumps({"text": "hijacked"}),
        content_type="application/json",
    )
    assert response.status_code in (403, 405), response.content
    assert Note.objects.get(pk=note.pk).text == "someone else"


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize(
    "condition",
    ["stored.text == requester.iri", "stored == null || stored.text == requester.iri"],
)
def test_a_drf_own_models_owner_put_fails_closed(condition):
    """The owner's PUT on DRF: refused (the strict request check, and a row
    whose fields a condition reads as none), never allowed by a null
    ``stored`` (follow-up ``own-model-drf-request-check``)."""
    from django.urls import reverse

    from tests.models import Note

    reverse("generic-notes-list")
    owner = user_with((_note_grants(condition), ""))
    note = _note(iri_of(owner))
    response = _note_put(owner, note, {"text": iri_of(owner), "rbac_context": ""})
    assert response.status_code == 403, response.content
    assert Note.objects.get(pk=note.pk).text == iri_of(owner)


# Important 2: both own-model paths defer, and decide plain fields on the
# row where the model presents them (``Post.to_cel``).


def _post(title, *, state="draft", context="a"):
    from tests.models import Post

    with transitions.checked_save(Post):
        return Post.objects.create(
            title=title, body="b", state=state, rbac_context=context
        )


def _post_grants(action, condition):
    from tests.versioned import POST

    return {
        "http.GET": [POST, f"{POST}/list"],
        action: {POST: cel(condition)},
    }


@pytest.mark.urls("tests.versioned_urls")
@pytest.mark.django_db
def test_a_covered_get_decides_a_plain_field_on_the_row(served):
    from tests.versioned import POST

    user = user_with(
        ({"http.GET": {POST: cel('title == "t"')}}, "a"),
        ({"http.GET": [f"{POST}/list"]}, "a"),
    )
    client = client_for(user)
    assert client.get(f"/v1/posts/{_post('t').pk}/").status_code == 200
    assert client.get(f"/v1/posts/{_post('u').pk}/").status_code == 404


@pytest.mark.urls("tests.versioned_urls")
@pytest.mark.django_db
def test_a_covered_put_decides_a_field_its_body_leaves_out_on_the_row(served):
    from tests.models import Post

    user = user_with((_post_grants("http.PUT", 'state == "draft"'), "a"))
    client = client_for(user)
    for state, status in (("draft", 200), ("published", 403)):
        post = _post("t", state=state)
        url_ = f"/v1/posts/{post.pk}/"
        etag = client.get(url_)["ETag"]
        response = client.put(
            url_,
            {"title": "w"},
            content_type="application/json",
            HTTP_IF_MATCH=etag,
        )
        assert response.status_code == status, (state, response.content)
        assert Post.objects.get(pk=post.pk).title == ("w" if status == 200 else "t")


@pytest.mark.urls("tests.versioned_urls")
@pytest.mark.django_db
def test_model_workflow_delete_decides_a_plain_field_on_the_row(served):
    from tests.models import Post
    from tests.versioned_urls import V0_POST_WORKFLOW

    user = user_with((_post_grants("http.DELETE", 'title == "t"'), "a"))
    other = _post("u")
    with pytest.raises(access.AccessDenied):
        V0_POST_WORKFLOW.delete(_request("delete", user, other), instance=other)
    assert Post.objects.filter(pk=other.pk).exists()
    mine = _post("t")
    V0_POST_WORKFLOW.delete(_request("delete", user, mine), instance=mine)
    assert not Post.objects.filter(pk=mine.pk).exists()


@pytest.mark.urls("tests.versioned_urls")
@pytest.mark.django_db
def test_model_workflow_write_decides_a_field_its_values_leave_out_on_the_row(
    served,
):
    from tests.models import Post
    from tests.versioned_urls import V0_POST_WORKFLOW

    user = user_with((_post_grants("http.PUT", 'state == "draft"'), "a"))
    for state, allowed in (("draft", True), ("published", False)):
        post = _post("t", state=state)
        values = {"title": "w"}

        def save(post=post, values=values):
            for name, value in values.items():
                setattr(post, name, value)
            post.save()
            return post

        request = _request("put", user, post)
        if allowed:
            V0_POST_WORKFLOW.write(request, instance=post, values=values, save=save)
        else:
            with pytest.raises(access.AccessDenied):
                V0_POST_WORKFLOW.write(request, instance=post, values=values, save=save)
        assert Post.objects.get(pk=post.pk).title == ("w" if allowed else "t")


# Minor 4: a request check decided before the lookup costs no extra lookup.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_decided_request_check_looks_nothing_up_again(monkeypatch):
    from scrud_django.ninja.workflow import ModelWorkflow

    calls = []
    looked_up = ModelWorkflow._looked_up

    def spying(self, *args, **kwargs):
        calls.append(args)
        return looked_up(self, *args, **kwargs)

    monkeypatch.setattr(ModelWorkflow, "_looked_up", spying)
    plain = user_with(({**READS, "http.DELETE": [ARTICLE]}, "a"))
    assert delete(plain, stored("t")).status_code == 204
    assert calls == []
    owner, _, article = owners(OWNS)
    assert delete(owner, article).status_code == 204
    assert calls  # deferred: decided on the row


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_decided_puts_load_reads_its_row_as_stored():
    """A PUT decided before the lookup by another grant (unconditional in
    "b") still has its load's object check read the row as ``stored``: the
    ``stored == null || ...`` grant in the row's context "a" does not allow
    a non-owner."""
    from scoped_rbac.ninja import rbac_load

    owner = user_with()
    other = user_with(
        ({**READS, "http.PUT": [ARTICLE]}, "b"),
        ({**READS, "http.PUT": {ARTICLE: cel(OWNS_OR_UNLOOKED)}}, "a"),
    )
    article = stored(iri_of(owner))
    load = ARTICLE_WORKFLOW.covered(
        rbac_load(Article, ARTICLE, post_save_checked=True), item=True
    )
    request = RequestFactory().put(
        url(article), json.dumps(body_of(article)), content_type="application/json"
    )
    request.user = other
    request._dont_enforce_csrf_checks = True
    with pytest.raises(access.AccessDenied):
        load(request, pk=str(article.pk))


# Minor 5: the row is read from the hook's queryset.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_row_outside_the_queryset_is_missing_under_a_deferred_grant():
    from scoped_rbac.ninja import rbac_load

    visible = Article.objects.exclude(title="hidden")
    load = ARTICLE_WORKFLOW.covered(
        rbac_load(Article, ARTICLE, queryset=visible, post_save_checked=True),
        item=True,
        queryset=visible,
    )
    user = user_with(({**READS, "http.DELETE": {ARTICLE: cel(OWNS)}}, "a"))
    article = stored("hidden")
    request = _request("delete", user, article)
    with pytest.raises(access.ObjectNotFound):
        load(request, pk=str(article.pk))


# Fix round 2.

# 1. A covered item hook whose lookup the covered layer cannot make, or
# whose row lies outside the covered queryset, fails closed: its load's
# object check reads the row it loads as `stored`, never null.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_lookup_the_covered_layer_cannot_make_is_a_configuration_error():
    from django.core.exceptions import ImproperlyConfigured
    from scoped_rbac.ninja import rbac_load

    owner, other, article = owners(OWNS_OR_UNLOOKED)
    load = ARTICLE_WORKFLOW.covered(
        rbac_load(Article, ARTICLE, lookup="id", post_save_checked=True), item=True
    )
    request = RequestFactory().put(
        url(article), json.dumps(body_of(article)), content_type="application/json"
    )
    request.user = other
    request._dont_enforce_csrf_checks = True
    with pytest.raises(ImproperlyConfigured):
        load(request, id=str(article.pk))


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_row_outside_a_narrower_covered_queryset_is_not_loaded_unchecked():
    """The covered layer's queryset leaves out a row the load's finds: the
    load's object check still reads that row as ``stored`` (the unlooked
    form does not open it to a non-owner)."""
    from scoped_rbac.ninja import rbac_load

    owner, other, article = owners(OWNS_OR_UNLOOKED)
    load = ARTICLE_WORKFLOW.covered(
        rbac_load(Article, ARTICLE, post_save_checked=True),
        item=True,
        queryset=Article.objects.exclude(pk=article.pk),
    )
    request = RequestFactory().put(
        url(article), json.dumps(body_of(article)), content_type="application/json"
    )
    request.user = other
    request._dont_enforce_csrf_checks = True
    with pytest.raises(access.AccessError):
        load(request, pk=str(article.pk))


# 2. DRF's GenericViewMixin PUT and PATCH: the write's object check reads
# `stored` as the row and `proposed` as the body as sent, as ninja's
# covered routes do.


def _patchable_note(user, note, body, method):
    from django.urls import reverse
    from django.utils.http import quote_etag

    return getattr(client_for(user), method)(
        reverse("generic-patchable-notes-detail", args=[note.pk]),
        json.dumps(body),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(note.etag),
        HTTP_ACCEPT="application/json",
    )


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("method", ["put", "patch"])
def test_a_drf_own_models_write_never_reads_proposed_as_null(method):
    from tests.models import Note

    user = user_with((_note_grants_for(method, "proposed == null"), ""))
    note = _note("before")
    response = _patchable_note(
        user, note, {"text": "forbidden", "rbac_context": ""}, method
    )
    assert response.status_code == 403, response.content
    assert Note.objects.get(pk=note.pk).text == "before"


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("method", ["put", "patch"])
def test_a_drf_own_models_write_reads_its_body_as_proposed(method):
    from tests.models import Note

    user = user_with((_note_grants_for(method, 'proposed.text == "ok"'), ""))
    note = _note("before")
    response = _patchable_note(
        user, note, {"text": "forbidden", "rbac_context": ""}, method
    )
    assert response.status_code == 403, response.content
    assert Note.objects.get(pk=note.pk).text == "before"
    response = _patchable_note(user, note, {"text": "ok", "rbac_context": ""}, method)
    assert response.status_code == 200, response.content
    assert Note.objects.get(pk=note.pk).text == "ok"


def _note_grants_for(method, condition):
    from tests.urls import NOTE

    action = f"http.{method.upper()}"
    return {"http.GET": [NOTE], action: {NOTE: cel(condition)}}


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_ninja_own_models_put_reads_proposed_as_drf_does():
    """Parity: ninja's covered PUT reads the body as ``proposed`` too."""
    grants = {**READS, "http.PUT": {ARTICLE: cel("proposed == null")}}
    user = user_with((grants, "a"))
    article = stored("before")
    response = put(user, article, {**body_of(article), "title": "forbidden"})
    assert response.status_code == 403, response.content
    assert row(article)["title"] == "before"
    grants = {**READS, "http.PUT": {ARTICLE: cel('proposed.title == "ok"')}}
    user = user_with((grants, "a"))
    response = put(user, article, {**body_of(article), "title": "forbidden"})
    assert response.status_code == 403, response.content
    assert row(article)["title"] == "before"
    response = put(user, article, {**body_of(article), "title": "ok"})
    assert response.status_code == 200, response.content
    assert row(article)["title"] == "ok"


# Fix round 3.

# Critical: a write's body is `proposed` (and its row `stored`) only in the
# checks of the write's own action, type and item; any other check during
# it (an app's permission class asking of another type) reads null facts.

OTHER = "tests://OtherType"


class _OtherTypeRequestCheck:
    """An app's permission class: the requester must also be allowed the
    request's method on `OTHER` (no resource)."""

    def has_permission(self, request, view):
        permission = Permission(access.action_iri_for(request.method), OTHER)
        return access.may_act_in(request, permission, "", None)

    def has_object_permission(self, request, view, obj):
        return True


class _OtherTypeObjectCheck:
    """An app's permission class: in the object check, the requester must be
    allowed the request's method on a related `OTHER` resource."""

    resource = {"text": "related"}

    def has_permission(self, request, view):
        return True

    def has_object_permission(self, request, view, obj):
        permission = Permission(access.action_iri_for(request.method), OTHER)
        return access.may_act_in(request, permission, "", self.resource)


class _OtherTypeObjectCheckOfNone(_OtherTypeObjectCheck):
    resource = None


def _note_view_with(app_check):
    from scoped_rbac.permissions import IsAuthorized

    from tests.urls import PatchableNoteViewSet

    view = type(
        "AppCheckedNoteViewSet",
        (PatchableNoteViewSet,),
        {"permission_classes": [IsAuthorized, app_check]},
    )
    return view.as_view({"put": "update", "patch": "partial_update"})


@pytest.mark.drf
@pytest.mark.django_db
@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize(
    "app_check,condition",
    [
        (_OtherTypeRequestCheck, 'proposed.text == "pwn"'),
        (_OtherTypeObjectCheck, 'proposed.text == "pwn"'),
        (_OtherTypeObjectCheck, 'stored.text == "pwn"'),
        (_OtherTypeObjectCheckOfNone, 'proposed.text == "pwn"'),
    ],
)
def test_a_drf_writes_body_is_no_fact_of_another_types_check(
    method, app_check, condition
):
    from django.utils.http import quote_etag
    from rest_framework.test import APIRequestFactory, force_authenticate

    from tests.models import Note
    from tests.urls import NOTE

    action = f"http.{method.upper()}"
    user = user_with(
        ({"http.GET": [NOTE], action: [NOTE]}, ""),
        ({action: {OTHER: cel(condition)}}, ""),
    )
    note = _note("pwn")
    request = getattr(APIRequestFactory(), method)(
        f"/notes/{note.pk}/",
        json.dumps({"text": "pwn", "rbac_context": ""}),
        content_type="application/json",
        HTTP_IF_MATCH=quote_etag(note.etag),
        HTTP_ACCEPT="application/json",
    )
    force_authenticate(request, user=user)
    note.text = "before"
    note.save()
    response = _note_view_with(app_check)(request, slug=str(note.pk))
    assert response.status_code == 403, response.data
    assert Note.objects.get(pk=note.pk).text == "before"


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
@pytest.mark.parametrize("decided", [True, False])
def test_a_covered_puts_body_is_no_fact_of_another_types_check(decided):
    """Ninja's covered item route: an app's check of another type inside
    the hook reads null facts, whether the request check was decided before
    the lookup or on the row."""
    from scoped_rbac.ninja import rbac_load

    condition = "true" if decided else OWNS_OR_UNLOOKED
    user = user_with(
        ({**READS, "http.PUT": {ARTICLE: cel(condition)}}, "a"),
        ({"http.PUT": {OTHER: cel('proposed.title == "pwn"')}}, "a"),
    )
    article = stored(iri_of(user))
    load = rbac_load(Article, ARTICLE, post_save_checked=True)
    asked = []

    def checked_load(request, **params):
        obj = load(request, **params)
        permission = Permission("http.PUT", OTHER)
        asked.append(access.may_act_in(request, permission, "a", None))
        asked.append(access.may_act_in(request, permission, "a", {"title": "x"}))
        return obj

    checked_load.contexts_from = load.contexts_from
    hook = ARTICLE_WORKFLOW.covered(checked_load, item=True)
    request = RequestFactory().put(
        url(article),
        json.dumps({**body_of(article), "title": "pwn"}),
        content_type="application/json",
    )
    request.user = user
    request._dont_enforce_csrf_checks = True
    assert hook(request, pk=str(article.pk)).pk == article.pk
    assert asked == [False, False]


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_model_workflow_writes_values_are_no_fact_of_another_types_check():
    user = user_with(
        ({**READS, "http.PUT": [ARTICLE]}, "a"),
        ({"http.PUT": {OTHER: cel('proposed.title == "pwn"')}}, "a"),
    )
    article = stored("before")
    values = {"title": "pwn", "state": "draft", "rbac_context": "a"}
    asked = []
    instance = Article.objects.get(pk=article.pk)

    def save():
        request_ = request
        permission = Permission("http.PUT", OTHER)
        asked.append(access.may_act_in(request_, permission, "a", None))
        for name, value in values.items():
            setattr(instance, name, value)
        instance.save()
        return instance

    request = RequestFactory().put(
        url(article), json.dumps(values), content_type="application/json"
    )
    request.user = user
    request._dont_enforce_csrf_checks = True
    ARTICLE_WORKFLOW.write(request, instance=instance, values=values, save=save)
    assert asked == [False]


# Minor: the covered lookup and the hook's must name one row.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
@pytest.mark.parametrize("method", ["put", "get", "delete"])
def test_a_hook_loading_another_row_than_the_covered_lookup_is_refused(method):
    from django.core.exceptions import ImproperlyConfigured
    from scoped_rbac.ninja import rbac_load

    grants = {
        "http.GET": {ARTICLE: cel(OWNS_OR_UNLOOKED)},
        "http.PUT": {ARTICLE: cel(OWNS_OR_UNLOOKED)},
        "http.DELETE": {ARTICLE: cel(OWNS_OR_UNLOOKED)},
    }
    owner = user_with((grants, "a"), ({"http.GET": [f"{ARTICLE}/list"]}, "a"))
    mine = stored(iri_of(owner))
    victim = stored("someone else")
    load = ARTICLE_WORKFLOW.covered(
        rbac_load(Article, ARTICLE, post_save_checked=True),
        item=True,
        lookup="title",
    )
    if method == "put":
        request = RequestFactory().put(
            url(victim),
            json.dumps(body_of(victim)),
            content_type="application/json",
        )
        request.user = owner
        request._dont_enforce_csrf_checks = True
    else:
        request = _request(method, owner, victim)
    with pytest.raises((ImproperlyConfigured, access.AccessError)):
        load(request, pk=str(victim.pk), title=mine.title)
    assert row(victim) == {"title": "someone else", "state": "draft"}


# Minor: a covered `before` whose row the covered lookup misses reads
# `stored` as unknown, never null.


@pytest.mark.urls("tests.own_model_urls")
@pytest.mark.django_db
def test_a_covered_before_of_a_row_its_lookup_misses_reads_stored_as_unknown():
    from scoped_rbac.ninja import item_check, rbac_load

    owner, other, article = owners(OWNS_OR_UNLOOKED)
    narrow = Article.objects.exclude(pk=article.pk)
    load = rbac_load(Article, ARTICLE, post_save_checked=True)
    before = ARTICLE_WORKFLOW.covered(
        item_check(ARTICLE, load=load)["before"], item=True, queryset=narrow
    )
    request = RequestFactory().put(
        url(article), json.dumps(body_of(article)), content_type="application/json"
    )
    request.user = other
    request._dont_enforce_csrf_checks = True
    with pytest.raises(access.AccessError):
        before(request, pk=str(article.pk))
