"""scrud-django re-implements five upstream functions: DRF's
``GenericAPIView.get_object`` (as ``ResourceViewMixin.get_object``),
scoped-rbac's private ``access._filter_per_object`` (as
``filters.filter_readable_resources_per_object`` for a permission whose
``contexts_for`` is overridden and ``core.lists.filter_readable_resources``
otherwise) and its
``AccessControlledAPIView.is_readable`` (as
``core.requirements.readable_by_grants``, which ``filters.readable_by_grants``
wraps for a DRF view),
to give object checks a resource's content (a ``dict``) as it is in each
context, and DRF's ``GenericAPIView.filter_queryset``
(as ``ListValidatorsMixin.filter_queryset``, which narrows a list by the
object check right after the RBAC filter), and scoped-rbac's
``IsAuthorized.has_permission`` (as the deferring branch of
``drf.permissions.ItemRequestDefers.has_permission``, which passes an item
route's undetermined decision; follow-up ``item-write-deferral-hook``). It
also relies on upstream
internals: the ``error`` / ``error_body_func`` attributes of scrudful's
``ScrudfulViewFunc`` (``gate_uniform_errors``) and its ``_early_response``
(``ListValidatorsMixin.list_precondition_response``), and scoped-rbac's
private ``rest._problem_for`` (``scrud_django.drf.auth.AuthenticatorError``,
the problem of an error a DRF authenticator raises on ninja), and
scoped-rbac's private ``access._recorded`` (``core.refusals.record_kept``,
which saves a request's record of reasons as held, deferred reasons not
computed, and restores it; follow-up ``refusal-record-accessor``), and
scoped-rbac's ``conf.DEFAULTS``, the mapping a hook setting falls back to,
which ``scrud_django.apps.install_request_fields_default`` writes to make
scrud's hook the default ``REQUEST_FIELDS`` (follow-up
``request-fields-default-hook``), and cel-expr-python answering an
evaluation error as a result of type ``ERROR``, not a raise
(``core.authz._when_result``), and scoped-rbac's ``access.policy_for``
building the policy of a user who is not a superuser from their grants and
the settings and staff defaults, so that a copy of a superuser with
``is_superuser`` false gets their grants alone (``core.moves``'
``grants_only``). These
tests fail when
upstream drifts from what
was re-implemented or relied on: the names the upstream code uses are
pinned, and the re-implementations must give upstream's results where
upstream's behaviour is the one wanted.

When one fails after an upgrade, read the upstream change, port it into the
re-implementation if it applies, and update the pin."""

import copy
import types
from uuid import uuid4

import pytest
from django.conf import settings
from django.http import Http404, HttpRequest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import lazystr
from rest_framework.generics import GenericAPIView
from rest_framework.test import APIRequestFactory, force_authenticate
from scoped_rbac import access
from scoped_rbac.models import Role, RoleAssignment
from scoped_rbac.permissions import policy_for
from scoped_rbac.policy import Permission

from scrud_django.drf.filters import filter_readable_resources_per_object
from scrud_django.drf.mixins import ResourceViewMixin
from scrud_django.drf.views import ResourceViewSet
from scrud_django.models import Resource
from scrud_django.registration import ResourceRegistration, get_resource_type_for

from .factories import UserFactory
from .rbac_defaults import TYPE_URI_LIST_PARTNER_PROFILES, TYPE_URI_PARTNER_PROFILES

PP = TYPE_URI_PARTNER_PROFILES
PP_LIST = TYPE_URI_LIST_PARTNER_PROFILES


def code_names(function):
    """The names the code of `function` (and the functions nested in it)
    uses, as a sorted tuple without repeats: the order the compiler records
    them in differs between Python versions."""
    names = []

    def walk(code):
        names.extend(code.co_names)
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                walk(const)

    walk(function.__code__)
    return tuple(sorted(set(names)))


def test_drfs_get_object_is_what_resource_view_mixin_re_implements():
    assert code_names(GenericAPIView.get_object) == (
        "__class__",
        "__name__",
        "check_object_permissions",
        "filter_queryset",
        "get_object_or_404",
        "get_queryset",
        "kwargs",
        "lookup_field",
        "lookup_url_kwarg",
        "request",
    )


