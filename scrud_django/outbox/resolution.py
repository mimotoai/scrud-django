"""Deciding a recorded `ActionRun` when it is sent (#63; the README's
"Action policies", **Sending**, steps 1-5):
from the instance as it is now, whether the run still applies, who it goes
to, and the instance's link. The sender (`scrud_django.outbox.sending`)
calls these inside `serving_outbox_version`, so the GET a recipient is
asked and the link they are given are of one API version, the one
``SCRUD_OUTBOX["API_VERSION"]`` names (unset: the unversioned API).

`Skip` says why a run no longer applies. Anything else raised (a broken
workflow policy lookup's ``ImproperlyConfigured``, a hook failing for want
of a host without ``BASE_URL``) is a failed attempt of the run, the
sender's to record; `resolve_recipients` given ``errors`` keeps one
recipient's failure (other than ``ImproperlyConfigured``) to that
recipient. Imports nothing from ``rest_framework``."""

import copy
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import router
from django.http import HttpRequest
from scoped_rbac import iris

from scrud_django.core.authz import content_of
from scrud_django.core.flows import covers, flow_of, resolve_reference
from scrud_django.core.lists import read_view
from scrud_django.core.moves import Answer, may_act_on
from scrud_django.core.requirements import as_get
from scrud_django.core.resources import readable_content, served_methods
from scrud_django.core.types import ensure_hooks_loaded, requirement_for
from scrud_django.core.urls import type_reverse, type_routed
from scrud_django.core.versions import serving_as, versions
from scrud_django.mixins.resource_mixin import rbac_contexts_of
from scrud_django.models import Resource
from scrud_django.outbox import conf
from scrud_django.outbox.models import ActionRun
from scrud_django.outbox.policies import recipients_of
from scrud_django.outbox.requests import outbox_request
from scrud_django.workflow import WorkflowPolicy, workflow_policies_for

logger = logging.getLogger("scrud_django.workflow_actions")

DELETED = "deleted"
CONTEXT_LEFT = "context left"
STATE_LEFT = "state left"
NO_WORKFLOW = "no workflow"


class Skip(Exception):
    """The run no longer applies to its instance: `reason` is one of
    `DELETED`, `CONTEXT_LEFT`, `STATE_LEFT` or `NO_WORKFLOW`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Recipient:
    """A user the run is sent to, the IRI its rule named them by, and the
    instance's content as they GET it (`read_view`: the type's
    ``TypeOptions.read_view``, else as stored), shared with no other
    recipient's (``None`` only where a test builds one)."""

    user: Any
    iri: str
    content: Any = field(default=None, compare=False)


@contextmanager
def serving_outbox_version() -> Iterator[None]:
    """Serve the API version ``SCRUD_OUTBOX["API_VERSION"]`` names (unset:
    the unversioned API) inside the block, the hooks and versions loaded
    first (`ensure_hooks_loaded`: a sender process may never have served a
    request). ``ImproperlyConfigured`` for a label no registered version
    has: the sender never falls back to another API."""
    ensure_hooks_loaded()
    label = conf.api_version()
    if label is not None and label not in versions():
        raise ImproperlyConfigured(
            f"SCRUD_OUTBOX['API_VERSION'] is {label!r}, which names no API "
            "version routed in this process."
        )
    with serving_as(label):
        yield


def load_instance(run: ActionRun, using: str) -> Resource:
    """The run's resource, read again on `using`: of the run's type (its
    ``ResourceType`` row by IRI) and pk. `Skip` (`DELETED`) when either is
    gone."""
    found = (
        Resource.objects.using(using)
        .select_related("resource_type")
        .filter(resource_type__type_uri=run.type_uri, pk=run.resource_pk)
        .first()
    )
    if found is None:
        raise Skip(DELETED)
    return found


