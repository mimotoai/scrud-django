"""The object check of a PUT asked of a resource's stored content, three
valued (#61, spec ``2026-12-08-may-act-and-my-work-design``, "The object
check on the stored row").

`authz.decision_in_contexts` is scoped-rbac's ``access.may_act_on`` with
each context reading the object as it is there, answering the `Decision`
rather than a ``bool``; `authz.may_act_in_context`, the one path every
object check's grants take, is whether it allows.
`resources.stored_write_decision` answers what a PUT's object check would on
the stored content: the type's hooks, then the grants."""

from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest
from scoped_rbac import access, iris
from scoped_rbac.policy import Decision, Permission

from scrud_django.core import authz, facts
from scrud_django.core.authz import decision_in_contexts, may_act_in_context
from scrud_django.core.resources import check_object, stored_write_decision
from scrud_django.core.types import (
    TypeOptions,
    register_type_options,
    requirement_for,
)
from scrud_django.core.workflow import authorizing_write
from scrud_django.models import Resource, ResourceType

from .factories import UserFactory
from .fixtures import user_with

TODO = "tests://ToDo"
PUT = Permission("http.PUT", TODO)

# The grants of the drift pin: unconditional, a plain-field CEL condition, a
# CEL condition on ``stored``, and none.
GRID = {
    "unconditional": {"http.PUT": [TODO]},
    "owner": {"http.PUT": {TODO: {"condition": "owner == requester.iri"}}},
    "stored": {"http.PUT": {TODO: {"condition": "stored.x == 1"}}},
    "none": {},
}


def put_request(user):
    """A PUT carrying `user`, as the asking path builds one."""
    request = HttpRequest()
    request.method = "PUT"
    request.user = user
    return request


def iri_of(user):
    return iris.user_iri(put_request(user), user)


def holding(grant, context="org"):
    """A user holding `grant` in `context` (none for an empty grant)."""
    return user_with((grant, context)) if grant else UserFactory()


@pytest.mark.django_db
@pytest.mark.parametrize("grant", list(GRID))
@pytest.mark.parametrize("owned", ["mine", "theirs", "missing"])
@pytest.mark.parametrize("contexts", [["org"], ["other", "org"], ["other"], []])
def test_may_act_in_context_matches_scoped_rbac(grant, owned, contexts):
    """The drift pin: on content stored in the context it is read in (so the
    content reads the same in each), `may_act_in_context` is
    ``access.may_act_on``; an upstream change to ``may_act_in`` shows here."""
    user = holding(GRID[grant])
    content = {"rbac_context": "org", "x": 1}
    if owned != "missing":
        content["owner"] = iri_of(user) if owned == "mine" else "urn:someone-else"
    request = put_request(user)
    ours = may_act_in_context(request, PUT, content, contexts)
    assert ours == access.may_act_on(request, PUT, content, contexts)
    if grant == "unconditional" and "org" in contexts:
        assert ours is True  # the grid reaches both answers


@pytest.mark.django_db
def test_decision_in_contexts_is_three_valued():
    user = holding(GRID["owner"])
    request = put_request(user)

    def decision(**content):
        return decision_in_contexts(
            request, PUT, {"rbac_context": "org", **content}, ["org"]
        )

    assert decision() is Decision.UNDETERMINED
    assert decision(owner=iri_of(user)) is Decision.ALLOWED
    assert decision(owner="urn:someone-else") is Decision.DENIED


@pytest.mark.django_db
def test_decision_in_contexts_any_context_allows():
    request = put_request(holding(GRID["unconditional"], "b"))
    content = {"rbac_context": ["a", "b"]}
    assert decision_in_contexts(request, PUT, content, ["a", "b"]) is Decision.ALLOWED
    assert decision_in_contexts(request, PUT, content, ["a"]) is Decision.DENIED


@pytest.mark.django_db
def test_decision_in_contexts_undetermined_only_when_none_allows():
    """An undetermined context does not hide another's allowing, and is
    kept over another's refusal."""
    user = user_with(
        (GRID["owner"], "a"),
        ({"http.PUT": {TODO: {"condition": "false"}}}, "b"),
        (GRID["unconditional"], "c"),
    )
    request = put_request(user)
    content = {"rbac_context": ["a", "b", "c"]}
    assert decision_in_contexts(request, PUT, content, ["a", "b"]) is (
        Decision.UNDETERMINED
    )
    assert decision_in_contexts(request, PUT, content, ["b", "a"]) is (
        Decision.UNDETERMINED
    )
    assert decision_in_contexts(request, PUT, content, ["a", "c"]) is Decision.ALLOWED


