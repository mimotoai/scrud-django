"""Django system checks for scrud-django (registered in ``ScrudConfig.ready``)."""

import contextlib
import re
from urllib.parse import unquote

from django.apps import apps
from django.core import checks
from django.db import (
    DEFAULT_DB_ALIAS,
    DatabaseError,
    InterfaceError,
    connections,
    transaction,
)

from scrud_django.conf import DefaultWorkflowPolicies
from scrud_django.core.urls import _namespace_counts

HINT = 'Fix SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"].'


def check_default_workflow_policies(app_configs, **kwargs):
    """An Error (``scrud_django.E001``) for each settings default workflow
    policy that does not pass ``WorkflowPolicy``'s checks, naming its type, or
    for a ``DEFAULT_WORKFLOW_POLICIES`` setting that cannot be loaded. At request
    time such a policy fails the writes of its type with
    ``ImproperlyConfigured``; ``manage.py check`` reports it before that.
    Stored ``WorkflowPolicy`` resources are checked when they are written
    through the API, and by the database check `check_stored_workflow_policies`
    (``scrud_django.E005``)."""
    defaults = DefaultWorkflowPolicies()
    if defaults.load_error is not None:
        return [
            checks.Error(
                str(defaults.load_error),
                hint=HINT,
                id="scrud_django.E001",
            )
        ]
    return [
        checks.Error(
            f"Invalid default workflow policy for {type_uri!r}: {error}",
            hint=HINT,
            obj=type_uri,
            id="scrud_django.E001",
        )
        for type_uri, error in defaults.errors.items()
    ]


# Top-level keywords of a JSON Schema through which an object may have
# properties its ``properties`` does not name.
OPEN_SCHEMA_KEYWORDS = (
    "patternProperties",
    "allOf",
    "anyOf",
    "oneOf",
    "$ref",
    "if",
    "then",
    "else",
    "dependencies",
    "dependentSchemas",
    "unevaluatedProperties",
)


def schema_properties(schema):
    """The names of the top-level properties a JSON Schema (`schema`, its
    content) defines, when they are all a resource it validates is expected
    to have: its ``properties``, unless ``additionalProperties`` allows
    others (``true`` or a schema; absent counts as not saying so) or a
    keyword such as ``patternProperties``, ``allOf`` or ``$ref`` may add
    some (`OPEN_SCHEMA_KEYWORDS`). Else ``None``: nothing can be told."""
    if not isinstance(schema, dict):
        return None
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return None
    if schema.get("additionalProperties", False) is not False:
        return None
    if any(keyword in schema for keyword in OPEN_SCHEMA_KEYWORDS):
        return None
    return set(properties)


def check_default_policy_conditions(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database default``, and
    ``migrate``): a Warning (``scrud_django.W005``) for each state condition
    and transition requirement of a settings default workflow policy that
    reads a top-level property (`scrud_django.workflow.undeclared_properties`)
    which the JSON Schema of the policy's type, as stored on a migrated
    database of `databases` (`not_checked` skips the others), does not define
    (`schema_properties`; ``rbac_context`` is always allowed).
    Conditions compile without type checking, so a misspelled property
    passes ``scrud_django.E001`` and makes its state unreachable, or its
    requirement never met.
    Nothing is reported for a type that is not registered there, whose
    schema is not stored (``schema_uri``) or may allow other properties, or
    for a default that is invalid (``scrud_django.E001`` reports it).
    Stored ``WorkflowPolicy`` resources are not checked. A database error
    reading a migrated database is reported (`could_not_run`,
    ``scrud_django.W007``)."""
    from django.db.utils import OperationalError, ProgrammingError

    from scrud_django.conf import DefaultWorkflowPolicies
    from scrud_django.models import ResourceType
    from scrud_django.workflow import requirement_conditions, undeclared_properties

    found = []
    policies = DefaultWorkflowPolicies().policies
    for alias in databases or ():
        if not policies or not_checked(alias):
            continue
        try:
            schemas = list(
                ResourceType.objects.using(alias)
                .filter(type_uri__in=list(policies), schema__isnull=False)
                .order_by("pk")
                .values_list("type_uri", "schema__content")
            )
        except (OperationalError, ProgrammingError) as error:
            found.append(could_not_run("scrud_django.W005", alias, error_text(error)))
            continue
        for type_uri, schema in schemas:
            properties = schema_properties(schema)
            if properties is None:
                continue
            properties.add("rbac_context")
            policy = policies[type_uri].policy
            conditions = [
                (f"state {state!r}", condition)
                for key in ("initial_states", "states")
                for state, condition in policy.get(key, {}).items()
            ] + requirement_conditions(policy)
            for where, condition in conditions:
                for name in undeclared_properties(condition, properties):
                    warning = checks.Warning(
                        f"The condition of {where} of the default "
                        f"workflow policy for {type_uri!r} reads {name!r}, "
                        f"which the JSON Schema of {type_uri!r} does not "
                        "define: content that lacks it never meets the "
                        "condition.",
                        hint=(
                            "Fix the condition (a misspelled property?) or "
                            "define the property in the schema; a schema "
                            "that expects other properties says so with "
                            '"additionalProperties": true.'
                        ),
                        obj=type_uri,
                        id="scrud_django.W005",
                    )
                    if warning not in found:
                        found.append(warning)
    return found


def scrud_migrations_pending(alias):
    """Whether database `alias` lacks one of scrud_django's migrations (or
    has no migration table yet): its tables are then not all there, and
    neither the API nor ``ResourceRegistration`` can write a resource."""
    from django.db import connections
    from django.db.migrations.loader import MigrationLoader

    loader = MigrationLoader(connections[alias], ignore_no_migrations=True)
    wanted = {key for key in loader.graph.nodes if key[0] == "scrud_django"}
    return bool(wanted - set(loader.applied_migrations))


def scrud_tables_on(alias):
    """Whether database `alias` holds scrud_django's tables: whether the
    routers let one of its models (``Resource``, ``ResourceType``,
    ``ResourceContext``, ``ResourceRemoval``) be migrated there
    (``router.allow_migrate_model``). Django records an app's migrations as
    applied on every database ``migrate`` runs on, even one where the
    routers skip all of its operations (an analytics database), so
    `scrud_migrations_pending` cannot tell such a database from a migrated
    one."""
    from django.db import router

    from scrud_django.models import (
        Resource,
        ResourceContext,
        ResourceRemoval,
        ResourceType,
    )

    return any(
        router.allow_migrate_model(alias, model)
        for model in (Resource, ResourceType, ResourceContext, ResourceRemoval)
    )


def not_checked(alias):
    """Whether the database checks skip database `alias`, reporting nothing
    there: it holds none of scrud_django's tables (`scrud_tables_on`), or
    lacks some of its migrations (`scrud_migrations_pending`), so that
    ``migrate`` can apply them. On any other database an error reading
    scrud_django's tables is a fault (`could_not_run`)."""
    return not scrud_tables_on(alias) or scrud_migrations_pending(alias)


def could_not_run(checked, alias, problem, hint=None):
    """A Warning (``scrud_django.W007``) that the database check reporting
    `checked` (its IDs; several, ``"scrud_django.E002, E003, E005, E021,
    W001 and W015"``, are named as checks) failed on database `alias`, which is
    migrated, with `problem` (an error, as text). On a database that is not migrated,
    or holds none of scrud_django's tables, the database checks report
    nothing (`not_checked`), so that ``migrate`` can run; on a migrated one
    an error reading it is a fault (a missing grant, a schema out of step
    with the migrations), which passing would hide."""
    several = "," in checked or " and " in checked
    return checks.Warning(
        f"The {checked} database {'checks' if several else 'check'} could not "
        f"run on database {alias!r}, which is migrated ({problem}): "
        f"{'they report' if several else 'it reports'} nothing there.",
        hint=hint
        or (
            "Fix the error (a missing grant on scrud_django's tables? a schema "
            "out of step with its migrations?) and run manage.py check "
            f"--database {alias} again."
        ),
        id="scrud_django.W007",
    )


def error_text(error):
    return f"{type(error).__name__}: {error}"


