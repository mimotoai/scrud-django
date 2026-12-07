"""The write hooks of the built-in ``TypeDefinition`` type (without DRF): a
definition makes a resource type at runtime, served under the type family
its IRI falls under.

A definition is refused (``TypeDefinitionInvalidError``, 400, naming the
field) unless its ``slug`` is one URL segment that no scrud route, UI route,
code-declared route (`core.urls.fixed_slugs`) or other stored type takes,
and whose list path, in each API that would serve it, no other route
serves (a view mounted after the API under its prefix);
its ``type_uri`` is at most 200 characters, has no whitespace, is not
claimed by code, not another type's, and under a family (not its prefix
itself); its ``schema`` compiles with its
``$ref``s inside it and has ``rbac_context``, if anywhere, at its top as a
string (as ``scrud_django.E018`` compares placements); its ``served`` serves
the latest revision alone (pinned revisions: issue #65); and, on a PUT, its
``type_uri`` and ``slug`` are unchanged and a changed ``schema`` accepts
every stored resource of the type.

The server numbers revisions: 1 on create, one more on a write that
changes ``schema`` or ``context``, else unchanged; a client's ``revision``
is overwritten. A create, or a new revision, stores the type
(`registration.store_type`: its row updated in place); its earlier
revisions are the definition's own history (django-reversion). A definition
whose type has resources cannot be deleted (``TypeInUseError``, 409);
deleting one removes its type (`registration.delete_stored_type`)."""

from collections.abc import Mapping

import fastjsonschema
from django.core.validators import slug_re

from scrud_django import ui
from scrud_django.core import families
from scrud_django.core.urls import (
    FAMILY_ROUTES,
    RESERVED_SLUGS,
    family_apis,
    fixed_slugs,
    full_namespace,
)
from scrud_django.core.writes import compile_json_schema, hook_state
from scrud_django.exceptions import (
    JsonSchemaInvalidError,
    TypeDefinitionInvalidError,
    TypeInUseError,
)
from scrud_django.rows import unsorted

#: The issue that adds revisions other than the latest to ``served``.
PINNED_REVISIONS_ISSUE = "#65"

#: How many of the stored resources a new schema refuses are named.
NAMED_RESOURCES = 5

# The `hook_state` key by which `prepare_definition_write` tells
# `after_definition_write` that the write is a new revision.
_NEW_REVISION = "type_definition_new_revision"


def _refuse(detail: str):
    raise TypeDefinitionInvalidError(detail)


def _field(body, name, kind, described):
    value = body.get(name)
    if not isinstance(value, kind):
        _refuse(f"{name}: a type definition's {name} is {described}.")
    return value


def _type_rows(type_uri, using):
    from scrud_django.models import ResourceType

    rows = ResourceType.objects.using(families._types_db(using))
    return rows.filter(type_uri=type_uri)


def _refuse_longer_than_its_column(name: str, value: str) -> None:
    """Refuse `value` for the field `name` when it is longer than the
    ``ResourceType`` column of that name holds: stored, it would fail (or,
    on MySQL outside strict mode, be cut) on some databases alone."""
    from scrud_django.models import ResourceType

    length = ResourceType._meta.get_field(name).max_length
    if len(value) > length:
        _refuse(
            f"{name}: {value[:40]!r}... is {len(value)} characters long; a "
            f"type's {name} is at most {length}."
        )


def _check_type_uri(type_uri: str, using) -> None:
    from scrud_django.registration import code_claimed

    _refuse_longer_than_its_column("type_uri", type_uri)
    if any(character.isspace() for character in type_uri):
        _refuse(f"type_uri: {type_uri!r} has whitespace in it; an IRI has none.")
    if code_claimed(type_uri):
        _refuse(f"type_uri: code has claimed the type {type_uri!r}.")
    family = families.family_for(type_uri, using=using)
    if family is None:
        _refuse(f"type_uri: {type_uri!r} falls under no type family.")
    if type_uri == family.prefix:
        _refuse(
            f"type_uri: {type_uri!r} is its family's prefix; a type's IRI extends it."
        )
    if families.definition_for(type_uri, using=using) is not None:
        _refuse(f"type_uri: another type definition defines {type_uri!r}.")
    if _type_rows(type_uri, using).exists():
        _refuse(f"type_uri: a type {type_uri!r} is stored already.")


def _check_slug(slug: str, using) -> None:
    from scrud_django.models import ResourceType

    _refuse_longer_than_its_column("slug", slug)
    if not slug_re.fullmatch(slug):
        _refuse(
            f"slug: {slug!r} is not one URL segment of letters, digits, "
            "hyphens and underscores."
        )
    if slug in RESERVED_SLUGS or slug in ui.reserved_slugs():
        _refuse(f"slug: {slug!r} is reserved for a route of scrud's own.")
    if slug in fixed_slugs():
        _refuse(f"slug: a route declared in code serves {slug!r}.")
    rows = ResourceType.objects.using(families._types_db(using))
    if rows.filter(slug=slug).exists():
        _refuse(f"slug: another stored type has the slug {slug!r}.")