def test_is_authorizeds_request_check_is_what_item_request_defers_re_implements():
    # ItemRequestDefers.has_permission copies it for an item route's GET,
    # HEAD, PUT, PATCH and DELETE, with list_request=True.
    from scoped_rbac.permissions import IsAuthorized

    assert code_names(IsAuthorized.has_permission) == (
        "AccessDenied",
        "AccessError",
        "SOME_CONTEXT",
        "__name__",
        "_defers_to_object_checks",
        "_deny_unconfigured",
        "access",
        "authorize_request",
        "call_contexts_from",
        "checks_allow",
        "contexts_body",
        "contexts_from",
        "data",
        "drf_error",
        "getattr",
        "hasattr",
        "method",
        "reasons",
        "record_reasons",
        "request_contexts",
        "type",
        "view_permission",
    )


def test_drfs_filter_queryset_is_what_list_validators_mixin_re_implements():
    # ListValidatorsMixin.filter_queryset runs each filter backend itself, to
    # narrow a list by the object check right after the RBAC filter.
    assert code_names(GenericAPIView.filter_queryset) == (
        "filter_backends",
        "filter_queryset",
        "list",
        "request",
    )


def test_scoped_rbacs_per_object_filter_is_what_scrud_re_implements():
    assert code_names(access._filter_per_object) == (
        "AnyOf",
        "ConditionalListTooLarge",
        "_CANDIDATE_CHUNK_SIZE",
        "all",
        "any",
        "append",
        "cel_resource",
        "conditional",
        "conditional_anywhere",
        "conditional_list_max_rows",
        "context_name",
        "enumerate",
        "filter",
        "isinstance",
        "iterator",
        "list",
        "map",
        "options",
        "outright",
        "pk",
        "should_allow",
        "tuple",
        "unrestricted",
        "usable_contexts",
    )


def test_scoped_rbacs_is_readable_is_what_scrud_re_implements():
    # scrud_django.core.requirements.readable_by_grants, which reads each
    # context with the object as it is in it (may_act_in_context).
    from scoped_rbac.rest import AccessControlledAPIView

    assert code_names(AccessControlledAPIView.is_readable) == (
        "AnyOf",
        "_rbac_permissions",
        "access",
        "all",
        "any",
        "contexts_for",
        "isinstance",
        "map",
        "may_read",
        "options",
        "rbac_requirement",
        "resource_type_iri_for",
    )


def test_scoped_rbacs_custom_contexts_for_reads_the_permissions_class():
    # scrud_django.drf.permissions.reading_content gives a permission that keeps
    # scoped-rbac's contexts_for an instance-level one: lists stay on their
    # SQL path only while custom_contexts_for judges a permission by its
    # class, not by the bound method.
    from scoped_rbac.permissions import IsAuthorized, custom_contexts_for

    from scrud_django.drf.permissions import reading_content

    assert code_names(custom_contexts_for) == (
        "IsAuthorized",
        "access",
        "contexts_for",
        "getattr",
        "object_contexts",
        "type",
    )
    (permission,) = reading_content([IsAuthorized()])
    assert "contexts_for" in vars(permission)
    assert custom_contexts_for(permission) is None


@pytest.mark.django_db
def test_a_scrud_view_reading_the_content_lists_by_its_default_contexts():
    from scrud_django.drf.permissions import checks_read_content

    reverse("partner-profiles-list")
    view = ResourceViewSet(resource_type_name="partner-profiles")
    view.action_map = {"get": "list"}
    request = APIRequestFactory().get("/")
    force_authenticate(request, user=user_with())
    view.request = view.initialize_request(request)
    view.args, view.kwargs, view.format_kwarg = (), {}, None
    with checks_read_content(view):
        assert view.rbac_list_contexts_for() is None
    assert "get_permissions" not in vars(view)


def user_with(*grants, **flags):
    user = UserFactory(**flags)
    for definition, context in grants:
        role = Role(definition=definition, etag=uuid4().hex, modified_at=timezone.now())
        role.save()
        RoleAssignment(
            user=user,
            role=role,
            rbac_context=context,
            etag=uuid4().hex,
            modified_at=timezone.now(),
        ).save()
    return user


def request_of(user):
    request = APIRequestFactory().get("/")
    request.user = user
    return request


def team_of(obj):
    """A ``contexts_for`` that reads a resource's ``team``: scoped-rbac gives
    it the `Resource`, scrud-django's object checks its content (a
    ``dict``)."""
    content = obj if isinstance(obj, dict) else obj.content
    return [content.get("team", "")]


def lazy_team_of(obj):
    """`team_of` as lazy strings: since scoped-rbac 0.11.2 a context that is
    not a ``str`` names no context (``access.context_name``), so only a grant
    in every context reaches it, never one in the context its text spells."""
    return [lazystr(team) for team in team_of(obj)]