def check_stored_workflow_policies(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database default``, and
    ``migrate``) of the stored ``WorkflowPolicy`` resources, on each of
    `databases` whose scrud_django migrations are all applied: on one that
    lacks some (`scrud_migrations_pending`, such as a 0.11 database before
    ``migrate``) it reports nothing, so that ``migrate`` can apply them; the
    policies could not be fixed or deleted before (a write needs the tables
    the migrations create). Nor does it on one that holds none of
    scrud_django's tables (`scrud_tables_on`; `not_checked`). Run ``check
    --database <alias>`` after ``migrate``. It reports:

    - ``scrud_django.E002`` for each resource type and context with more than
      one: `workflow_policy_for` picks none, so the writes they govern fail
      until all but one are deleted;
    - ``scrud_django.E003`` for each whose ``resource_type`` is not a string
      (stored server-side; it governs no type);
    - ``scrud_django.E005`` for each that does not pass ``WorkflowPolicy``'s
      checks (a state condition that does not compile, a state named in both
      ``initial_states`` and ``states``, a malformed transition or one naming
      an undefined state, a reserved transition name, an invalid
      ``restrict_update``, or ``initial_states``, ``states``, ``transitions``
      or conditions of the wrong type), as a policy stored before 0.12.0 or
      server-side may not, or that cannot be checked at all (any other error
      compiling it is reported, never raised): every write of its type in
      its contexts fails with ``ImproperlyConfigured`` (a 500) until it is
      fixed or deleted. A revisioned policy (``is_revisioned``) has no state
      fields to check; E005 covers each stored ``WorkflowPolicyRevision``
      whose state fields fail the same checks instead;
    - ``scrud_django.E021`` for each revisioned policy whose ``adopted``
      (when not absent or ``null``) names none of its own revisions in its
      context (`adopted_revision`, the rule the policy lookup applies): its
      type's writes there fail with ``ImproperlyConfigured`` until it adopts
      one of them or ``null``;
    - ``scrud_django.W001`` for each policy stored with a list ``rbac_context``
      (before 0.12.0, or server-side). It applies in each of those contexts, and
      updating or deleting it needs rights in all of them;
    - ``scrud_django.W015`` for each policy in the legacy form
      (``is_revisioned``: one with state fields, or one stored past the API
      with neither form's fields) that passes E005 but lacks some of
      ``initial_states``, ``states`` and ``transitions``, which a write
      through the API needs. It fails closed: it is in effect as stored, a
      missing field read as empty (none of them: no content is in a state,
      and every write of its type in its contexts is refused), as it was
      before revisions (#62), when nothing reported it.

    A database error reading a migrated database is reported
    (`could_not_run`, ``scrud_django.W007``).
    """
    from django.core.exceptions import ImproperlyConfigured

    from scrud_django.core.policy_revisions import adopted_revision
    from scrud_django.mixins.resource_mixin import rbac_contexts_of
    from scrud_django.models import Resource
    from scrud_django.workflow import (
        LEGACY_STATE_FIELDS,
        WORKFLOW_POLICY_REVISION_TYPE_URI,
        WORKFLOW_POLICY_TYPE_URI,
        WorkflowPolicy,
        is_domain_form,
        is_revisioned,
        state_fields_of,
    )

    def problem_with(fields):
        """Why `fields` fail WorkflowPolicy's checks, or None."""
        try:
            WorkflowPolicy(fields)
        except ImproperlyConfigured as error:
            return f"does not pass WorkflowPolicy's checks: {error}"
        except Exception as error:  # noqa: BLE001
            # Never fail `check --database` or `migrate` on one policy.
            return f"could not be checked: {type(error).__name__}: {error}"
        return None

    found = []
    for alias in databases or ():
        if not_checked(alias):
            continue  # Checked once migrated (see above).
        try:
            stored = list(
                Resource.objects.using(alias)
                .filter(resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI)
                .order_by("pk")
            )
            revisions = list(
                Resource.objects.using(alias)
                .filter(resource_type__type_uri=WORKFLOW_POLICY_REVISION_TYPE_URI)
                .order_by("pk")
            )
            # The revisioned policies whose adopted (not absent or null)
            # names none of their revisions (E021), read here, where a
            # database error is reported (W007) rather than raised.
            missing_adopted = {
                policy.pk
                for policy in stored
                if isinstance(policy.content, dict)
                and is_revisioned(policy.content)
                and policy.content.get("adopted") is not None
                and adopted_revision(policy.pk, policy.content, alias) is None
            }
        except DatabaseError as error:
            found.append(
                could_not_run(
                    "scrud_django.E002, E003, E005, E021, W001 and W015",
                    alias,
                    error_text(error),
                )
            )
            continue
        by_type_and_context = {}
        listed = []
        for policy in stored:
            content = policy.content if isinstance(policy.content, dict) else {}
            if is_domain_form(content):
                # A domain policy (#70) has a domain, no resource_type, and
                # no uniqueness by type and context: only the checks that
                # need neither apply (E021 and W001).
                if policy.pk in missing_adopted:
                    found.append(
                        checks.Error(
                            f"WorkflowPolicy pk {policy.pk} (a domain policy) "
                            f"adopts revision {content.get('adopted')!r}, "
                            "which it does not have.",
                            hint=("PUT it adopting one of its revisions (or null)."),
                            id="scrud_django.E021",
                        )
                    )
                if isinstance(content.get("rbac_context"), (list, tuple)):
                    listed.append(policy)
                continue
            type_uri = content.get("resource_type")
            if not isinstance(type_uri, str):
                found.append(
                    checks.Error(
                        f"WorkflowPolicy pk {policy.pk} has resource_type "
                        f"{type_uri!r}; it must be a type URI (a string).",
                        hint="Fix or delete it: it governs no resource type.",
                        id="scrud_django.E003",
                    )
                )
                continue
            contexts = rbac_contexts_of(content)
            # A context the policy lists twice is one policy there, as
            # stored_policies_for counts it.
            for context in dict.fromkeys(contexts):
                key = (type_uri, context)
                by_type_and_context.setdefault(key, []).append(policy.pk)
            where = (
                f"in context {contexts[0]!r}"
                if len(contexts) == 1
                else f"in contexts {contexts!r}"
            )
            problem = None
            if not is_revisioned(content):
                problem = problem_with(content)
            if problem is not None:
                found.append(
                    checks.Error(
                        f"WorkflowPolicy pk {policy.pk} for {type_uri!r} {where} "
                        f"{problem}",
                        hint=(
                            "Fix it (a PUT through the API checks it) or delete "
                            "it (through the API or ResourceRegistration.delete) "
                            "on this migrated database: until then every write "
                            "of its type in its contexts fails with "
                            "ImproperlyConfigured (a 500)."
                        ),
                        id="scrud_django.E005",
                    )
                )
            elif not is_revisioned(content) and (
                missing := [f for f in LEGACY_STATE_FIELDS if f not in content]
            ):
                found.append(
                    checks.Warning(
                        f"WorkflowPolicy pk {policy.pk} for {type_uri!r} {where} "
                        f"lacks {', '.join(missing)}: a policy with state fields "
                        "of its own (the legacy form) needs all of "
                        "initial_states, states and transitions.",
                        hint=(
                            "PUT it with all three (or in the revisioned form, "
                            "with a name), or delete it (through the API or "
                            "ResourceRegistration.delete) on this migrated "
                            "database. Until then it is in effect as stored and "
                            "fails closed: a missing field is read as empty "
                            "(none of the three: no content is in a state, and "
                            "every write of its type in its contexts is "
                            "refused)."
                        ),
                        id="scrud_django.W015",
                    )
                )
            adopted = content.get("adopted")
            if policy.pk in missing_adopted:
                found.append(
                    checks.Error(
                        f"WorkflowPolicy pk {policy.pk} for {type_uri!r} {where} "
                        f"adopts revision {adopted!r}, which it does not have.",
                        hint=(
                            "PUT it adopting one of its revisions (or null); "
                            "until then its type's writes there fail with "
                            "ImproperlyConfigured."
                        ),
                        id="scrud_django.E021",
                    )
                )
            if isinstance(content.get("rbac_context"), (list, tuple)):
                listed.append(policy)
        for revision in revisions:
            content = revision.content if isinstance(revision.content, dict) else {}
            problem = problem_with(state_fields_of(content))
            if problem is not None:
                found.append(
                    checks.Error(
                        f"WorkflowPolicyRevision pk {revision.pk} (revision "
                        f"{content.get('revision')} of policy "
                        f"{content.get('policy')}) {problem}",
                        hint=(
                            "Revisions cannot be changed: draft a valid "
                            "revision and adopt it (or PUT the policy with "
                            "adopted: null), then delete this one (through "
                            "the API or ResourceRegistration.delete); a "
                            "revision its policy does not adopt can be "
                            "deleted directly. Until then, if its policy "
                            "adopts it, every write of the policy's type in "
                            "its contexts fails with ImproperlyConfigured "
                            "(a 500)."
                        ),
                        id="scrud_django.E005",
                    )
                )
        for (type_uri, context), pks in by_type_and_context.items():
            if len(pks) > 1:
                found.append(
                    checks.Error(
                        f"{len(pks)} WorkflowPolicy resources apply to "
                        f"{type_uri!r} in context {context!r} (pks {pks}); there "
                        "must be at most one.",
                        hint=(
                            "Delete all but one of them (through the API or "
                            "ResourceRegistration.delete), or move the others "
                            "to other contexts with a PUT through the API."
                        ),
                        id="scrud_django.E002",
                    )
                )
        for policy in listed:
            found.append(
                checks.Warning(
                    f"WorkflowPolicy pk {policy.pk} has a list rbac_context "
                    f"{list(policy.content['rbac_context'])!r}; a policy has one "
                    "context.",
                    hint="Replace it with one policy per context.",
                    id="scrud_django.W001",
                )
            )
    return found


def check_overlong_contexts(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database default``, and
    ``migrate``): a Warning (``scrud_django.W003``) naming the resources, on
    each migrated database of `databases` (`not_checked` skips the others),
    with a context longer than ``MAX_CONTEXT_BYTES`` (2048) bytes of UTF-8,
    which only a resource stored before 0.12.0 can have. Migration 0008 gave such a
    context no ``ResourceContext`` row: lists leave the resource out in it
    (superusers' lists excepted), and saving its content fails with
    ``ValueError`` until it is given a shorter context. Only resources whose
    ``rbac_context`` is over 512 characters long as JSON text are read (no
    shorter one can be over 2048 bytes). A database error reading a migrated
    database is reported (`could_not_run`, ``scrud_django.W007``)."""
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Length
    from django.db.utils import OperationalError, ProgrammingError

    from scrud_django.mixins.resource_mixin import rbac_contexts_of
    from scrud_django.models import Resource
    from scrud_django.models.resource import MAX_CONTEXT_BYTES, context_fits

    found = []
    for alias in databases or ():
        if not_checked(alias):
            continue
        candidates = (
            Resource.objects.using(alias)
            .alias(
                _scrud_context_length=Length(
                    KeyTextTransform("rbac_context", "content")
                )
            )
            .filter(_scrud_context_length__gt=MAX_CONTEXT_BYTES // 4)
            .order_by("pk")
            .values_list("pk", "content")
        )
        try:
            pks = [
                pk
                for pk, content in candidates.iterator()
                if not all(map(context_fits, rbac_contexts_of(content)))
            ]
        except (OperationalError, ProgrammingError) as error:
            found.append(could_not_run("scrud_django.W003", alias, error_text(error)))
            continue
        if not pks:
            continue
        shown = ", ".join(map(str, pks[:20])) + (", ..." if len(pks) > 20 else "")
        found.append(
            checks.Warning(
                f"{len(pks)} resources on database {alias!r} have an rbac_context "
                f"longer than {MAX_CONTEXT_BYTES} bytes in UTF-8 (pks [{shown}]): "
                "they have no ResourceContext row for it, so lists leave them out "
                "in that context (superusers' lists excepted), and saving their "
                "content fails with ValueError.",
                hint=(
                    "Give each a shorter rbac_context (a PUT through the API, or "
                    "ResourceRegistration.update), or delete it."
                ),
                id="scrud_django.W003",
            )
        )
    return found


def check_context_drift(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database default``, and
    ``migrate``): a Warning (``scrud_django.W004``) naming the resources, on
    each migrated database of `databases` (`not_checked` skips the others),
    that have no ``ResourceContext`` row although their content names a
    context a row can hold: written without ``Resource.save()`` (a 0.11 process still
    writing after ``migrate``, ``bulk_create()``). Lists leave them out
    (superusers' lists excepted).

    It runs one anti-join (resources without a row) and reads the content of
    those only. It cannot see a resource whose rows name a context its
    content left (a 0.11 process, or ``QuerySet.update()``, moved it): that
    takes comparing every resource's content with its rows, which
    ``manage.py scrud_sync_contexts --check`` does, too costly for a check
    that every ``migrate`` runs. A database error reading a migrated database
    is reported (`could_not_run`, ``scrud_django.W007``)."""
    from django.db.utils import OperationalError, ProgrammingError

    from scrud_django.models import Resource
    from scrud_django.models.resource import context_rows_of

    found = []
    for alias in databases or ():
        if not_checked(alias):
            continue
        candidates = (
            Resource.objects.using(alias)
            .filter(rbac_context_rows__isnull=True)
            .order_by("pk")
            .values_list("pk", "content")
        )
        try:
            pks = [
                pk for pk, content in candidates.iterator() if context_rows_of(content)
            ]
        except (OperationalError, ProgrammingError) as error:
            found.append(could_not_run("scrud_django.W004", alias, error_text(error)))
            continue
        if not pks:
            continue
        shown = ", ".join(map(str, pks[:20])) + (", ..." if len(pks) > 20 else "")
        found.append(
            checks.Warning(
                f"{len(pks)} resources on database {alias!r} have no "
                f"ResourceContext row although their content names a context (pks "
                f"[{shown}]): they were written without Resource.save() (a 0.11 "
                "process still running after migrate, bulk_create()), and lists "
                "leave them out (superusers' lists excepted).",
                hint=(
                    f"Run manage.py scrud_sync_contexts --database {alias}, which "
                    "also re-syncs resources whose rows name a context they left "
                    "(this check does not see those)."
                ),
                id="scrud_django.W004",
            )
        )
    return found


def check_write_routing(app_configs, **kwargs):
    """An Error (``scrud_django.E004``) when the database router sends writes
    of ``Resource``, ``ResourceType``, ``ResourceContext`` and
    ``ResourceRemoval`` to different aliases (asked without an instance
    hint). ``ResourceRegistration`` writes a resource, its context rows and
    its removal stamps in one transaction, on the ``Resource`` alias, and the
    ``WorkflowPolicy`` lock is taken there: on two
    aliases of one database, a write would wait on its own lock; on two
    databases, the ``Resource.resource_type`` foreign key would cross them.
    Not a database check: it reads the routers only."""
    from django.db import router

    from scrud_django.models import (
        Resource,
        ResourceContext,
        ResourceRemoval,
        ResourceType,
    )

    aliases = {
        model.__name__: router.db_for_write(model)
        for model in (Resource, ResourceType, ResourceContext, ResourceRemoval)
    }
    if len(set(aliases.values())) <= 1:
        return []
    routed = ", ".join(f"{name} -> {alias!r}" for name, alias in aliases.items())
    return [
        checks.Error(
            f"scrud_django's models are written to different databases: {routed}.",
            hint=(
                "Route Resource, ResourceType, ResourceContext and "
                "ResourceRemoval writes to one database alias (DATABASE_ROUTERS), "
                "and migrate all four there."
            ),
            id="scrud_django.E004",
        )
    ]


def check_haystack_adapter(app_configs, **kwargs):
    """A Warning (``scrud_django.W020``) while ``HAYSTACK_SIGNAL_PROCESSOR``
    names the deprecated ``scrud_django.search.OnCommitSignalProcessor``: its
    ``DeprecationWarning`` is hidden by Python's default filters unless
    attributed to ``__main__``, so outside a test run (pytest and
    ``manage.py test`` show it) most adopters would never see it. Imports no
    haystack."""
    from django.conf import settings

    from scrud_django.search_deprecation import PROCESSOR_PATH, deprecation_message

    if getattr(settings, "HAYSTACK_SIGNAL_PROCESSOR", None) != PROCESSOR_PATH:
        return []
    return [
        checks.Warning(
            deprecation_message(PROCESSOR_PATH),
            hint=(
                "Remove HAYSTACK_SIGNAL_PROCESSOR, or point it at haystack's "
                "RealtimeSignalProcessor (or your own) if your own models need "
                "signal indexing; if you query resources through haystack, copy "
                "the adapter first. Or silence this check with "
                'SILENCED_SYSTEM_CHECKS = ["scrud_django.W020"] until you do. '
                'See the README section "Search (deprecated)".'
            ),
            id="scrud_django.W020",
        )
    ]


def check_haystack_index(app_configs, **kwargs):
    """A Warning (``scrud_django.W021``) when haystack is installed and a
    ``HAYSTACK_CONNECTIONS`` entry does not exclude the deprecated
    ``scrud_django.search_indexes.ResourceIndex`` (``EXCLUDED_INDEXES``):
    haystack builds it whenever it loads its indexes (``update_index``,
    ``rebuild_index``, a query, a signal processor handling a save), whatever
    the processor. Independent of ``scrud_django.W020``. Imports no haystack."""
    from django.conf import settings

    from scrud_django.search_deprecation import INDEX_PATH, deprecation_message

    if not apps.is_installed("haystack"):
        return []
    connections = getattr(settings, "HAYSTACK_CONNECTIONS", None) or {}
    aliases = [
        alias
        for alias, connection in connections.items()
        if INDEX_PATH not in (connection.get("EXCLUDED_INDEXES") or ())
    ]
    if not aliases:
        return []
    named = ", ".join(repr(alias) for alias in aliases)
    return [
        checks.Warning(
            deprecation_message(INDEX_PATH),
            hint=(
                f"HAYSTACK_CONNECTIONS entries that do not exclude it: {named}. "
                "If you query resources through haystack, copy the adapter into "
                "your project first; otherwise "
                f'add "EXCLUDED_INDEXES": ["{INDEX_PATH}"] to each (or remove '
                "haystack if nothing else uses it), or silence this check with "
                'SILENCED_SYSTEM_CHECKS = ["scrud_django.W021"] '
                'until you do. See the README section "Search (deprecated)".'
            ),
            id="scrud_django.W021",
        )
    ]


# The isolation level scrud-django's concurrency control is written for: a
# statement sees what other transactions committed before it started, and
# nothing they have not committed (READ UNCOMMITTED would let the workflow
# check read a policy whose write later rolls back on MySQL and MariaDB).
SUPPORTED_ISOLATION_LEVELS = ("read committed",)

# How to ask each backend for the isolation level of a transaction, in order
# (MySQL before 5.7.20 and MariaDB before 11.1 know only ``tx_isolation``).
ISOLATION_QUERIES = {
    "postgresql": ["SHOW transaction_isolation"],
    "mysql": [
        "SELECT @@SESSION.transaction_isolation",
        "SELECT @@SESSION.tx_isolation",
    ],
}


def transaction_isolation(alias):
    """The isolation level of a transaction on database `alias`, in lower
    case with spaces (``"read committed"``), asked inside one (PostgreSQL
    applies ``OPTIONS["isolation_level"]`` per transaction). ``None`` for a
    backend this does not ask (SQLite, which has no such levels) or
    when the level cannot be read."""
    from django.db import DatabaseError, connections, transaction

    connection = connections[alias]
    for sql in ISOLATION_QUERIES.get(connection.vendor, ()):
        try:
            with transaction.atomic(using=alias), connection.cursor() as cursor:
                cursor.execute(sql)
                row = cursor.fetchone()
        except DatabaseError:
            continue
        if row and row[0]:
            return str(row[0]).replace("-", " ").lower()
    return None


def check_isolation_level(app_configs, databases=None, **kwargs):
    """A database check: a Warning (``scrud_django.W002``) when transactions
    on the database scrud-django writes resources to
    (``router.db_for_write(Resource)``), among `databases`, run at any level
    but READ COMMITTED, the supported level. Under it, a write blocked on a row or the
    ``WorkflowPolicy`` lock reads what the writer it waited for committed. On
    PostgreSQL, at REPEATABLE READ or SERIALIZABLE the second of two
    concurrent writes of one resource fails with a serialization error (a
    500). At REPEATABLE READ a conditional POST to a list, and a
    ``WorkflowPolicy`` create, read a snapshot taken before the writer they
    waited for committed, so two with the same ``If-Match``, or two policies
    for one type and context, can both be created; at SERIALIZABLE the
    second of each fails with a serialization error (a 500). MySQL and
    MariaDB at REPEATABLE READ read their snapshot, so the ``WorkflowPolicy``
    uniqueness re-check can miss a concurrent duplicate (SERIALIZABLE is not
    tested there); see ``docs/follow-ups.md#policy-recheck-isolation``.
    At READ UNCOMMITTED, MySQL and MariaDB let those checks read a policy
    that is never committed (PostgreSQL treats it as READ COMMITTED; it is
    warned about all the same). Django's MySQL backend uses READ COMMITTED unless
    ``OPTIONS["isolation_level"]`` says otherwise."""
    from django.db import router

    from scrud_django.models import Resource

    write = router.db_for_write(Resource)
    found = []
    for alias in databases or ():
        if alias != write:
            continue
        level = transaction_isolation(alias)
        if level is None or level in SUPPORTED_ISOLATION_LEVELS:
            continue
        if level == "read uncommitted":
            consequence = (
                "On MySQL or MariaDB the workflow check and the WorkflowPolicy "
                "uniqueness check can read a policy whose write is later rolled "
                "back."
            )
        elif level == "repeatable read":
            consequence = (
                "On PostgreSQL the second of two concurrent writes of one "
                "resource fails with a serialization error (a 500) instead of a "
                "412 or 400, and two POSTs to a list with the same If-Match, or "
                "two WorkflowPolicy resources for one type and context, can both "
                "be created, with no error; on MySQL or MariaDB two "
                "WorkflowPolicy resources can be stored for one type and context."
            )
        else:
            consequence = (
                "On PostgreSQL the second of two concurrent writes of one "
                "resource, of two POSTs to a list with the same If-Match, or of "
                "two WorkflowPolicy resources for one type and context fails "
                "with a serialization error (a 500) instead of a 412 or 400; on "
                "MySQL and MariaDB these writes are not tested at this level."
            )
        found.append(
            checks.Warning(
                f"Transactions on database {alias!r}, where scrud-django writes "
                f"resources, run at {level.upper()}; scrud-django supports READ "
                f"COMMITTED. {consequence}",
                hint=(
                    f'Use READ COMMITTED: leave DATABASES[{alias!r}]["OPTIONS"]'
                    '["isolation_level"] out (or set it to read committed: '
                    'psycopg.IsolationLevel.READ_COMMITTED, or "read committed" '
                    "on MySQL), and keep the server's default isolation level "
                    "at read committed."
                ),
                id="scrud_django.W002",
            )
        )
    return found


def list_filter_errors(patterns, prefix=""):
    """An Error (``scrud_django.E006``) for each view in the URL `patterns`
    (``URLPattern`` and ``URLResolver`` entries, walked recursively) that is a
    ``ResourceViewMixin`` or ``GenericViewMixin`` viewset routed for
    ``list`` without an ``RbacFilter`` among its ``filter_backends``: its
    list answers every request with ``ImproperlyConfigured`` (a 500) rather
    than listing every object."""
    from django.urls import URLPattern, URLResolver

    try:
        import rest_framework  # noqa: F401
    except ModuleNotFoundError as error:
        if error.name != "rest_framework":
            raise
        # Without DRF no route is a DRF viewset. (Only its absence: an import
        # error inside DRF or scrud's DRF modules raises.)
        return []
    from scoped_rbac.filters import RbacFilter

    from scrud_django.drf.mixins import ListValidatorsMixin

    errors = []
    for entry in patterns:
        route = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            errors.extend(list_filter_errors(entry.url_patterns, route))
            continue
        if not isinstance(entry, URLPattern):
            continue
        view_class = getattr(entry.callback, "cls", None)
        actions = getattr(entry.callback, "actions", None) or {}
        if (
            not isinstance(view_class, type)
            or not issubclass(view_class, ListValidatorsMixin)
            or "list" not in actions.values()
        ):
            continue
        backends = getattr(view_class, "filter_backends", ()) or ()
        if any(
            isinstance(backend, type) and issubclass(backend, RbacFilter)
            for backend in backends
        ):
            continue
        errors.append(
            checks.Error(
                f"{view_class.__module__}.{view_class.__qualname__} lists at "
                f"{route!r} without an RBAC filter: every list request would be "
                "ImproperlyConfigured (a 500).",
                hint=(
                    "Put scoped_rbac.filters.RbacFilter (for resources, "
                    "scrud_django.drf.filters.ResourceRbacFilter) in its "
                    "filter_backends."
                ),
                obj=view_class,
                id="scrud_django.E006",
            )
        )
    return errors


def check_list_filters(app_configs, **kwargs):
    """`list_filter_errors` over the project's URLconf (``ROOT_URLCONF``),
    registered with Django's ``urls`` tag, as its own URL checks are."""
    from django.urls import get_resolver

    return list_filter_errors(get_resolver().url_patterns)


def check_api_namespaces(app_configs, **kwargs):
    """An Error (``scrud_django.E010``) for each namespace a scrud ninja API
    names its routes in (``api(urls_namespace=...)``, noted in
    `scrud_django.core.urls.api_namespaces`) that the project's URLconf
    (``ROOT_URLCONF``) includes more than once, as when an app's own
    ``api()`` and ``include("scrud_django.urls")`` both keep the default
    ``"scrud"``. Django reverses the namespace's names within its first
    include only, so every scrudful route of the other API fails (a 500:
    scrudful cannot reverse its HTTP Schema Resource route) and links
    reversed in the namespace point at the first. An API version's
    namespace (``api(label=...)``) included more than once under the
    same full namespace is reported here too, naming the version: its
    links are reversed within that namespace, which Django resolves to the
    first include whichever served the request. A version under several distinct full namespaces
    (``a:scrud-v1`` and ``b:scrud-v1``) is ``scrud_django.E014`` instead,
    so neither condition is reported twice. Registered with Django's
    ``urls`` tag."""
    from django.urls import get_resolver

    from scrud_django.core.urls import api_namespaces
    from scrud_django.core.versions import version_for_namespace

    # Read first: importing the URLconf builds its APIs, which note their
    # namespaces.
    counts = _namespace_counts(get_resolver().url_patterns)
    noted = {namespace for namespace in api_namespaces() if namespace}
    errors = []
    for namespace, count in counts.items():
        short = namespace.rsplit(":", 1)[-1]
        if count < 2:
            continue
        version = version_for_namespace(short)
        if version is not None:
            errors.append(
                checks.Error(
                    f"The URL namespace {namespace!r} of the scrud API version "
                    f"{version.label!r} is included {count} times: Django "
                    "reverses its names within the first include only, so "
                    "every link and HTTP Schema Resource the version reverses "
                    "points at the first include, whichever include served the "
                    "request: a version is served at one location.",
                    hint=(
                        "Include each version's api().urls once; serve another "
                        "location as a version of its own."
                    ),
                    obj=namespace,
                    id="scrud_django.E010",
                )
            )
        elif short in noted:
            errors.append(
                checks.Error(
                    f"The URL namespace {namespace!r} of a scrud API is included "
                    f"{count} times: Django reverses its names within the first "
                    "include only, so the requests of the other API's routes fail "
                    "(500: their HTTP Schema Resource routes cannot be reversed) "
                    "and links point at the first API.",
                    hint=(
                        "Give each scrud_django.ninja.api() its own urls_namespace; "
                        "an app building its own api() in the default namespace "
                        "'scrud' replaces include(\"scrud_django.urls\") rather "
                        "than adding to it."
                    ),
                    obj=namespace,
                    id="scrud_django.E010",
                )
            )
    return errors


def _routed_full_namespaces(counts, short):
    """The full namespaces (``outer:inner``) of `counts` (`_namespace_counts`)
    whose last segment is `short`, sorted."""
    return sorted(full for full in counts if full.rpartition(":")[2] == short)


def check_api_versions(app_configs, **kwargs):
    """An Error (``scrud_django.E014``) for each API version
    (``api(label=...)``, `scrud_django.core.versions.versions`) whose
    namespace the project's URLconf (``ROOT_URLCONF``) routes under two or
    more namespaces (``a:scrud-v1`` and ``b:scrud-v1``: which one its links
    and documents name is undecided), and for each version the URLconf
    declared (built while it imported,
    `scrud_django.ninja.versions.declared_in`) but does not route at all.
    Registered with Django's ``urls`` tag."""
    from django.urls import get_resolver

    from scrud_django.core.versions import versions
    from scrud_django.ninja.versions import declared_in

    resolver = get_resolver()
    # Read first: importing the URLconf builds its versions.
    counts = _namespace_counts(resolver.url_patterns)
    errors = []
    for label, version in versions().items():
        routed = _routed_full_namespaces(counts, version.urls_namespace)
        if len(routed) > 1:
            errors.append(
                checks.Error(
                    f"The API version {label!r} (namespace "
                    f"{version.urls_namespace!r}) is routed under "
                    f"{len(routed)} namespaces, {', '.join(routed)}: a "
                    "version is served at one location, which its links and "
                    "documents name.",
                    hint=(
                        "Include each version's api().urls once; serve "
                        "another location as a version of its own."
                    ),
                    obj=label,
                    id="scrud_django.E014",
                )
            )
        elif not routed and declared_in(label) == resolver.urlconf_name:
            errors.append(
                checks.Error(
                    f"The API version {label!r} (namespace "
                    f"{version.urls_namespace!r}) is declared by the URLconf "
                    "but not routed: none of its routes is served, and no "
                    "link into it reverses.",
                    hint=(
                        "Include the version's api().urls in the URLconf, or "
                        "do not declare it."
                    ),
                    obj=label,
                    id="scrud_django.E014",
                )
            )
    return errors


def check_version_slugs(app_configs, **kwargs):
    """An Error (``scrud_django.E015``) for each slug one API version the
    project's URLconf (``ROOT_URLCONF``) routes serves twice (two of its
    types, a type and an own-model router's prefix, or either and a route
    of scrud's own, ``ninja.api.RESERVED_SLUGS``), and for each type IRI it
    serves under two slugs (`scrud_django.ninja.versions.slug_conflicts`):
    within a version, a slug names one resource and a resource one slug.
    Registered with Django's ``urls`` tag."""
    from django.urls import get_resolver

    from scrud_django.ninja.versions import built_versions, slug_conflicts

    # Read first: importing the URLconf builds its versions.
    counts = _namespace_counts(get_resolver().url_patterns)
    errors = []
    for label, built in built_versions().items():
        if not _routed_full_namespaces(counts, built.scrud_context.urls_namespace):
            continue
        for problem in slug_conflicts(
            built.scrud_specs, built.scrud_declaration.routers
        ):
            errors.append(
                checks.Error(
                    f"In the API version {label!r}, {problem}.",
                    hint=(
                        "Give each type and each router of a version a slug "
                        "of its own, and each type IRI one slug."
                    ),
                    obj=label,
                    id="scrud_django.E015",
                )
            )
    return errors


def _unreversed_type_routes(full, specs):
    """The route names of the types `specs` (each stored type's
    ``<slug>-list`` and ``<slug>-detail``, a computed type's
    ``<slug>-detail``) that do not reverse within the full namespace
    `full` as scrud reverses its links: a list with no arguments, an item
    with its key alone (`full`-qualified, in order)."""
    from django.urls import NoReverseMatch, reverse

    names = []
    for spec in specs:
        kinds = (("list", ()), ("detail", ("key",)))
        if spec.kind != "json":
            kinds = kinds[1:]
        for kind, args in kinds:
            name = f"{full}:{spec.slug}-{kind}"
            try:
                reverse(name, args=args)
            except NoReverseMatch:
                names.append(name)
    return names


def check_version_routes(app_configs, **kwargs):
    """An Error (``scrud_django.E019``) for each API version the project's
    URLconf (``ROOT_URLCONF``) routes under one namespace whose types'
    routes (`scrud_django.ninja.versions.ScrudNinjaAPI.scrud_specs`, the
    built-in and UI types' included) do not all reverse within that full
    namespace as scrud reverses its links (`_unreversed_type_routes`): a
    version mounted under a prefix that captures a path parameter
    (``path("<str:tenant>/v1/", v1.urls)``), say. Within a version a failed
    reverse never falls back to another API's route, so each of its links
    to those routes (``href``, ``Location``, the catalog) would fail (a
    500). A version routed under several namespaces is
    ``scrud_django.E014``'s. The own-model routers' names are the app's and
    are not reversed here. Registered with Django's ``urls`` tag."""
    from django.urls import get_resolver

    from scrud_django.ninja.versions import built_versions

    # Read first: importing the URLconf builds its versions.
    counts = _namespace_counts(get_resolver().url_patterns)
    errors = []
    for label, built in built_versions().items():
        routed = _routed_full_namespaces(counts, built.scrud_context.urls_namespace)
        if len(routed) != 1:
            continue
        (full,) = routed
        missing = _unreversed_type_routes(full, built.scrud_specs)
        if missing:
            errors.append(
                checks.Error(
                    f"The API version {label!r} (namespace {full!r}) does not "
                    f"reverse {len(missing)} of its types' routes as scrud "
                    f"reverses its links ({', '.join(missing)}): within a "
                    "version a failed reverse is an error, so every link to "
                    "them would fail (500).",
                    hint=(
                        "Mount the version under a prefix that captures no "
                        "path parameter: scrud reverses a list with no "
                        "arguments and an item with its key alone."
                    ),
                    obj=label,
                    id="scrud_django.E019",
                )
            )
    return errors


def _property_types(schema):
    """Every property of the JSON Schema `schema` named ``rbac_context``,
    as ``{"a.b": "string"}`` (its dotted path from the body, its JSON
    Schema type, `_json_type`): local ``$ref``s (the root's own, as a
    self-referencing model is written, and under ``allOf``, ``anyOf`` and
    ``oneOf``, as a nested model with a default, or an optional one, is
    written) followed, each once per path. A path reached more than once
    (a union of models) has the types of all of them."""
    found = {}
    for path, kinds in _rbac_contexts(schema, schema, (), ()):
        if path in found:
            kinds = None if None in (kinds, found[path]) else kinds | found[path]
        found[path] = kinds
    return {path: _json_type(kinds) for path, kinds in found.items()}


def schema_rbac_context_placement(schema) -> dict:
    """The ``rbac_context`` placements of the JSON Schema `schema`, as
    ``scrud_django.E018`` compares them (`_property_types`: ``{dotted
    path: JSON type}``); ``ValueError`` when a local ``$ref`` in it
    resolves to nothing, or it cannot be read otherwise."""
    try:
        return _property_types(schema)
    except _UnreadableSchema as error:
        raise ValueError(str(error)) from error
    except Exception as error:  # a backstop, as `_placement`'s
        raise ValueError(
            f"reading it raised {type(error).__name__}: {error}"
        ) from error


def _rbac_contexts(schema, root, path, seen):
    """``(dotted path, _json_types)`` for each ``rbac_context`` property
    of `schema`, under the property path `path`, `seen` the local
    ``$ref``s followed to reach it."""
    for target, refs in _subschemas(schema, root, seen):
        properties = target.get("properties") if isinstance(target, dict) else None
        if not isinstance(properties, dict):
            continue
        for name, sub in properties.items():
            here = (*path, name)
            if name == "rbac_context":
                yield ".".join(here), _json_types(sub, root, ())
            else:
                yield from _rbac_contexts(sub, root, here, refs)


def _json_type(kinds):
    """The JSON types `kinds` (`_json_types`) of an ``rbac_context``, as a
    string comparable across spellings: one type by its name, several as
    their sorted list, so ``["string", "null"]`` and ``anyOf: [{"type":
    "string"}, {"type": "null"}]`` agree; ``"[]"`` for a schema that
    states none (``true``, ``{}``: it admits anything), ``"nothing"`` for
    one that admits no type (``enum: []``, a contradictory ``allOf``)."""
    if kinds is None:
        return "[]"
    if not kinds:
        return "nothing"
    if len(kinds) == 1:
        return next(iter(kinds))
    return str(sorted(kinds))


#: The JSON Schema type of a JSON value (``bool`` before ``int``).
_VALUE_TYPES = (
    (bool, "boolean"),
    (int, "integer"),
    (float, "number"),
    (str, "string"),
    (list, "array"),
    (dict, "object"),
)


def _value_type(value):
    if value is None:
        return "null"
    for kind, name in _VALUE_TYPES:
        if isinstance(value, kind):
            return name
    return type(value).__name__


def _json_types(sub, root, seen):
    """The set of JSON types the schema `sub` admits, ``None`` when it
    states none: its ``type``; else those of its ``enum`` (or ``const``)
    values, as an Enum without a ``type`` is written; else what its local
    ``$ref`` (an Enum field: ``{"$ref": "#/$defs/Team"}``) and its
    ``allOf`` subschemas all admit, and what any of its ``anyOf`` or
    ``oneOf`` options admits (an optional one: ``anyOf: [{"$ref": ...},
    {"type": "null"}]``). Raises `_UnreadableSchema` for a local ``$ref``
    that resolves to nothing. The schema ``false`` admits nothing (the
    empty set), ``true`` anything."""
    if sub is False:
        return frozenset()
    if not isinstance(sub, dict):
        return None
    kind = sub.get("type")
    if kind is not None:
        listed = kind if isinstance(kind, list) else [kind]
        return frozenset(str(option) for option in listed)
    if isinstance(sub.get("enum"), list):
        return frozenset(_value_type(value) for value in sub["enum"])
    if "const" in sub:
        return frozenset([_value_type(sub["const"])])
    every = []
    ref = sub.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/") and ref not in seen:
        every.append(_json_types(_pointed(root, ref), root, (*seen, ref)))
    every.extend(_json_types(part, root, seen) for part in _listed(sub.get("allOf")))
    options = [
        _json_types(option, root, seen)
        for keyword in ("anyOf", "oneOf")
        for option in _listed(sub.get(keyword))
    ]
    if options and None not in options:
        every.append(frozenset().union(*options))
    stated = [kinds for kinds in every if kinds is not None]
    return frozenset.intersection(*stated) if stated else None


def _listed(value):
    """`value` when it is a list (a keyword's subschemas), else nothing."""
    return value if isinstance(value, list) else ()


class _UncalledDocument(Exception):
    """A document callable that raised a database error (a ``DatabaseError``,
    a table ``migrate`` has not created yet, or an ``InterfaceError``, a
    closed or unusable connection) when called; its message names the
    exception."""


class _UnreadableSchema(Exception):
    """A document the check cannot read; its message says why. `hint`
    says what to fix."""

    hint = (
        "Register a JSON Schema (a dict, its JSON text, or a callable "
        "returning one that does not need the database)."
    )

    def __init__(self, message, hint=None):
        super().__init__(message)
        if hint is not None:
            self.hint = hint


#: A JSON Pointer token indexing a list (RFC 6901: no leading zero).
_INDEX = re.compile(r"0|[1-9][0-9]*")


def _pointed(root, ref):
    """What the local ``$ref`` `ref` (``#/...``, a JSON Pointer in a URI
    fragment, percent-decoded first: RFC 6901 section 6) points at in
    `root`: a part indexes an object by key and a list by position (a
    keyword's subschemas: ``#/allOf/0``, ``#/prefixItems/1``). Raises
    `_UnreadableSchema` when it points at nothing."""
    target = root
    for part in unquote(ref[2:]).split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict) and part in target:
            target = target[part]
        elif (
            isinstance(target, list)
            and _INDEX.fullmatch(part)
            and int(part) < len(target)
        ):
            target = target[int(part)]
        else:
            raise _UnreadableSchema(
                f"its $ref {ref!r} resolves to nothing",
                hint=(
                    "Fix the $ref so it points at a definition in the same document."
                ),
            )
    return target


def _subschemas(sub, root, seen):
    """`sub` and what it names by a local ``$ref`` or wraps in ``allOf``,
    ``anyOf`` or ``oneOf``, as ``(schema, refs followed)``. A subschema
    that is not an object (``true``, ``false``) names nothing. Raises
    `_UnreadableSchema` for a local ``$ref`` that resolves to nothing: it
    could hide an ``rbac_context``."""
    yield sub, seen
    if not isinstance(sub, dict):
        return
    ref = sub.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/") and ref not in seen:
        target = _pointed(root, ref)
        yield from _subschemas(target, root, (*seen, ref))
    for keyword in ("allOf", "anyOf", "oneOf"):
        for wrapped in _listed(sub.get(keyword)):
            yield from _subschemas(wrapped, root, seen)


def _describe_placement(found):
    return ", ".join(f"{path} ({kind})" for path, kind in sorted(found.items())) or (
        "none"
    )


def _savepoint():
    """A savepoint for a document callable's database error, taken only when
    the default database's connection is already in an atomic block (a
    failed statement on PostgreSQL leaves that block aborted for the next
    query, and a savepoint rolls back to before it); else no wrapper, so a
    callable that touches no database opens no connection. A callable that
    queries another database alias is not wrapped."""
    connection = connections[DEFAULT_DB_ALIAS]
    if connection.in_atomic_block:
        return transaction.atomic(using=connection.alias)
    return contextlib.nullcontext()


def _placement(document):
    """The ``rbac_context`` placements of `document`; raises
    `_UncalledDocument` when it is a callable that raises a database error
    (``DatabaseError`` or ``InterfaceError``; inside an atomic block it is
    called under a savepoint, `_savepoint`),
    `_UnreadableSchema` when it is a callable that raises anything else, or
    when what it is (or returns) cannot be read as a JSON Schema."""
    from scrud_django.core import documents

    if isinstance(document, type):
        raise _UnreadableSchema(
            f"it is the class {document.__name__}, not a schema or a callable "
            f"returning one (pass {document.__name__}.model_json_schema)"
        )
    if callable(document):
        try:
            with _savepoint():
                document = document()
        except (DatabaseError, InterfaceError) as error:
            raise _UncalledDocument(f"{type(error).__name__}: {error}") from error
        except Exception as error:
            raise _UnreadableSchema(
                f"calling it raised {type(error).__name__}: {error}",
                hint="Fix the callable so that it returns the JSON Schema.",
            ) from error
    try:
        schema = documents.resolved(document)
    except Exception as error:
        raise _UnreadableSchema(
            f"parsing it raised {type(error).__name__}: {error}"
        ) from error
    if not isinstance(schema, dict):
        raise _UnreadableSchema(
            f"it is a {type(schema).__name__}, not a JSON Schema object"
        )
    try:
        return _property_types(schema)
    except _UnreadableSchema:
        raise
    except Exception as error:  # a backstop: a check never crashes
        raise _UnreadableSchema(
            f"reading it raised {type(error).__name__}: {error}"
        ) from error


def rbac_context_placements(routed, problems=None):
    """For each type IRI, the ``rbac_context`` placements
    (`_property_types`) of the input schema (else schema) of each of the
    versions in `routed` that registered one: ``{iri: {label: {path:
    type}}}``. A document that cannot be read is left out and appended to
    `problems` as ``(iri, label, error)`` (an `_UncalledDocument` or an
    `_UnreadableSchema`); without `problems` it raises that error."""
    from scrud_django.core import documents

    result = {}
    for iri in documents.registered_iris():
        placed = {}
        for label, registered in documents.versions_documents(iri).items():
            document = registered.input_schema or registered.schema
            if label in routed and document is not None:
                try:
                    placed[label] = _placement(document)
                except (_UncalledDocument, _UnreadableSchema) as error:
                    if problems is None:
                        raise
                    problems.append((iri, label, error))
        if placed:
            result[iri] = placed
    return result


def check_rbac_context_versions(app_configs, **kwargs):
    """An Error (``scrud_django.E018``) for each own-model or computed type
    IRI that the API versions the project's URLconf (``ROOT_URLCONF``)
    routes serve with ``rbac_context`` at different places, or of different
    JSON Schema types, in their input schemas
    (``ApiContext.register_documents(..., input_schema=...)``, else their
    ``schema``; a computed type's ``schema_func``): a grant's condition
    reads the body's fields, and ``rbac_context`` is the one every version
    names alike, so one grant answers alike whichever version carries a
    request.
    A nullable ``rbac_context`` (``str | None``, whose type is the list
    of its options) is a different type from a plain string; an Enum's
    type is its JSON type (a ``str`` Enum is a string). The fields a CEL
    condition reads are not checked statically. Registered with Django's
    ``urls`` tag.

    The check calls document callables, each under a savepoint when the
    default connection is in an atomic block (`_savepoint`); a callable
    querying another database alias is not wrapped. One that raises a
    database error (``django.db.DatabaseError``, as a callable querying a
    table ``migrate`` has not created yet does; or ``InterfaceError``,
    which sits beside it under ``django.db.Error``; a lasting error on a
    migrated database too, follow-up ``w011-lasting-database-error``) is a
    Warning (``scrud_django.W011``), not an Error, naming the type, the
    version and the exception: that version is left out of the comparison. One that
    raises anything else, and a document that is (or a callable returns)
    something other than a readable JSON Schema, is an E018."""
    from django.urls import get_resolver

    from scrud_django.ninja.versions import built_versions

    # Read first: importing the URLconf builds its versions.
    counts = _namespace_counts(get_resolver().url_patterns)
    routed = {
        label
        for label, built in built_versions().items()
        if _routed_full_namespaces(counts, built.scrud_context.urls_namespace)
    }
    errors = []
    problems = []
    placements = rbac_context_placements(routed, problems)
    for iri, label, error in problems:
        if isinstance(error, _UncalledDocument):
            errors.append(
                checks.Warning(
                    f"Calling the input schema (or schema) callable of the "
                    f"type {iri} in the API version {label!r} raised the "
                    f"database error {error}, "
                    "so its rbac_context placement was not compared with "
                    "the other versions'.",
                    hint=(
                        "scrud_django.E018 could not compare this version. "
                        "Make the callable answer without the database (or "
                        "register the schema itself), or run the checks "
                        "again once what it reads exists."
                    ),
                    obj=iri,
                    id="scrud_django.W011",
                )
            )
            continue
        errors.append(
            checks.Error(
                f"The input schema (or schema) of the type {iri} in the API "
                f"version {label!r} cannot be read, so its rbac_context "
                f"placement cannot be checked: {error}.",
                hint=error.hint,
                obj=iri,
                id="scrud_django.E018",
            )
        )
    for iri, placed in placements.items():
        if len({tuple(sorted(found.items())) for found in placed.values()}) < 2:
            continue

        labels = list(placed)
        names = ", ".join(f"'{label}'" for label in labels[:-1])
        errors.append(
            checks.Error(
                f"The type {iri} is served by the API versions {names} and "
                f"'{labels[-1]}' with rbac_context at different places or "
                "types in their input schemas ("
                + "; ".join(
                    f"'{label}': {_describe_placement(placed[label])}"
                    for label in labels
                )
                + "): a grant's condition reads the same fields in every "
                "version, so one grant would answer differently.",
                hint=(
                    "Keep rbac_context at the top of every version's input, "
                    "with the same type."
                ),
                obj=iri,
                id="scrud_django.E018",
            )
        )
    return errors


def check_stored_type_versions(app_configs, **kwargs):
    """An Error (``scrud_django.E016``) for each stored type the API
    versions the project's URLconf (``ROOT_URLCONF``) routes serve with
    different specs (their hooks, ``TypeOptions``, or the schema and
    context functions and other arguments it is stored with;
    `scrud_django.ninja.versions.representation_conflicts`): a stored
    type's representation is its stored document, one row whichever version
    writes it, so a version may serve it under a slug of its own, include
    it or omit it, nothing else; nor may another version serve its IRI as a
    computed type. The registration already refuses both, a stored type's
    spec differing from the one the process registered first and a type
    IRI registered both as a stored and as a computed type, whoever
    registers them, unversioned APIs included (``ImproperlyConfigured``,
    `scrud_django.registration.TypeSpec.register`): this reports them only
    between versions built with that check bypassed. Registered with
    Django's ``urls`` tag."""
    from django.urls import get_resolver

    from scrud_django.ninja.versions import built_versions, representation_conflicts

    # Read first: importing the URLconf builds its versions.
    counts = _namespace_counts(get_resolver().url_patterns)
    served = {
        label: built.scrud_specs
        for label, built in built_versions().items()
        if _routed_full_namespaces(counts, built.scrud_context.urls_namespace)
    }
    return [
        checks.Error(
            f"{problem[:1].upper()}{problem[1:]}: a stored type's "
            "representation is its stored document, the same in every "
            "version.",
            hint=(
                "Serve one spec of a stored type in every version "
                "(spec.with_slug(...) serves it under another slug; a hook "
                "bound to an object needs the same object, or one equal to "
                "it by an __eq__ of its own), or give the new "
                "representation (a changed spec, a computed type or an "
                "own-model router) a type IRI of its own."
            ),
            id="scrud_django.E016",
        )
        for problem in representation_conflicts(served)
    ]


def _versions_named(labels):
    """`labels` (API version labels, ``None`` for an unversioned API) as a
    phrase: ``'a' and 'b'``, ``'a', 'b' and 'c'``."""
    names = ["an unversioned API" if label is None else repr(label) for label in labels]
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def check_governed_versions(app_configs, **kwargs):
    """An Error (``scrud_django.E017``) for each own model registered for
    the workflow (``scrud_django.ninja.workflow_check``) by several API
    versions with different states: different ``state_of`` callables (or
    ``schema_out`` classes, each version's representation) or
    ``contexts_for`` (`scrud_django.core.transitions.state_conflicts`).
    A model served by several versions is one resource with one state
    machine: the first registration governs it, and a version checking its
    writes on another state would decide a transition differently.
    Process-wide, as the registry of governed models is (not only the
    versions the URLconf routes): every save of the model is logged against
    the governing state. Registered with Django's ``urls`` tag."""
    from django.urls import get_resolver

    from scrud_django.core.transitions import state_conflicts

    # Read first: importing the URLconf builds its versions, which govern
    # their models.
    get_resolver().url_patterns  # noqa: B018
    return [
        checks.Error(
            f"{model._meta.label} is served by the API versions "
            f"{_versions_named(labels)} without one explicit state_of: each "
            "registers its own workflow state (state_of or schema_out, or "
            "contexts_for), so a transition would be decided differently "
            "by the version carrying the write. The first, "
            f"{_versions_named(labels[:1])}, governs it.",
            hint=(
                "Pass every version's workflow_check the same state_of, over "
                "the model's fields and defined once (or the same schema_out "
                "class), and the same contexts_for."
            ),
            obj=model,
            id="scrud_django.E017",
        )
        for model, labels in state_conflicts()
    ]


#: The routes of the built-in types the links of a DRF-registered type
#: reverse by bare name (its schema and context), which
#: ``scrud_django.drf.urls`` routes.
DRF_BUILT_IN_ROUTES = ("json-schema-detail", "json-ld-detail")


def check_drf_registrations_routed(app_configs, **kwargs):
    """An Error (``scrud_django.E011``) when the project's URLconf
    (``ROOT_URLCONF``) routes types registered for DRF
    (``registration.json_resource_type``, whose routes are named outside any
    namespace, `scrud_django.core.urls.api_slugs` of ``None``) but not the
    DRF routes of the built-in types their links reverse by bare name
    (`DRF_BUILT_IN_ROUTES`): an upgrade's ``include("scrud_django.urls")``,
    the ninja API since 0.17.0, beside ``registration.resource_types(...)``.
    Every request of those types would fail (500, ``NoReverseMatch``).
    Registered with Django's ``urls`` tag."""
    from django.urls import NoReverseMatch, get_resolver, reverse

    from scrud_django.core.urls import api_slugs

    def reverses(name, args):
        try:
            reverse(name, args=args)
        except NoReverseMatch:
            return False
        return True

    # Read first: importing the URLconf runs its registrations, which note
    # their routes.
    get_resolver().url_patterns  # noqa: B018
    routed = [
        slug
        for slug in api_slugs(namespace=None)
        if reverses(f"{slug}-list", ()) or reverses(f"{slug}-detail", ("key",))
    ]
    missing = [name for name in DRF_BUILT_IN_ROUTES if not reverses(name, ("key",))]
    if not routed or not missing:
        return []
    return [
        checks.Error(
            f"The URLconf routes types registered for DRF ({', '.join(routed)}) "
            f"but not the DRF routes {', '.join(missing)} their links reverse: "
            "every request of those types would fail (500, NoReverseMatch). "
            'include("scrud_django.urls") serves the ninja API since 0.17.0.',
            hint=(
                'Include "scrud_django.drf.urls" in place of "scrud_django.urls" '
                "(with the drf extra), or move the types to "
                "scrud_django.ninja.api(types=[registration."
                "json_resource_type_spec(...)]) and include that API instead."
            ),
            id="scrud_django.E011",
        )
    ]


def routed_api_namespaces():
    """The namespaces of the scrud ninja APIs the project's URLconf
    (``ROOT_URLCONF``) routes: each namespace it includes (qualified by the
    namespaces it is nested in, ``outer:inner``) whose own name a scrud
    ``api()`` named its routes in (`scrud_django.core.urls.api_namespaces`),
    sorted."""
    from django.urls import get_resolver

    from scrud_django.core.urls import api_namespaces

    # Read first: importing the URLconf builds its APIs, which note their
    # namespaces.
    counts = _namespace_counts(get_resolver().url_patterns)
    noted = {namespace for namespace in api_namespaces() if namespace}
    return sorted(
        namespace for namespace in counts if namespace.rsplit(":", 1)[-1] in noted
    )


#: DRF's own ``DEFAULT_AUTHENTICATION_CLASSES``: the session's user, then
#: Basic. A project that leaves them, or sets them again, is not warned
#: (`check_drf_settings_on_ninja`).
DRF_DEFAULT_AUTHENTICATION = frozenset(
    {
        "rest_framework.authentication.SessionAuthentication",
        "rest_framework.authentication.BasicAuthentication",
    }
)


def _dotted_path(value):
    """The dotted path of `value`, an entry of a DRF class setting: itself
    when a ``str``, else its module and qualified name."""
    if isinstance(value, str):
        return value
    return f"{value.__module__}.{value.__qualname__}"


def check_drf_settings_on_ninja(app_configs, **kwargs):
    """A Warning (``scrud_django.W008``) for each ``REST_FRAMEWORK`` setting
    that changed what scrud's DRF routes did but that a scrud ninja API the
    project's URLconf (``ROOT_URLCONF``) routes (`routed_api_namespaces`,
    as ``include("scrud_django.urls")`` does since 0.17.0) does not read:

    - ``DEFAULT_THROTTLE_CLASSES`` (not empty): the ninja API is not rate
      limited;
    - ``DEFAULT_AUTHENTICATION_CLASSES`` other than DRF's own pair
      (`DRF_DEFAULT_AUTHENTICATION`) while ``SCOPED_RBAC["NINJA_USER"]`` is
      unset: their clients (a token's, Basic's) are anonymous on ninja,
      which reads the session's user instead, so a token-only API accepts
      session cookies.

    Registered with Django's ``urls`` and ``security`` tags."""
    from django.conf import settings

    rest_framework = getattr(settings, "REST_FRAMEWORK", None)
    if not isinstance(rest_framework, dict):
        return []
    throttled = bool(rest_framework.get("DEFAULT_THROTTLE_CLASSES"))
    authentication = rest_framework.get("DEFAULT_AUTHENTICATION_CLASSES")
    scoped_rbac = getattr(settings, "SCOPED_RBAC", None) or {}
    authenticated_otherwise = (
        authentication is not None
        and {_dotted_path(entry) for entry in authentication}
        != DRF_DEFAULT_AUTHENTICATION
        and scoped_rbac.get("NINJA_USER") is None
    )
    if not (throttled or authenticated_otherwise):
        return []
    routed = routed_api_namespaces()
    if not routed:
        return []
    api = f"the scrud ninja API (namespace {', '.join(map(repr, routed))})"
    found = []
    if throttled:
        found.append(
            checks.Warning(
                "REST_FRAMEWORK sets DEFAULT_THROTTLE_CLASSES, which "
                f"{api} does not read: its requests are not rate limited.",
                hint=(
                    "Build your own scrud_django.ninja.api(types=[...], "
                    "throttle=[...]) with ninja's throttles (ninja.throttling) in "
                    'place of include("scrud_django.urls"), or stay on DRF '
                    '(include "scrud_django.drf.urls", with the drf extra). '
                    "Silence scrud_django.W008 once the API has its own throttles."
                ),
                id="scrud_django.W008",
            )
        )
    if authenticated_otherwise:
        found.append(
            checks.Warning(
                "REST_FRAMEWORK sets DEFAULT_AUTHENTICATION_CLASSES, which "
                f"{api} does not run: it reads the session's user, so their "
                "clients (a token's, Basic's) are anonymous there, and a "
                "session cookie authenticates where they accepted none.",
                hint=(
                    'Set SCOPED_RBAC["NINJA_USER"] = '
                    '"scrud_django.drf.auth.drf_user" (with the drf extra), which '
                    "runs them on each ninja request, or stay on DRF (include "
                    '"scrud_django.drf.urls").'
                ),
                id="scrud_django.W008",
            )
        )
    return found


def check_base_url_for_ninja(app_configs, **kwargs):
    """A Warning (``scrud_django.W009``) when the project's URLconf
    (``ROOT_URLCONF``) routes a scrud ninja API (`routed_api_namespaces`)
    and ``SCRUDFUL["BASE_URL"]`` is unset: scrudful builds a route's HTTP
    Schema Resource without a request, so the HSRs whose links are relative
    (those of every type's routes and of scoped-rbac's role routes) fail
    (500, ninja's ``ConfigError``), as a DRF project's do without
    scrudful's HSR route (``scrudful.E003``). A ``SCRUDFUL`` that is not a
    mapping is left to scrudful, which refuses it on each request.
    Registered with Django's ``urls`` tag."""
    from collections.abc import Mapping

    from django.conf import settings

    scrudful = getattr(settings, "SCRUDFUL", {})
    if not isinstance(scrudful, Mapping) or scrudful.get("BASE_URL") is not None:
        return []
    routed = routed_api_namespaces()
    if not routed:
        return []
    named = ", ".join(repr(namespace) for namespace in routed)
    return [
        checks.Warning(
            'SCRUDFUL["BASE_URL"] is unset, and the URLconf routes the scrud '
            f"ninja API (namespace {named}): scrudful builds an HTTP Schema "
            "Resource without a request, so those of its types' and role "
            "routes, whose links are relative, fail (500, ConfigError).",
            hint=(
                'Set SCRUDFUL = {"BASE_URL": "https://api.example.com"}, the URL '
                "the API is served at."
            ),
            id="scrud_django.W009",
        )
    ]


ACTIONS_HINT = (
    "Each entry of a mapping SCRUD_WORKFLOW_ACTIONS names maps a type URI to "
    "{'on_save': callable, 'on_delete': callable, 'on_transition': {name: "
    "callable}} (any key may be left out, or given None: no action)."
)


def check_on_transition(type_uri, transitions):
    """The ``scrud_django.E012`` errors of `type_uri`'s ``on_transition``
    entry: not a mapping, a key that is not a string, a value neither
    callable nor ``None``, or a ``__``-prefixed key that is not one of the
    reserved transitions a write reports."""
    from collections.abc import Mapping

    from scrud_django.workflow import (
        INITIALIZE,
        OVERRIDE,
        RESERVED_TRANSITION_PREFIX,
        SAME_STATE,
    )

    hint = (
        "on_transition maps a transition's name to a callable (or None): "
        f"{INITIALIZE!r}, {SAME_STATE!r} and {OVERRIDE!r} are the reserved "
        "names it may use."
    )

    def error(message):
        return checks.Error(
            f"SCRUD_WORKFLOW_ACTIONS: the on_transition entry for {type_uri!r} "
            f"{message}",
            hint=hint,
            obj=type_uri,
            id="scrud_django.E012",
        )

    if not isinstance(transitions, Mapping):
        return [error(f"is {transitions!r}, not a mapping: no action runs.")]
    found = []
    for name, action in transitions.items():
        if not isinstance(name, str):
            found.append(error(f"has the key {name!r}, which is not a string."))
        elif name.startswith(RESERVED_TRANSITION_PREFIX) and name not in (
            INITIALIZE,
            SAME_STATE,
            OVERRIDE,
        ):
            found.append(
                error(f"has the key {name!r}, a reserved name that is never taken.")
            )
        elif action is not None and not callable(action):
            found.append(
                error(
                    f"has {action!r} for {name!r}, which is not callable: it never runs."
                )
            )
    return found


def check_workflow_actions(app_configs, **kwargs):
    """The entries of ``SCRUD_WORKFLOW_ACTIONS``, as `workflow_actions` merges
    them (read afresh, not as ``ScrudSignalProcessor`` keeps them loaded).
    At write time a bad entry runs no action and is logged on the
    ``scrud_django.workflow_actions`` logger at every write of its type;
    this reports it before that:

    - ``scrud_django.E007`` for a type whose entry is not a mapping, or for a
      setting that cannot be loaded at all (``ScrudConfig.ready()`` refuses
      that at startup, so only a setting changed since gets here);
    - ``scrud_django.E008`` for a key other than ``on_save``,
      ``on_delete`` and ``on_transition`` (a misspelled one runs nothing);
    - ``scrud_django.E009`` for a value that is neither callable nor ``None``
      (a dotted path is not imported);
    - ``scrud_django.E012`` for an ``on_transition`` entry, other than
      ``None`` (no action), that is not a mapping of transition name to
      callable (or ``None``), or names a
      reserved ``__`` transition other than ``__INITIALIZE__``,
      ``__SAME_STATE__`` and ``__OVERRIDE__``.

    Whether each type is registered takes the database:
    `check_workflow_action_types` (``scrud_django.W006``)."""
    from collections.abc import Mapping

    from django.core.exceptions import ImproperlyConfigured

    from scrud_django.conf import WORKFLOW_ACTION_KINDS, workflow_actions

    try:
        all_actions = workflow_actions()
    except (ImproperlyConfigured, ImportError) as error:
        return [
            checks.Error(
                f"SCRUD_WORKFLOW_ACTIONS cannot be loaded: {error}",
                hint=ACTIONS_HINT,
                id="scrud_django.E007",
            )
        ]
    found = []
    allowed = ", ".join(map(repr, WORKFLOW_ACTION_KINDS))
    for type_uri, entry in all_actions.items():
        if not isinstance(entry, Mapping):
            found.append(
                checks.Error(
                    f"SCRUD_WORKFLOW_ACTIONS: the entry for {type_uri!r} is "
                    f"{entry!r}, not a mapping: no action runs for its writes.",
                    hint=ACTIONS_HINT,
                    obj=type_uri,
                    id="scrud_django.E007",
                )
            )
            continue
        for key, action in entry.items():
            if key not in WORKFLOW_ACTION_KINDS:
                found.append(
                    checks.Error(
                        f"SCRUD_WORKFLOW_ACTIONS: the entry for {type_uri!r} has "
                        f"the unknown key {key!r}, which never runs.",
                        hint=f"Its keys must be among {allowed}.",
                        obj=type_uri,
                        id="scrud_django.E008",
                    )
                )
            elif key == "on_transition":
                # None is no action, as for every key (and at write time).
                if action is not None:
                    found.extend(check_on_transition(type_uri, action))
            elif action is not None and not callable(action):
                found.append(
                    checks.Error(
                        f"SCRUD_WORKFLOW_ACTIONS: the {key} action for "
                        f"{type_uri!r} is {action!r}, which is not callable: "
                        "it never runs.",
                        hint=(
                            "Give the function itself (import it in the module "
                            "of the mapping), not its dotted path."
                        ),
                        obj=type_uri,
                        id="scrud_django.E009",
                    )
                )
    return found


def check_workflow_action_types(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database <alias>``, and
    ``migrate``): a Warning (``scrud_django.W006``) for each type URI in
    ``SCRUD_WORKFLOW_ACTIONS`` that is not a registered resource type on the
    database ``ResourceType`` is written to (``router.db_for_write``), if it
    is among `databases`, migrated and holds the tables (`not_checked`): a
    misspelled type URI runs nothing. A type URI an app's own model is
    governed as (`scrud_django.core.transitions.governed_type_iris`) is not
    reported: its actions run for that model's writes. Resource types are
    registered, and own models governed (``scrud_django.ninja.workflow_check``,
    at the import of the module of an app's router), when the URLconf is
    imported, which this does first (as Django's URL checks do).
    A setting that cannot be loaded is `check_workflow_actions`'s to
    report. A URLconf that cannot be imported, or a database error reading
    the migrated database, is reported (`could_not_run`,
    ``scrud_django.W007``)."""
    from django.core.exceptions import ImproperlyConfigured
    from django.db import router
    from django.db.utils import OperationalError, ProgrammingError
    from django.urls import get_resolver

    from scrud_django.conf import workflow_actions
    from scrud_django.core.transitions import governed_type_iris
    from scrud_django.models import ResourceType

    alias = router.db_for_write(ResourceType)
    if alias not in (databases or ()) or not_checked(alias):
        return []
    try:
        type_uris = list(workflow_actions())
    except (ImproperlyConfigured, ImportError):
        return []
    try:
        get_resolver().url_patterns  # noqa: B018 (registers the types)
    except Exception as error:  # noqa: BLE001
        return [
            could_not_run(
                "scrud_django.W006",
                alias,
                f"the URLconf could not be imported: {error_text(error)}",
                hint=(
                    "Fix the URLconf (ROOT_URLCONF), which registers the resource "
                    f"types, and run manage.py check --database {alias} again."
                ),
            )
        ]
    try:
        registered = set(
            ResourceType.objects.using(alias).values_list("type_uri", flat=True)
        )
    except (OperationalError, ProgrammingError) as error:
        return [could_not_run("scrud_django.W006", alias, error_text(error))]
    registered |= governed_type_iris()
    return [
        checks.Warning(
            f"SCRUD_WORKFLOW_ACTIONS has actions for {type_uri!r}, which is not a "
            f"resource type registered on database {alias!r} nor the IRI of a "
            "governed model: they never run.",
            hint=(
                "Fix the type URI (it is the resource type's type_uri, as "
                "registered with ResourceTypeRegistration, or the IRI a model "
                "is governed as with workflow_check), or remove the entry."
            ),
            obj=type_uri,
            id="scrud_django.W006",
        )
        for type_uri in type_uris
        if type_uri not in registered
    ]


def check_code_claims_under_families(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database <alias>``, and
    ``migrate``): a Warning (``scrud_django.W012``) for each type IRI that
    code claims (`scrud_django.registration.claimed_iris`) and that falls
    under the prefix of a stored ``TypeFamily``, naming both, on each
    migrated database of `databases` (`not_checked` skips the others). A
    family may not cover a code-claimed IRI when it is written, so this
    reports a family stored before the code began to claim the IRI: the
    code's type is served by its own routes, and the family router never
    serves that IRI. A URLconf that cannot be imported is
    `check_workflow_action_types`'s to report (``scrud_django.W006``); a
    database error reading a migrated database is reported
    (`could_not_run`, ``scrud_django.W007``)."""
    from django.db import DatabaseError
    from django.urls import get_resolver

    from scrud_django.core.families import _stored_families
    from scrud_django.registration import claimed_iris

    try:
        get_resolver().url_patterns  # noqa: B018 (registers the types)
    except Exception:  # noqa: BLE001
        pass
    found = []
    for alias in databases or ():
        if not_checked(alias):
            continue
        try:
            prefixes = sorted(_stored_families(alias))
        except DatabaseError as error:
            found.append(could_not_run("scrud_django.W012", alias, error_text(error)))
            continue
        for iri in sorted(claimed_iris()):
            for prefix in prefixes:
                if iri.startswith(prefix):
                    found.append(
                        checks.Warning(
                            f"The type IRI {iri!r}, claimed by code, falls under "
                            f"the stored type family {prefix!r} on database "
                            f"{alias!r}: the family router never serves it (the "
                            "code's own routes do).",
                            hint=(
                                "Delete the family or give it a prefix that does "
                                "not cover the IRI, or move the code's type to "
                                "another IRI."
                            ),
                            obj=iri,
                            id="scrud_django.W012",
                        )
                    )
    return found


def check_request_fields_hook(app_configs, **kwargs):
    """An Error (``scrud_django.E020``) when scoped-rbac's
    ``SCOPED_RBAC["REQUEST_FIELDS"]`` hook is not scrud's
    (``scrud_django.core.facts.request_fields``) nor one marked as extending
    it (``extends = True``, which ``request_fields`` carries, and which
    trusts the hook to call scrud's): grant conditions would then read none
    of the operation's facts (``action``, ``stored``, ``proposed``,
    ``prior_states``, ``transition``), and a content or body field of one
    of those names would be read in its place, so a body could set a fact.
    Left unset, the hook is scrud's (`scrud_django.apps`, which installs it
    as scoped-rbac's default). A hook that cannot be imported is left to
    scoped-rbac, which fails on the first condition evaluated."""
    from scoped_rbac.conf import request_fields_hook

    try:
        hook = request_fields_hook()
    except Exception:  # an import error: scoped-rbac's to report
        return []
    if getattr(hook, "extends", False) is True:
        return []
    return [
        checks.Error(
            'SCOPED_RBAC["REQUEST_FIELDS"] is not scrud-django\'s hook nor one '
            "extending it: grant conditions would read none of the operation's "
            "facts (action, stored, proposed, prior_states, transition), and a "
            "resource's or a request body's field of one of those names would be "
            "read in its place.",
            hint=(
                'Leave SCOPED_RBAC["REQUEST_FIELDS"] unset (scrud-django installs '
                "its hook), set it to "
                '"scrud_django.core.facts.request_fields", or to a hook of your '
                "own that calls it, extends what it returns and sets "
                "extends = True on itself."
            ),
            obj=hook,
            id="scrud_django.E020",
        )
    ]


def check_reserved_fact_names(app_configs, **kwargs):
    """A Warning (``scrud_django.W013``) for each type registered by code
    whose JSON Schema names, among its top-level ``properties``, one of the
    names of the operation's facts (`scrud_django.core.facts.RESERVED_NAMES`),
    naming the type IRI and the property: a grant condition reads the fact
    in its place, never the resource's field. Stored ``TypeDefinition``s
    are refused at write time instead
    (`scrud_django.core.type_definitions.prepare_definition_write`)."""
    from scrud_django.core.facts import RESERVED_NAMES
    from scrud_django.registration import code_declared_schemas

    found = []
    for iri, schema in sorted(code_declared_schemas().items()):
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            continue
        for name in sorted(RESERVED_NAMES.intersection(properties)):
            found.append(
                checks.Warning(
                    f"The type {iri!r} declares the property {name!r}, which "
                    "is reserved for grant conditions: a condition reads the "
                    f"operation's fact {name!r} there, never the resource's "
                    "field.",
                    hint=f"Rename the property {name!r}.",
                    obj=iri,
                    id="scrud_django.W013",
                )
            )
    return found


def check_role_workflow_references(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database <alias>``, and
    ``migrate``): a Warning (``scrud_django.W023``) for each
    ``scrud_workflow`` grant of a stored role whose ``policy``
    (`scrud_django.core.flows.reference_problem`) is not a workflow URN nor
    a relative URI (``null`` included), names no ``WorkflowPolicy``, names one not in the
    domain form, or one whose domain does not cover the grant's type: the
    grant allows nothing. Role writes are scoped-rbac's, which cannot
    refuse them, so this reports them. Run on the database ``Resource`` is
    written to (``router.db_for_write``), if it is among `databases`,
    migrated and holds the tables (`not_checked`); the roles are read where
    scoped-rbac reads them. A role whose definition fails scoped-rbac's
    check grants nothing and is not reported. A database error is reported
    (`could_not_run`, ``scrud_django.W007``)."""
    from django.db import router
    from scoped_rbac.definitions import checked_policy
    from scoped_rbac.models import Role

    from scrud_django.core.flows import (
        WORKFLOW_OPERATOR,
        grant_references,
        reference_problem,
    )
    from scrud_django.models import Resource

    alias = router.db_for_write(Resource)
    if alias not in (databases or ()) or not_checked(alias):
        return []
    found = []
    try:
        roles = list(
            Role.objects.filter(definition__icontains=WORKFLOW_OPERATOR).order_by("pk")
        )
        for role in roles:
            try:
                node = checked_policy(role.definition)
            except Exception:  # noqa: BLE001 (scoped-rbac's configuration to report)
                continue
            if node is None:
                continue
            for action, type_key, reference in grant_references(node):
                problem = reference_problem(reference, type_key, alias)
                if problem is None:
                    continue
                where = " ".join(
                    repr(key) for key in (action, type_key) if key is not None
                )
                found.append(
                    checks.Warning(
                        f"Role {role.pk} has a scrud_workflow grant"
                        f"{' on ' + where if where else ''} whose policy "
                        f"{reference!r} {problem}: the grant allows nothing.",
                        hint=(
                            "Name a domain-form WorkflowPolicy whose domain covers "
                            "the type, by its URN or a relative URI of its route, "
                            "or remove the grant."
                        ),
                        obj=f"rbac.Role {role.pk}",
                        id="scrud_django.W023",
                    )
                )
    except DatabaseError as error:
        return [could_not_run("scrud_django.W023", alias, error_text(error))]
    return found


def check_domain_policy_properties(app_configs, databases=None, **kwargs):
    """A database check (``manage.py check --database <alias>``, and
    ``migrate``): a Warning (``scrud_django.W022``) for each state condition
    and transition requirement of the adopted revision of a stored domain-form
    ``WorkflowPolicy`` (#70) that reads a top-level property which the JSON
    Schema of a type in the policy's domain now
    (``scrud_django.core.adoption.domain_types``) does not define
    (`scrud_django.core.adoption.missing_properties`; as
    ``scrud_django.W005`` judges a settings default's, ``rbac_context`` always
    allowed; a requirement's by `missing_requirement_properties`): content of
    that type never meets the condition. A domain names the types whose
    properties its states and requirements read, so this is a warning,
    never a refusal. Nothing is said for a policy adopting nothing or a
    revision it lacks (``scrud_django.E021``), a revision whose states or
    requirements do not compile (``scrud_django.E005``), nor for a type whose schema is not stored or may
    allow other properties (`schema_properties`). Run on the database
    ``Resource`` is written to (``router.db_for_write``), if it is among
    `databases`, migrated and holds the tables (`not_checked`). A database
    error is reported (`could_not_run`, ``scrud_django.W007``)."""
    from collections.abc import Mapping

    from django.db import router

    from scrud_django.core.adoption import (
        domain_types,
        missing_properties,
        missing_requirement_properties,
    )
    from scrud_django.core.policy_revisions import adopted_revision
    from scrud_django.models import Resource
    from scrud_django.workflow import (
        WORKFLOW_POLICY_TYPE_URI,
        is_domain_form,
        state_fields_of,
    )

    alias = router.db_for_write(Resource)
    if alias not in (databases or ()) or not_checked(alias):
        return []
    found = []
    try:
        policies = (
            Resource.objects.using(alias)
            .filter(resource_type__type_uri=WORKFLOW_POLICY_TYPE_URI)
            .filter(content__has_key="domain")
            .order_by("pk")
        )
        for policy in policies:
            content = policy.content
            if not is_domain_form(content) or content.get("adopted") is None:
                continue
            revision = adopted_revision(policy.pk, content, alias)
            if revision is None or not isinstance(revision.content, Mapping):
                continue
            number = revision.content.get("revision")
            urn = policy.urn or content.get("urn")
            states = state_fields_of(revision.content)
            types = domain_types(content, alias)
            missing = [
                (type_uri, f"state {state!r}", name)
                for type_uri, state, name in missing_properties(states, types, alias)
            ] + missing_requirement_properties(states, types, alias)
            for type_uri, where, name in missing:
                found.append(
                    checks.Warning(
                        f"The condition of {where} of revision {number} "
                        f"of the workflow policy {urn} (WorkflowPolicy "
                        f"{policy.pk}) reads {name!r}, which the JSON Schema of "
                        f"{type_uri!r}, a type in the policy's domain, does not "
                        "define: content of that type never meets the condition.",
                        hint=(
                            "Fix the condition (a misspelled property?), define "
                            "the property in the type's schema, or take the type "
                            "out of the policy's domain; a schema that expects "
                            'other properties says so with "additionalProperties": '
                            "true."
                        ),
                        obj=type_uri,
                        id="scrud_django.W022",
                    )
                )
    except DatabaseError as error:
        return [could_not_run("scrud_django.W022", alias, error_text(error))]
    return found
