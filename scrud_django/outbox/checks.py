"""The system check of ``SCRUD_OUTBOX`` (registered when
``scrud_django.outbox`` is installed: ``OutboxConfig.ready()`` imports this
module)."""

from collections.abc import Mapping

from django.core import checks
from django.core.exceptions import ImproperlyConfigured

from scrud_django.outbox import conf
from scrud_django.outbox.conf import (
    ALL,
    configured_types,
    outbox_settings,
    types_are_well_formed,
)

HINT = (
    'Set SCRUD_OUTBOX["TYPES"] to a list of the type URIs to record, or to "__all__".'
)


@checks.register()
def check_outbox_types(app_configs, **kwargs):
    """A Warning (``scrud_django.W010``) when ``SCRUD_OUTBOX["TYPES"]`` is
    unset or empty: the outbox app is installed and records nothing. An
    Error (``scrud_django.E013``) when it is neither ``"__all__"`` nor a list
    or tuple of strings, or ``SCRUD_OUTBOX`` is not a mapping: it records
    nothing either."""
    if not isinstance(outbox_settings(), Mapping):
        return [
            checks.Error(
                f"SCRUD_OUTBOX must be a mapping, not {outbox_settings()!r}; the "
                "outbox records nothing.",
                hint=HINT,
                id="scrud_django.E013",
            )
        ]
    types = configured_types()
    if types is None or (isinstance(types, (list, tuple)) and not types):
        return [
            checks.Warning(
                "scrud_django.outbox is installed, but SCRUD_OUTBOX[\"TYPES\"] is "
                "unset or empty: it records no write events (action policies run "
                "regardless).",
                hint=HINT,
                id="scrud_django.W010",
            )
        ]
    if not types_are_well_formed(types):
        return [
            checks.Error(
                f"SCRUD_OUTBOX[\"TYPES\"] must be {ALL!r} or a list or tuple of type "
                f"URIs (strings), not {types!r}; the outbox records nothing.",
                hint=HINT,
                id="scrud_django.E013",
            )
        ]
    return []


ACTION_SETTINGS = (
    ("ACTION_KINDS", conf.action_kind_paths),
    ("ACTION_MAX_ATTEMPTS", conf.max_attempts),
    ("ACTION_LEASE", conf.lease_seconds),
    ("BASE_URL", conf.base_url),
)


@checks.register()
def check_action_settings(app_configs, **kwargs):
    """An Error (``scrud_django.E022``) for each of ``ACTION_KINDS``,
    ``ACTION_MAX_ATTEMPTS``, ``ACTION_LEASE`` and ``BASE_URL`` that is
    malformed: reading it raises ``ImproperlyConfigured``."""
    found = []
    for key, read in ACTION_SETTINGS:
        try:
            read()
        except ImproperlyConfigured as error:
            found.append(
                checks.Error(
                    f"SCRUD_OUTBOX[{key!r}] is malformed: {error}",
                    hint="See the SCRUD_OUTBOX settings in the outbox documentation.",
                    id="scrud_django.E022",
                )
            )
    return found


@checks.register(checks.Tags.urls)
def check_action_api_version(app_configs, **kwargs):
    """An Error (``scrud_django.E023``) when ``SCRUD_OUTBOX["API_VERSION"]``
    names no API version routed: the sender reads nothing through it."""
    from scrud_django.core.types import ensure_hooks_loaded
    from scrud_django.core.versions import versions

    try:
        label = conf.api_version()
    except ImproperlyConfigured as error:
        return [
            checks.Error(
                f"SCRUD_OUTBOX['API_VERSION'] is malformed: {error}",
                id="scrud_django.E023",
            )
        ]
    if label is None:
        return []
    ensure_hooks_loaded()
    if label in versions():
        return []
    return [
        checks.Error(
            f"SCRUD_OUTBOX['API_VERSION'] is {label!r}, which names no API "
            f"version routed (routed: {sorted(versions())}).",
            hint="Name one of the routed API versions, or leave it unset.",
            id="scrud_django.E023",
        )
    ]


def _warning(message, pk, id, hint):
    return checks.Warning(
        f"Action policy {pk}: {message}", hint=hint, obj=f"ActionPolicy {pk}", id=id
    )