@pytest.mark.django_db
@pytest.mark.parametrize("contexts_for", [team_of, lazy_team_of])
def test_the_per_object_list_filter_agrees_with_scoped_rbacs(contexts_for):
    # Upstream also lists a resource stored in a reserved context, whose
    # detail route is a 404; scrud's does not. Those are left out here.
    reverse("partner-profiles-list")
    for n, team in enumerate(["red", "red", "blue", "blue", "green", "", "*"]):
        name = "ok" if n % 2 else "no"
        ResourceRegistration.register({"name": name, "team": team}, "partner-profiles")
    queryset = Resource.objects.filter(
        resource_type=get_resource_type_for("partner-profiles")
    )
    reader = {"http.GET": [PP, PP_LIST]}
    cel = {"http.GET": {PP: {"condition": 'name == "ok"'}}}
    users = {
        "superuser": UserFactory(is_superuser=True, is_staff=True),
        "red": user_with((reader, "red")),
        "red+blue-cel": user_with((reader, "red"), (cel, "blue")),
        "cel-anywhere": user_with((cel, "*")),
        "default": user_with((reader, "")),
        "none": user_with(),
    }
    anywhere = dict(
        settings.SCOPED_RBAC,
        POLICY_FOR_AUTHENTICATED="tests.rbac_defaults."
        "policy_read_partner_profiles_anywhere",
    )
    permission = Permission("http.GET", PP)
    for label, user, setting in [
        *((label, user, settings.SCOPED_RBAC) for label, user in users.items()),
        ("reader-anywhere", user_with(), anywhere),
    ]:
        with override_settings(SCOPED_RBAC=setting):
            request = request_of(user)
            ours = set(
                filter_readable_resources_per_object(
                    queryset, request, permission, contexts_for
                ).values_list("pk", flat=True)
            )
            theirs = set(
                access.filter_authorized(
                    queryset,
                    policy_for(request),
                    permission,
                    request=request,
                    contexts_for=contexts_for,
                ).values_list("pk", flat=True)
            )
        assert ours == theirs, label


def outcome(get_object, view):
    try:
        return get_object(view).pk
    except Http404:
        return "404"


@pytest.mark.django_db
def test_resource_view_mixins_lookup_agrees_with_drfs():
    reverse("partner-profiles-list")
    readable = ResourceRegistration.register(
        {"name": "a", "rbac_context": "a"}, "partner-profiles"
    )
    hidden = ResourceRegistration.register(
        {"name": "b", "rbac_context": "b"}, "partner-profiles"
    )
    users = [
        UserFactory(is_superuser=True, is_staff=True),
        user_with(({"http.GET": [PP, PP_LIST]}, "a")),
        user_with(),
    ]
    seen = {}
    for user in users:
        for slug in [readable.pk, hidden.pk, 999999, "not-a-number"]:
            results = []
            for get_object in (ResourceViewMixin.get_object, GenericAPIView.get_object):
                view = ResourceViewSet(resource_type_name="partner-profiles")
                view.action_map = {"get": "retrieve"}
                request = APIRequestFactory().get("/")
                force_authenticate(request, user=user)
                view.request = view.initialize_request(request)
                view.args, view.kwargs = (), {"slug": str(slug)}
                view.format_kwarg = None
                try:
                    results.append(outcome(get_object, view))
                except Exception as exc:  # noqa: BLE001 (any other outcome)
                    results.append(type(exc).__name__)
            assert results[0] == results[1], (user, slug, results)
            seen[(users.index(user), str(slug))] = results[0]
    superuser, reader, nobody = 0, 1, 2
    assert seen[(nobody, str(readable.pk))] == "404"
    assert seen[(superuser, str(hidden.pk))] == hidden.pk
    assert seen[(reader, str(readable.pk))] == readable.pk
    assert seen[(reader, str(hidden.pk))] == "404"
    assert seen[(superuser, "999999")] == "404"
    assert seen[(superuser, "not-a-number")] == "404"