#: The item key `_check_slug_unshadowed` resolves a type's item path with.
_SAMPLE_KEY = "1"


def _check_slug_unshadowed(slug: str, type_uri: str, served, using) -> None:
    """Refuse `slug` when the family route would shadow another route at
    one of its paths (`shadowed_route`) in an API that would serve the type
    `type_uri` (its family, `served` its definition's ``served`` map): fixed
    routes always win."""
    family = families.family_for(type_uri, using=using)
    if family is None:
        return
    shadowed = shadowed_route(slug, family, served)
    if shadowed is not None:
        _refuse(f"slug: {slug!r} would shadow another route: {shadowed}.")


def shadowed_route(slug: str, family, served) -> str | None:
    """What the family route of the type `slug` would shadow, ``None`` for
    nothing: in each API that mounts a family router (`core.urls
    .family_apis`), routed by the URLconf in use, for a label `family` and
    `served` (its definition's ``served`` map) serve, the type's list path
    or an item path (key `_SAMPLE_KEY`) resolving, the family routes aside
    (`families.ignoring_family_routes`), to another route: a view the
    URLconf mounts after the API under its prefix."""
    from django.core.exceptions import ImproperlyConfigured
    from django.urls import (
        NoReverseMatch,
        Resolver404,
        get_script_prefix,
        resolve,
        reverse,
    )

    if not isinstance(served, Mapping):
        return None
    prefix = get_script_prefix()
    for namespace, label in family_apis():
        if not families.serves_definition(family, served, label):
            continue
        try:
            # An API key `None` is DRF's un-namespaced API: bare route names.
            full = None if namespace is None else full_namespace(namespace)
            names = {
                kind: name if full is None else f"{full}:{name}"
                for kind, name in FAMILY_ROUTES.items()
            }
            paths = [
                reverse(names["list"], kwargs={"type_slug": slug}),
                reverse(
                    names["detail"],
                    kwargs={"type_slug": slug, "slug": _SAMPLE_KEY},
                ),
            ]
        except (ImproperlyConfigured, NoReverseMatch):
            # Not routed by the URLconf in use, once.
            continue
        for path in paths:
            path = "/" + path[len(prefix) :]
            try:
                with families.ignoring_family_routes():
                    match = resolve(path)
            except Resolver404:
                continue
            return f"{path} is routed to {match.view_name or match.route!r}"
    return None


def definitions_under(prefix: str, using) -> list[Mapping]:
    """The content of each stored ``TypeDefinition`` whose ``type_uri``
    falls under `prefix`."""
    from scrud_django.models import Resource, ResourceType

    types = ResourceType.objects.using(families._types_db(using))
    definition_type = types.filter(type_uri=families.TYPE_DEFINITION_TYPE_URI).first()
    if definition_type is None:
        return []
    resources = Resource.objects.using(families._resources_db(using))
    return [
        resource.content
        for resource in unsorted(resources.filter(resource_type=definition_type))
        if isinstance(resource.content, Mapping)
        and isinstance(resource.content.get("type_uri"), str)
        and isinstance(resource.content.get("slug"), str)
        and resource.content["type_uri"].startswith(prefix)
    ]


def _check_served(body) -> None:
    served = body.get("served", families.SERVED_EVERYWHERE)
    if not isinstance(served, Mapping):
        _refuse(
            "served: a map of API version labels (and '*') to 'latest'; "
            f"serving other revisions awaits issue {PINNED_REVISIONS_ISSUE}."
        )
    for label, revision in served.items():
        if revision != "latest":
            _refuse(
                f"served: {label!r} is served {revision!r}; every API is "
                "served the latest revision until pinned revisions arrive "
                f"(issue {PINNED_REVISIONS_ISSUE})."
            )


def _check_schema(schema: dict) -> None:
    from scrud_django.checks import schema_rbac_context_placement

    try:
        compile_json_schema(schema)
    except JsonSchemaInvalidError as error:
        _refuse(f"schema: {error.detail}")
    try:
        placement = schema_rbac_context_placement(schema)
    except ValueError as error:
        _refuse(f"schema: {error}.")
    properties = schema.get("properties")
    if isinstance(properties, dict):
        from scrud_django.core.facts import RESERVED_NAMES

        for name in sorted(RESERVED_NAMES.intersection(properties)):
            _refuse(
                f"schema: the property {name!r} is reserved for grant "
                "conditions (they read the operation's fact of that name): "
                "name it otherwise. Only top-level properties are reserved."
            )
    if placement not in ({}, {"rbac_context": "string"}):
        found = ", ".join(
            f"{path} ({kind})" for path, kind in sorted(placement.items())
        )
        _refuse(
            "schema: rbac_context is a string property at the top of a "
            f"type's schema, if anywhere; here it is: {found}."
        )