def states_in_context(
    resource: Resource, context: str, workflow: str | None = None
) -> frozenset[str]:
    """The states `resource`'s content is in under the workflow policy in
    effect in `context` now (`workflow_policies_for`, the one lookup, the
    adopted revision included), or, given `workflow` (#70: the URN of the
    flow a run's trigger came from), under that flow's adopted revision now
    (`flow_now`): one, or each it matches when the content is ambiguous
    there, or none. `Skip` (`NO_WORKFLOW`) when no policy is in effect
    there, or the flow is gone; the lookup's ``ImproperlyConfigured`` (two
    policies, a bad ``adopted``) propagates."""
    if workflow is not None:
        policy = flow_now(resource, workflow)
    else:
        ((_, policy),) = workflow_policies_for(resource.resource_type, [context])
    if policy is None:
        raise Skip(NO_WORKFLOW)
    # `matching_states` is `policy.state`'s answer, and, for content that
    # is ambiguous (`WorkflowAmbiguousStateError`), its several states.
    return frozenset(
        policy.matching_states(content_of(resource), policy.state_expressions)
    )


def flow_now(resource: Resource, workflow: str) -> WorkflowPolicy | None:
    """The adopted revision now (compiled) of the flow whose URN is
    `workflow`, read on `resource`'s database: ``None`` when no policy has
    that URN, it is no flow (not in the domain form, or nothing adopted),
    or its domain no longer covers `resource`'s type."""
    using = resource._state.db or router.db_for_read(Resource)
    stored = resolve_reference(workflow, using)
    if stored is None or not isinstance(stored.content, Mapping):
        return None
    if not covers(stored.content, resource.resource_type.type_uri):
        return None
    flow = flow_of(stored)
    return None if flow is None else flow.policy


def check_still_there(run: ActionRun, resource: Resource) -> frozenset[str]:
    """The states of `resource` in the run's context (`states_in_context`,
    under the flow its trigger names, ``workflow``, if any; a run recorded
    before #70 names none), once it is known the run still applies
    (sending step 2). A run of a
    rule entering a state: `Skip` (`CONTEXT_LEFT`) when the content is no
    longer in the run's context, (`NO_WORKFLOW`) when no policy is in
    effect there (or the run's flow is gone), (`STATE_LEFT`) when the state
    the write entered is not among its states. A run of a transition rule
    is never skipped here (the transition happened): with
    ``only_if_may_act``, its states, none without a policy; without, none,
    and no policy is looked up (only ``only_if_may_act`` asks of the
    states)."""
    workflow = run.trigger.get("workflow")
    if "enter" not in run.rule["on"]:
        if not run.rule.get("only_if_may_act"):
            # No state is asked of (`resolve_recipients`): no lookup, which a
            # broken policy the rule does not need could fail.
            return frozenset()
        try:
            return states_in_context(resource, run.context, workflow)
        except Skip:
            return frozenset()
    if run.context not in rbac_contexts_of(content_of(resource)):
        raise Skip(CONTEXT_LEFT)
    states = states_in_context(resource, run.context, workflow)
    if run.trigger["state"] not in states:
        raise Skip(STATE_LEFT)
    return states