def test_scrudfuls_view_func_keeps_error_and_error_body_func_in_its_dict():
    # view_mixins.gate_uniform_errors turns the ScrudfulViewFunc instances
    # scrudful_viewset installed into UniformErrorsViewFunc (reassigning
    # __class__), reading their "error" and "error_body_func" from the
    # instance __dict__ into the properties that gate them per request.
    from scrudful.rest_framework import ScrudfulViewFunc

    assert code_names(ScrudfulViewFunc.__init__) == (
        "TypeError",
        "_check_error",
        "_check_list_validators",
        "_check_sync",
        "_check_view_options",
        "_checks_page",
        "_from_viewset",
        "allowed_func",
        "base_url",
        "bool",
        "callable",
        "check_error_body_func",
        "check_validators",
        "context_link_or_func",
        "context_rel_or_func",
        "context_type_or_func",
        "creates",
        "entity",
        "error",
        "error_body_func",
        "etag_func",
        "functools",
        "last_modified_func",
        "list_etag_func",
        "list_last_modified_func",
        "location_func",
        "object_validators",
        "schema_link_or_func",
        "schema_rel_or_func",
        "schema_type_or_func",
        "statuses",
        "update_wrapper",
        "view_method",
    )
    assert "__slots__" not in vars(ScrudfulViewFunc)
    for name in ("error", "error_body_func"):
        assert name not in vars(ScrudfulViewFunc), name

    def view(self, request):
        return None

    from scoped_rbac import problems

    handler = ScrudfulViewFunc(
        view,
        error=problems.problem_entity(),
        error_body_func=problems.conditional_problem,
    )
    assert handler.__dict__["error"] is handler.error
    assert handler.__dict__["error_body_func"] is handler.error_body_func


def test_scrudfuls_early_response_is_what_a_list_precondition_response_renders_with():
    # ListValidatorsMixin.list_precondition_response renders a failed list
    # precondition with the create (else list) handler's private
    # ScrudfulViewFunc._early_response(result, request, args, kwargs), as
    # scrudful renders its own 400 and 412 (error entity, body function).
    import inspect

    from scrudful.rest_framework import ScrudfulViewFunc

    assert list(inspect.signature(ScrudfulViewFunc._early_response).parameters) == [
        "self",
        "result",
        "request",
        "args",
        "kwargs",
    ]
    assert code_names(ScrudfulViewFunc._early_response) == (
        "_conditional_response",
        "_entity_links",
        "body",
        "error",
        "error_body_func",
        "join_links",
        "live_base_url",
        "media_type",
        "setting_error",
        "with_error_body",
    )


def test_scoped_rbacs_problem_for_is_what_the_drf_auth_hook_answers_with():
    # scrud_django.drf.auth.AuthenticatorError answers an error a DRF
    # authenticator raised on ninja with scoped-rbac's private
    # rest._problem_for(exc, response), given a response-like object with
    # DRF's native body (.data) and the status (.status_code), and keeps the
    # problem it returns (follow-up ninja-private-upstream-use).
    import inspect

    from rest_framework.exceptions import Throttled
    from scoped_rbac import problems, rest

    assert list(inspect.signature(rest._problem_for).parameters) == [
        "exc",
        "response",
    ]
    assert code_names(rest._problem_for) == (
        "AccessValidationError",
        "AuthenticationFailed",
        "DjangoPermissionDenied",
        "Http404",
        "MethodNotAllowed",
        "NotAuthenticated",
        "NotFound",
        "ParseError",
        "PermissionDenied",
        "ValidationError",
        "_ACCESS_VALIDATION_CODES",
        "_code",
        "_detail",
        "_validation_errors",
        "access_error",
        "code",
        "detail",
        "error_problem",
        "from_access_error",
        "getattr",
        "isinstance",
        "len",
        "list",
        "problem",
        "problems",
        "status_code",
        "str",
        "validation_problem",
    )
    exc = Throttled(wait=7)
    native = {"detail": exc.detail}
    with override_settings(
        SCOPED_RBAC={**settings.SCOPED_RBAC, "UNIFORM_ERRORS": True}
    ):
        status, problem = rest._problem_for(
            exc, types.SimpleNamespace(data=native, status_code=429)
        )
    assert status == 429
    assert problem == problems.problem(
        429,
        code="throttled",
        detail="Request was throttled. Expected available in 7 seconds.",
    )
    assert problem == {
        "type": "about:blank",
        "title": "Too Many Requests",
        "status": 429,
        "detail": "Request was throttled. Expected available in 7 seconds.",
        "code": "throttled",
    }