@pytest.mark.django_db
def test_decision_in_contexts_leaves_out_reserved_contexts():
    request = put_request(holding(GRID["unconditional"], "org"))
    content = {"rbac_context": "org"}
    assert decision_in_contexts(request, PUT, content, ["*"]) is Decision.DENIED


@pytest.fixture
def hooked_type(db):
    """A type of a fresh IRI and slug registered with the given hooks; its
    hooks are registered empty again afterwards."""
    registered = []

    def register(**hooks):
        suffix = uuid4().hex
        resource_type = ResourceType(
            type_uri=f"tests://Checked-{suffix}", slug=f"checked-{suffix}"
        )
        register_type_options(
            resource_type.type_uri, TypeOptions(**hooks), slug=resource_type.slug
        )
        registered.append(resource_type)
        return resource_type

    yield register
    for resource_type in registered:
        register_type_options(
            resource_type.type_uri, TypeOptions(), slug=resource_type.slug
        )


def writer_of(resource_type, *contexts, **flags):
    """A user who may PUT `resource_type` unconditionally in each of
    `contexts`."""
    grant = {"http.PUT": [resource_type.type_uri]}
    user = user_with(*((grant, context) for context in contexts))
    for name, value in flags.items():
        setattr(user, name, value)
    return user


def refuse(request, resource_type, body, context):
    return False


@pytest.mark.django_db
def test_stored_write_decision_refused_by_a_checks_hook(hooked_type):
    resource_type = hooked_type(checks=(refuse,))
    superuser = writer_of(resource_type, "org", is_superuser=True)
    content = {"rbac_context": "org"}
    decision = stored_write_decision(put_request(superuser), resource_type, content)
    assert decision is Decision.DENIED


@pytest.mark.django_db
def test_stored_write_decision_refused_by_object_checks(hooked_type):
    resource_type = hooked_type(
        object_checks=(lambda request, t, obj: obj.get("open") is True,)
    )
    request = put_request(writer_of(resource_type, "org"))
    closed = {"rbac_context": "org", "open": False}
    opened = {"rbac_context": "org", "open": True}
    assert stored_write_decision(request, resource_type, closed) is Decision.DENIED
    assert stored_write_decision(request, resource_type, opened) is Decision.ALLOWED


@pytest.mark.django_db
@pytest.mark.parametrize("refusal", ["PermissionDenied", "Http404"])
def test_stored_write_decision_refused_by_a_raising_hook(hooked_type, refusal):
    """A hook raising a refusal (`requirements.REFUSALS`) refuses."""
    raised = {"PermissionDenied": PermissionDenied, "Http404": Http404}[refusal]

    def raising(request, resource_type, obj):
        raise raised()

    resource_type = hooked_type(object_checks=(raising,))
    request = put_request(writer_of(resource_type, "org"))
    content = {"rbac_context": "org"}
    assert stored_write_decision(request, resource_type, content) is Decision.DENIED


@pytest.mark.django_db
def test_stored_write_decision_asks_the_checks_in_each_stored_context(hooked_type):
    """A PUT acts where the resource is stored: a check refusing one of its
    contexts refuses, though another context's grants allow."""

    def refuse_b(request, resource_type, body, context):
        return context != "b"

    resource_type = hooked_type(checks=(refuse_b,))
    request = put_request(writer_of(resource_type, "a"))
    assert (
        stored_write_decision(request, resource_type, {"rbac_context": "a"})
        is Decision.ALLOWED
    )
    assert (
        stored_write_decision(request, resource_type, {"rbac_context": ["a", "b"]})
        is Decision.DENIED
    )


@pytest.mark.django_db
def test_stored_write_decision_asks_the_grants_three_valued(hooked_type):
    resource_type = hooked_type()  # no hooks: the grants alone
    condition = {"condition": "owner == requester.iri"}
    user = user_with(({"http.PUT": {resource_type.type_uri: condition}}, "org"))
    request = put_request(user)

    def decision(**content):
        return stored_write_decision(
            request, resource_type, {"rbac_context": "org", **content}
        )

    assert decision() is Decision.UNDETERMINED
    assert decision(owner=iri_of(user)) is Decision.ALLOWED
    assert decision(owner="urn:someone-else") is Decision.DENIED


