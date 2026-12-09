"""Asking which workflow moves a user may make on a resource (#61, spec
``2026-12-08-may-act-and-my-work-design``, "The facts seen while asking" and
"``scrud_workflow`` in the asking path").

`facts.asking_move` gives the checks of a PUT on the resource's type and
item the stored content as ``stored`` and ``proposed`` `facts.UNKNOWN`;
`authz.answering_undetermined` makes a ``scrud_workflow`` ``when`` that
cannot be evaluated (it reads ``proposed``) undetermined rather than a
refusal, and changes nothing else."""

import pytest
from django.http import HttpRequest
from scoped_rbac import access, iris
from scoped_rbac.policy import Decision, Permission

from scrud_django.core import authz, facts
from scrud_django.models import Resource

from .factories import UserFactory
from .fixtures import user_with

TODO = "tests://ToDo"
OTHER_TYPE = "tests://Other"
PUT = Permission("http.PUT", TODO)
STORED = {"rbac_context": "org", "step": 1, "a": "x"}


def scrud_workflow(transitions, **extra):
    return {
        "condition": {
            "operator": "scrud_workflow",
            "authorized_transitions": transitions,
            **extra,
        }
    }


def asking_request(user):
    """A minimal request carrying `user`, as the asking path builds one."""
    request = HttpRequest()
    request.user = user
    return request


def submitter(when):
    """A user who may ``submit`` a to-do in "org" when `when` is true."""
    return user_with(
        ({"http.PUT": {TODO: scrud_workflow(["submit"], when=when)}}, "org")
    )


def ask(user, *, transition="submit", stored=STORED, undetermined=True):
    """The decision of `user`'s policy on the PUT making `transition` on the
    to-do `stored` (pk 7) in "org", as the asking path asks it: under the
    transition, the workflow question, the asking mark and, when
    `undetermined`, `authz.answering_undetermined`."""
    request = asking_request(user)
    with (
        authz._checking_transition(transition),
        authz.asking_workflow(request, PUT, "org"),
        facts.asking_move(request, stored=stored, type_iri=TODO, pk=7),
    ):
        resource = authz.condition_resource({}, "org", every=True)
        policy = access.policy_for(request)
        if not undetermined:
            return policy.evaluate(PUT, "org", resource)
        with authz.answering_undetermined():
            return policy.evaluate(PUT, "org", resource)


def fields_of(request, permission, resource):
    return facts.request_fields(
        request, permission=permission, context="org", resource=resource
    )


@pytest.mark.django_db
def test_asking_move_gives_stored_and_unknown_proposed():
    """``prior_states`` are the stored content's states in the to-do's
    workflow policy (the settings default for ToDo): computed, as for any
    check, for a requester whose policy mentions them."""
    reader = user_with(
        ({"http.PUT": {TODO: {"condition": '"done" in prior_states'}}}, "org")
    )
    request = asking_request(reader)
    stored = dict(STORED, status="done", priority="high", assignee="http://x.example/a")
    item = Resource(pk=7, content=dict(stored))
    with facts.asking_move(request, stored=stored, type_iri=TODO, pk=7):
        fields = fields_of(request, PUT, item)
    assert fields["stored"]["step"] == 1
    assert fields["stored"]["rbac_context"] == "org"
    assert fields["proposed"] is facts.UNKNOWN
    assert fields["action"] == "http.PUT"
    assert fields["prior_states"] == ["done"]


@pytest.mark.django_db
def test_asking_move_snapshots_stored():
    """Changing the content given after the mark is set changes nothing the
    checks read."""
    request = asking_request(UserFactory())
    stored = {"rbac_context": "org", "step": 1}
    with facts.asking_move(request, stored=stored, type_iri=TODO, pk=7):
        stored["step"] = 2
        fields = fields_of(request, PUT, {})
    assert fields["stored"]["step"] == 1


@pytest.mark.django_db
def test_asking_move_is_positively_scoped():
    """Only a check of ``http.PUT`` on the move's type and item reads its
    facts: another type's or another item's reads null, and a GET reads
    its resource."""
    request = asking_request(UserFactory())
    other_item = Resource(pk=8, content=dict(STORED))
    read = {"rbac_context": "org", "title": "read"}
    with facts.asking_move(request, stored=STORED, type_iri=TODO, pk=7):
        other_type = fields_of(request, Permission("http.PUT", OTHER_TYPE), {})
        other_pk = fields_of(request, PUT, other_item)
        get = fields_of(request, Permission("http.GET", TODO), read)
    assert other_type["stored"] is None and other_type["proposed"] is None
    assert other_pk["stored"] is None and other_pk["proposed"] is None
    assert get["stored"] == read and get["proposed"] is None


@pytest.mark.django_db
def test_when_reading_proposed_is_undetermined_under_the_flag():
    user = submitter("!changed(stored, proposed, ['a'])")
    assert ask(user) is Decision.UNDETERMINED