def _check_stored_resources(type_uri: str, schema: dict, using) -> None:
    """Refuse `schema` unless it accepts every stored resource of the type
    `type_uri`, naming the first few it does not (by key). A scan of the
    type's resources (spec: S8's generated tables will make it a query)."""
    from scrud_django.models import Resource

    validate = compile_json_schema(schema)
    resources = Resource.objects.using(families._resources_db(using))
    refused = []
    rows = unsorted(resources.filter(resource_type__in=_type_rows(type_uri, using)))
    for pk, content in rows.values_list("pk", "content").iterator():
        try:
            validate(content)
        except fastjsonschema.JsonSchemaException:
            refused.append(pk)
    if not refused:
        return
    refused.sort()
    named = ", ".join(str(pk) for pk in refused[:NAMED_RESOURCES])
    more = len(refused) - NAMED_RESOURCES
    _refuse(
        f"schema: it does not accept {len(refused)} stored resources of the "
        f"type {type_uri!r}: {named}" + (f" and {more} more" if more > 0 else "") + "."
    )


def _previous_revision(stored: Mapping) -> int:
    revision = stored.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool):
        return revision
    return 0


def prepare_definition_write(request, resource_type, body, *, instance, using):
    """Refuse (``TypeDefinitionInvalidError``) a definition the module's
    rules refuse; set its ``revision`` (and ``served``, when absent, to
    every API's latest), and note in `hook_state` whether the write is a
    new revision, for `after_definition_write`. Returns `body`."""
    stored = None
    if instance is not None and isinstance(instance.content, Mapping):
        stored = instance.content
    type_uri = _field(body, "type_uri", str, "a string")
    slug = _field(body, "slug", str, "a string")
    schema = _field(body, "schema", dict, "a JSON Schema object")
    context = _field(body, "context", dict, "a JSON-LD context object")
    if stored is None:
        _check_type_uri(type_uri, using)
        _check_slug(slug, using)
    else:
        for name, value in (("type_uri", type_uri), ("slug", slug)):
            if value != stored.get(name):
                _refuse(
                    f"{name}: a type definition's {name} is fixed once "
                    f"created ({stored.get(name)!r}): every stored link "
                    "names it."
                )
    _check_served(body)
    served = body.get("served", families.SERVED_EVERYWHERE)
    if stored is None or served != stored.get("served"):
        # Served by more APIs, its routes may shadow others there.
        _check_slug_unshadowed(slug, type_uri, served, using)
    _check_schema(schema)
    new_schema = stored is None or schema != stored.get("schema")
    if stored is not None and new_schema:
        _check_stored_resources(type_uri, schema, using)
    new_revision = new_schema or context != stored.get("context")
    previous = 0 if stored is None else _previous_revision(stored)
    body["revision"] = previous + 1 if new_revision else previous
    body.setdefault("served", dict(families.SERVED_EVERYWHERE))
    hook_state(request)[_NEW_REVISION] = new_revision
    return body


def after_definition_write(request, resource_type, saved, *, created, using):
    """Store the type `saved` defines (`registration.store_type`), on a
    create or a new revision (`prepare_definition_write` says which, through
    `hook_state`), in the write's transaction. Answers nothing of its
    own."""
    from scrud_django.registration import store_type

    if not (created or hook_state(request).get(_NEW_REVISION)):
        return None
    content = saved.content
    store_type(
        content["type_uri"],
        content["slug"],
        content["revision"],
        content["schema"],
        content["context"],
        using=using,
    )
    return None


def _defined_rows(instance, using):
    content = instance.content
    if not isinstance(content, Mapping) or not isinstance(content.get("type_uri"), str):
        return None
    return _type_rows(content["type_uri"], using)


def before_definition_destroy(request, resource_type, instance, *, using) -> None:
    """Refuse (``TypeInUseError``) to delete a definition while a resource
    of its type is stored."""
    from scrud_django.models import Resource

    rows = _defined_rows(instance, using)
    if rows is None:
        return
    resources = Resource.objects.using(families._resources_db(using))
    if resources.filter(resource_type__in=rows).exists():
        raise TypeInUseError(
            f"Resources of the type {instance.content['type_uri']!r} are "
            "stored; delete them first."
        )


def after_definition_destroy(request, resource_type, instance, *, using) -> None:
    """Remove the type the deleted definition `instance` defined: its row
    and its schema and context documents (`registration.delete_stored_type`)."""
    from scrud_django.registration import delete_stored_type

    rows = _defined_rows(instance, using)
    if rows is None:
        return
    for row in list(rows.select_related("schema", "context")):
        delete_stored_type(row, using=using)