@pytest.mark.django_db
def test_stored_write_decision_no_context_is_superuser_only(hooked_type):
    resource_type = hooked_type()
    content = {"rbac_context": []}  # names no context
    writer = writer_of(resource_type, "org")
    superuser = writer_of(resource_type, is_superuser=True)
    assert (
        stored_write_decision(put_request(writer), resource_type, content)
        is Decision.DENIED
    )
    assert (
        stored_write_decision(put_request(superuser), resource_type, content)
        is Decision.ALLOWED
    )


# The parity grid: what the route's object check of a PUT decides on the
# stored row, and what `stored_write_decision` decides, agree.
PARITY_GRANTS = {
    "unconditional": lambda iri: [iri],
    "none": None,
    "owner": lambda iri: {iri: {"condition": "owner == requester.iri"}},
    "stored": lambda iri: {iri: {"condition": "stored.owner == requester.iri"}},
    "workflow": lambda iri: {
        iri: {
            "condition": {
                "operator": "scrud_workflow",
                "authorized_transitions": ["submit"],
            }
        }
    },
}

PARITY_HOOKS = {
    "none": {},
    # Refuses a write of a resource stored in "other".
    "checks": {"checks": (lambda request, t, body, context: context != "other",)},
    # Refuses a resource with no owner.
    "object_checks": {"object_checks": (lambda request, t, obj: "owner" in obj,)},
}


def route_allows(user, resource_type, content) -> bool:
    """Whether the route's object check of a PUT (`check_object`, under the
    write's marks, as `update` runs it) passes on the stored row `content`,
    with the facts a PUT of it records before its object check (`stored`
    the row; its body is not read by the grid's conditions)."""
    request = put_request(user)
    row = Resource(pk=7, content=content)
    with facts.write_scope(request):
        facts.record_write(
            request, stored=content, type_iris=[resource_type.type_uri], pk=7
        )
        try:
            check_object(
                request,
                resource_type,
                row,
                requirement_for(resource_type),
                covered=True,
            )
        except (access.AccessDenied, Http404, PermissionDenied):
            return False
    return True


def asked_under_the_routes_marks(user, resource_type, content) -> Decision:
    """`stored_write_decision` under the very marks and record the route's
    object check reads (`route_allows`)."""
    request = put_request(user)
    with facts.write_scope(request):
        facts.record_write(
            request, stored=content, type_iris=[resource_type.type_uri], pk=7
        )
        with authorizing_write(request, covered=True):
            return stored_write_decision(request, resource_type, content)


def asked_as_a_move(user, resource_type, content) -> Decision:
    """`stored_write_decision` under the marks the asking path sets (Task 3):
    the write's checks (``scrud_workflow`` allowing, as the workflow check
    decides the move) and `facts.asking_move` (``stored`` the row, as the
    route records it; ``proposed`` unknown, which the grid does not read)."""
    request = put_request(user)
    with (
        authz._checking_write(),
        facts.asking_move(
            request, stored=content, type_iri=resource_type.type_uri, pk=7
        ),
    ):
        return stored_write_decision(request, resource_type, content)


@pytest.mark.django_db
@pytest.mark.parametrize("asked", [asked_under_the_routes_marks, asked_as_a_move])
@pytest.mark.parametrize("hooks", list(PARITY_HOOKS))
@pytest.mark.parametrize("contexts", [["org"], ["org", "other"]])
@pytest.mark.parametrize("owned", ["requester", "other", "absent"])
@pytest.mark.parametrize("grant", list(PARITY_GRANTS))
def test_stored_write_decision_agrees_with_the_routes_object_check(
    hooked_type, grant, owned, contexts, hooks, asked
):
    """`stored_write_decision` allows exactly when the route's object check
    of a PUT of the stored row passes; the route and it share one grants
    decision per context (`authz.decision_in_context`)."""
    resource_type = hooked_type(**PARITY_HOOKS[hooks])
    granted = PARITY_GRANTS[grant]
    if granted is None:
        user = UserFactory()
    else:
        user = user_with(({"http.PUT": granted(resource_type.type_uri)}, "org"))
    content = {"rbac_context": contexts[0] if len(contexts) == 1 else contexts}
    if owned != "absent":
        content["owner"] = iri_of(user) if owned == "requester" else "urn:other"
    route = route_allows(user, resource_type, content)
    asked_decision = asked(user, resource_type, content)
    assert (asked_decision is Decision.ALLOWED) is route
    if grant == "unconditional" and hooks == "none" and contexts == ["org"]:
        assert route is True  # the grid reaches both answers
    if grant == "none":
        assert route is False