@checks.register(checks.Tags.database)
def check_stored_action_policies(app_configs, databases=None, **kwargs):
    """Database check (``manage.py check --database``) of the stored
    ``ActionPolicy`` resources, each named by its pk. Warnings:
    ``scrud_django.W016`` (a rule's kind is not in ``ACTION_KINDS``),
    ``W017`` (its ``resource_type`` is not registered on that database),
    ``W018`` (no workflow policy is in effect for the type in the policy's
    context, and no flow covering the type is used there,
    ``scrud_django.core.flows.flow_used_in``: its rules never fire; only
    asked of the database writes go to, ``router.db_for_write(Resource)``,
    whose workflow policies a write reads;
    nothing is said when the lookup itself raises ``ImproperlyConfigured``, as
    ``E005`` and ``E021`` report that; a database error is ``W007``) and ``W019`` (policies are
    stored and ``BASE_URL`` is not set: one warning for the database).
    Nothing is said on a database that is not migrated."""
    from collections.abc import Mapping

    from django.db import router
    from django.db.utils import OperationalError, ProgrammingError

    from scrud_django.checks import could_not_run, error_text, not_checked
    from scrud_django.core.flows import flow_used_in
    from scrud_django.models import Resource, ResourceType
    from scrud_django.outbox.policies import ACTION_POLICY_TYPE_URI
    from scrud_django.workflow import workflow_policies_for

    try:
        kinds = set(conf.action_kind_paths())
        has_base_url = conf.base_url() is not None
    except ImproperlyConfigured:
        kinds, has_base_url = None, True  # E022 reports it
    found = []
    write_alias = router.db_for_write(Resource)
    for alias in databases or ():
        if not_checked(alias):
            continue
        try:
            policies = list(
                Resource.objects.using(alias)
                .filter(resource_type__type_uri=ACTION_POLICY_TYPE_URI)
                .order_by("pk")
            )
            rows = {
                row.type_uri: row
                for row in ResourceType.objects.using(alias).all()
                if policies
            }
        except (OperationalError, ProgrammingError) as error:
            found.append(
                could_not_run(
                    "scrud_django.W016, W017, W018 and W019", alias, error_text(error)
                )
            )
            continue
        if policies and not has_base_url:
            found.append(
                checks.Warning(
                    f"Action policies are stored on database {alias!r}, but "
                    'SCRUD_OUTBOX["BASE_URL"] is not set: their emails carry '
                    "no link to the resource.",
                    hint='Set SCRUD_OUTBOX["BASE_URL"] to the API\'s absolute URL.',
                    id="scrud_django.W019",
                )
            )
        for policy in policies:
            content = policy.content if isinstance(policy.content, Mapping) else {}
            rules = content.get("rules")
            if kinds is not None and isinstance(rules, list):
                for index, rule in enumerate(rules):
                    name = rule.get("kind") if isinstance(rule, Mapping) else None
                    if not isinstance(name, str) or name not in kinds:
                        found.append(
                            _warning(
                                f"rules[{index}] names the kind {name!r}, which "
                                'SCRUD_OUTBOX["ACTION_KINDS"] does not have: the '
                                "rule's runs fail.",
                                policy.pk,
                                "scrud_django.W016",
                                "Add the kind to ACTION_KINDS or fix the rule.",
                            )
                        )
            type_uri = content.get("resource_type")
            row = rows.get(type_uri) if isinstance(type_uri, str) else None
            if row is None:
                found.append(
                    _warning(
                        f"its resource_type {type_uri!r} is not registered on "
                        f"database {alias!r}: it never applies.",
                        policy.pk,
                        "scrud_django.W017",
                        "Register the type, or delete the policy.",
                    )
                )
                continue
            context = content.get("rbac_context", "")
            if not isinstance(context, str):
                continue
            if alias != write_alias:
                continue
            try:
                ((_, workflow),) = workflow_policies_for(row, [context])
            except ImproperlyConfigured:
                continue  # E005, E021 and E002 report a broken policy
            except (OperationalError, ProgrammingError) as error:
                found.append(
                    could_not_run("scrud_django.W018", alias, error_text(error))
                )
                break
            if workflow is None:
                try:
                    if flow_used_in(type_uri, context, alias):
                        continue  # a flow's transitions fire its rules (#70)
                except (OperationalError, ProgrammingError) as error:
                    found.append(
                        could_not_run("scrud_django.W018", alias, error_text(error))
                    )
                    break
                found.append(
                    _warning(
                        f"no workflow policy is in effect for {type_uri!r} in "
                        f"context {context!r}, and no role assigned there names "
                        "a workflow flow covering it: its rules never fire.",
                        policy.pk,
                        "scrud_django.W018",
                        "Store a workflow policy for the type in that context, "
                        "or name a flow whose domain covers it in a role "
                        "assigned there.",
                    )
                )
    return found