@pytest.mark.django_db
def test_when_reading_a_missing_field_is_undetermined_under_the_flag():
    """A plain body field, which the asking path does not know, is missing:
    an evaluation error, so undetermined."""
    user = submitter('title == "x"')
    assert ask(user) is Decision.UNDETERMINED
    assert ask(user, undetermined=False) is Decision.DENIED


@pytest.mark.django_db
def test_when_reading_proposed_denies_without_the_flag():
    user = submitter("!changed(stored, proposed, ['a'])")
    assert ask(user, undetermined=False) is Decision.DENIED


@pytest.mark.django_db
def test_when_reading_stored_decides_under_the_flag():
    owner = submitter("stored.owner == requester.iri")
    other = submitter("stored.owner == requester.iri")
    stored = dict(STORED, owner=iris.user_iri(asking_request(owner), owner))
    assert ask(owner, stored=stored) is Decision.ALLOWED
    assert ask(other, stored=stored) is Decision.DENIED


@pytest.mark.django_db
def test_without_when_a_listed_move_allows_under_the_flag():
    user = user_with(({"http.PUT": {TODO: scrud_workflow(["submit"])}}, "org"))
    assert ask(user) is Decision.ALLOWED


@pytest.fixture
def fresh_malformed_log():
    authz._MALFORMED_REPORTED.clear()
    yield
    authz._MALFORMED_REPORTED.clear()


@pytest.mark.django_db
def test_malformed_when_still_denies_under_the_flag(fresh_malformed_log, caplog):
    user = submitter("(((")
    with caplog.at_level("ERROR", logger="scrud_django.permissions"):
        assert ask(user) is Decision.DENIED
        assert ask(user) is Decision.DENIED
    malformed = [
        r
        for r in caplog.records
        if r.name == "scrud_django.permissions"
        and r.levelname == "ERROR"
        and "when" in r.getMessage()
    ]
    assert len(malformed) == 1, caplog.records


@pytest.mark.django_db
def test_malformed_transitions_still_deny_under_the_flag(fresh_malformed_log):
    user = user_with(({"http.PUT": {TODO: scrud_workflow("submit")}}, "org"))
    assert ask(user) is Decision.DENIED


@pytest.mark.django_db
def test_non_bool_when_denies_under_the_flag():
    user = submitter("'yes'")
    assert ask(user) is Decision.DENIED


@pytest.mark.django_db
def test_unlisted_transition_denies_under_the_flag():
    user = submitter("!changed(stored, proposed, ['a'])")
    assert ask(user, transition="approve") is Decision.DENIED


@pytest.mark.django_db
def test_no_question_in_force_denies_under_the_flag():
    """Without the workflow question (`authz.asking_workflow`) ``when`` is
    not evaluated: the operator denies, not undetermined."""
    user = submitter("!changed(stored, proposed, ['a'])")
    request = asking_request(user)
    with (
        authz._checking_transition("submit"),
        facts.asking_move(request, stored=STORED, type_iri=TODO, pk=7),
        authz.answering_undetermined(),
    ):
        decision = access.policy_for(request).evaluate(
            PUT, "org", authz.condition_resource({}, "org", every=True)
        )
    assert decision is Decision.DENIED


def raising_hook(request, **kwargs):
    raise RuntimeError("the hook failed")


def listing_hook(request, **kwargs):
    return [("requester", None)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hook, logger",
    [
        (raising_hook, "scoped_rbac.access"),
        (listing_hook, "scoped_rbac.access"),
        ("tests.test_moves_asking.no_such_hook", "scrud_django.permissions"),
    ],
)
def test_a_failing_hook_depends_under_the_flag(settings, caplog, hook, logger):
    """A hook that raises, answers something other than a mapping, or cannot
    be resolved makes ``when`` undetermined while asking, not a refusal: the
    asking request carries no session, headers or auth, so a hook reading
    them may fail where the live write would succeed, and a wrong no is
    worse than a depends. Without the flag it denies, as on the route. It is
    logged at ERROR, as `authz._when_result` says: by scoped-rbac where it
    computes the fields, by scrud where the hook cannot be resolved. The
    ``when`` reads no unknown fact: it is ``true`` with a working hook."""
    user = submitter("true")
    assert ask(user) is Decision.ALLOWED
    settings.SCOPED_RBAC = {**settings.SCOPED_RBAC, "REQUEST_FIELDS": hook}
    with caplog.at_level("ERROR"):
        assert ask(user) is Decision.UNDETERMINED
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert [r.name for r in errors] == [logger], caplog.records
    assert ask(user, undetermined=False) is Decision.DENIED


def test_answering_undetermined_is_reset():
    """The flag holds only inside its block, however the block ends."""
    assert authz._answering_undetermined.get() is False
    with pytest.raises(RuntimeError), authz.answering_undetermined():
        assert authz._answering_undetermined.get() is True
        raise RuntimeError
    assert authz._answering_undetermined.get() is False