def test_scoped_rbacs_recorded_is_what_record_kept_saves_and_restores():
    # scrud_django.core.refusals.record_kept saves a request's record of
    # reasons with scoped-rbac's private access._recorded(request) and
    # restores it with access.record_reasons: the record as held, deferred
    # reasons (a function) not computed, which record_reasons takes back as
    # they are; a DRF request copy (clone_request) shares the record
    # (follow-up refusal-record-accessor).
    import inspect

    from django.test import RequestFactory
    from rest_framework.request import Request, clone_request

    from scrud_django.core.refusals import record_kept

    assert list(inspect.signature(access._recorded).parameters) == ["request"]
    request = RequestFactory().put("/")
    assert access._recorded(request) == ()

    computed = []

    def deferred():
        computed.append(True)
        return ["M"]

    access.record_reasons(request, deferred)
    assert access._recorded(request) is deferred  # held, not computed
    assert not computed
    with record_kept(request):
        access.record_reasons(request, ("other",))
    assert access._recorded(request) is deferred
    assert not computed
    assert access.recorded_reasons(request) == ("M",)
    assert computed == [True]
    access.record_reasons(request, ("a", "b"))
    assert access._recorded(request) == ("a", "b")

    drf = Request(RequestFactory().put("/"))
    access.record_reasons(drf, ("x",))
    clone = clone_request(drf, "GET")
    with record_kept(clone):
        access.record_reasons(clone, ())
    assert access.recorded_reasons(drf) == ("x",)
    access.record_reasons(clone, ())
    assert access.recorded_reasons(drf) == ()


def test_scoped_rbacs_defaults_are_where_scrud_installs_its_request_fields_hook():
    """scrud makes its hook the default ``REQUEST_FIELDS`` by writing
    scoped-rbac's ``conf.DEFAULTS`` (`scrud_django.apps`): with the setting
    unset, ``request_fields_hook()`` must resolve to scrud's hook from
    there. Fails if scoped-rbac stops reading ``DEFAULTS`` for it."""
    from scoped_rbac import conf

    from scrud_django.apps import REQUEST_FIELDS_HOOK
    from scrud_django.core import facts

    assert isinstance(conf.DEFAULTS, dict)
    assert conf.DEFAULTS["REQUEST_FIELDS"] == REQUEST_FIELDS_HOOK
    rbac = {k: v for k, v in settings.SCOPED_RBAC.items() if k != "REQUEST_FIELDS"}
    with override_settings(SCOPED_RBAC=rbac):
        assert conf.request_fields_hook() is facts.request_fields


@pytest.mark.parametrize(
    "expression, data",
    [
        ("missing == 1", {}),
        ("stored.x == 1", "unknown"),
    ],
    ids=["missing identifier", "field of UNKNOWN"],
)
def test_a_cel_evaluation_error_is_a_result_not_a_raise(expression, data):
    """`scrud_django.core.authz._when_result` tells an evaluation error
    (undetermined, `answering_undetermined`) from a failure (a refusal) by
    the type of what a compiled expression's ``eval(data=...)`` returns:
    ``cel.Type.ERROR``, not an exception, for a top-level identifier
    missing and for a field of `scrud_django.core.facts.UNKNOWN` read.
    Fails if cel-expr-python starts raising for either."""
    from cel_expr_python import cel
    from scoped_rbac.cel import compile_expression

    from scrud_django.core import facts

    if data == "unknown":
        data = {"stored": facts.UNKNOWN}
    result = compile_expression(expression).eval(data=data)
    assert result.type() == cel.Type.ERROR


@pytest.mark.django_db
def test_policy_for_a_non_superuser_copy_keeps_grants_and_staff_defaults():
    """``core.moves``' ``grants_only`` asks with an unsaved copy of a
    superuser whose ``is_superuser`` is false: ``access.policy_for`` must
    then build their policy as ``_build_policy_for`` does for anyone else
    (the settings defaults, the staff defaults, their role assignments),
    not the superuser bypass. Fails if scoped-rbac decides superusers by
    anything but ``is_superuser``, or caches a policy by anything but the
    request's user object."""
    todo = "tests://ToDo"
    user = user_with(({"http.PUT": [todo]}, "org"), is_staff=True, is_superuser=True)
    request = HttpRequest()
    request.user = user
    assert access.policy_for(request).policy is access.ALLOWED.policy
    grants_only = copy.copy(user)
    grants_only.is_superuser = False
    asking = HttpRequest()
    asking.user = grants_only
    policy = access.policy_for(asking)
    assert policy.policy is not access.ALLOWED.policy
    assert policy.should_allow(Permission("http.PUT", todo), "org")
    assert policy.should_allow(Permission("http.PUT", PP), "")  # the staff default
    assert not policy.should_allow(Permission("http.PUT", todo), "elsewhere")
    assert not policy.should_allow(Permission("http.DELETE", todo), "org")
    assert user.is_superuser