def resolve_recipients(
    run: ActionRun,
    resource: Resource,
    states: frozenset[str],
    request: HttpRequest,
    *,
    errors: list[str] | None = None,
) -> list[Recipient]:
    """The users the run goes to now (sending steps 3-5), once each (by
    pk), in the order its rule's ``to`` names them (`recipients_of`, over
    the content now and the run's trigger): each IRI a user through
    scoped-rbac's ``USER_FROM_IRI`` hook (on `request`, the sender's), kept
    when active, when they may GET the instance as its detail route answers
    a GET under the serving version's hooks (the type serves GET on its
    item route, `served_methods`, else the route answers 405; and
    `readable_content`) and, with the rule's ``only_if_may_act``, when an
    exit out of one of `states` under the policy the run came from is
    answered yes or depends on their own grants (`may_act_on`,
    ``grants_only``, as my-work counts it): a `Move` whose ``policy`` is
    the URN of the run's flow (its trigger's ``workflow``), or, for a run
    of a type-bound policy, ``None`` (a type-bound or settings-default
    move), never another flow's exit from a state of the same name. A dropped
    one is logged at INFO. Each kept one carries the content their GET
    answers (`read_view`, deep-copied: a kind never sees the stored content
    when the type's ``read_view`` redacts it, nor another recipient's).

    Given `errors` (a list), each recipient is decided on its own: one
    whose resolution raises (the hook, the GET check, ``read_view``, the
    may-act check) is logged at WARNING with its traceback, left out, and
    ``"<iri>: <error>"`` appended to `errors` (the sender's failed attempt,
    as a kind's failure for one recipient is), while the others are still
    decided. An ``ImproperlyConfigured`` (a configuration error, which no
    other recipient would escape) propagates, as does every error without
    `errors`.

    `Moves` merges the exits of every context and a `Move` names none, so
    an exit from a state of the same name under another context's policy
    of the same kind (type-bound, or the same flow) counts too (sending
    step 5). Without ``BASE_URL`` the may-act request
    is lent no host (`request` has none to lend)."""
    content = content_of(resource)
    requirement = requirement_for(resource.resource_type)
    serves_get = "GET" in served_methods(resource.resource_type, item=True)
    only_if_may_act = bool(run.rule.get("only_if_may_act"))
    like = request if conf.base_url() is not None else None
    found: list[Recipient] = []
    decided = set()
    for iri in recipients_of(
        run.rule["to"], content, run.trigger, log_context=f"action run {run.pk}"
    ):
        try:
            recipient = _resolve_one(
                run,
                resource,
                iri,
                request,
                decided,
                content=content,
                requirement=requirement,
                serves_get=serves_get,
                states=states if only_if_may_act else None,
                workflow=run.trigger.get("workflow"),
                like=like,
            )
        except ImproperlyConfigured:
            raise
        except Exception as exc:
            if errors is None:
                raise
            logger.warning(
                "Action run %s (%s %s) could not decide whether to send to %r: %s",
                run.pk,
                run.type_uri,
                run.resource_pk,
                iri,
                exc,
                exc_info=True,
            )
            errors.append(f"{iri}: {str(exc) or type(exc).__name__}")
            continue
        if recipient is not None:
            found.append(recipient)
    return found


def _resolve_one(
    run,
    resource,
    iri,
    request,
    decided,
    *,
    content,
    requirement,
    serves_get,
    states,
    workflow,
    like,
) -> Recipient | None:
    """The `Recipient` `iri` names for `run`, ``None`` when dropped (logged)
    or already decided (its user's pk in `decided`, which it adds to).
    `states` is ``None`` without ``only_if_may_act``; `workflow` is the
    URN of the run's flow (``None``: a type-bound policy's run)."""
    user = iris.user_from_iri(request, iri)
    if user is None:
        _dropped(run, iri, "it names no user")
        return None
    if user.pk in decided:
        return None
    decided.add(user.pk)
    if not user.is_active:
        _dropped(run, iri, f"the user {user.pk} is not active")
        return None
    if not serves_get:
        _dropped(run, iri, "the type serves no GET of an instance")
        return None
    reading = as_get(outbox_request(user))
    if not readable_content(reading, content, requirement):
        _dropped(run, iri, f"the user {user.pk} may not GET the instance")
        return None
    if states is not None and not _may_move_on(user, resource, states, workflow, like):
        _dropped(
            run, iri, f"the user {user.pk} may make no move out of {sorted(states)}"
        )
        return None
    seen, _ = read_view(reading, resource.resource_type, resource)
    return Recipient(user, iri, copy.deepcopy(seen))


def _may_move_on(user, resource, states, workflow, like) -> bool:
    """Whether `user` has an exit out of one of `states` under the policy a
    run came from: the flow whose URN is `workflow`, else (``None``) a
    type-bound or settings-default policy (`Move.policy` ``None``)."""
    moves = may_act_on(user, resource, grants_only=True, like=like)
    return any(
        move.policy == workflow
        and move.from_state in states
        and move.answer is not Answer.NO
        for move in moves.exits
    )


def _dropped(run, iri, why):
    logger.info(
        "Action run %s (%s %s) is not sent to %r: %s.",
        run.pk,
        run.type_uri,
        run.resource_pk,
        iri,
        why,
    )


def instance_href(resource: Resource, request: HttpRequest) -> str | None:
    """The absolute URL of `resource`'s detail route in the serving API
    (`type_reverse`), on ``BASE_URL``'s host. ``None`` without
    ``BASE_URL``, and when that API has no detail route for its type
    (`type_routed`, decided first, so nothing is logged at ERROR)."""
    if conf.base_url() is None:
        return None
    if not type_routed(
        resource.resource_type, "detail", key=resource.pk, request=request
    ):
        return None
    return type_reverse(
        resource.resource_type, "detail", key=resource.pk, request=request
    )
