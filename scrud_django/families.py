"""Type families, declared in code: a family is a prefix of type IRIs whose
stored types (definitions made through the API) are served by the family
router, with the hooks given here. See also the stored ``TypeFamily``
resource."""

from django.conf import settings
from django.http import Http404

from scrud_django.core.families import (  # noqa: F401
    TYPE_DEFINITION_SLUG,
    TYPE_DEFINITION_TYPE_URI,
    TYPE_FAMILY_SLUG,
    TYPE_FAMILY_TYPE_URI,
    register_code_family,
)
from scrud_django.core.types import TypeOptions
from scrud_django.registration import (
    TypeSpec,
    _static_document,
    computed_resource_type_spec,
    json_resource_type_spec,
)

MY_WORK_SLUG = "my-work"
MY_WORK_TYPE_URI = "http://api.openteams.com/json-ld/MyWork"
#: The one key of my work: ``my-work/mine/``.
MY_WORK_KEY = "mine"
#: The query parameter naming the one family my work narrows to.
FAMILY_PARAMETER = "family"


def type_family(prefix: str, *, options: TypeOptions = TypeOptions()) -> None:  # noqa: B008
    """Declare the family of type IRIs under `prefix` (process-global),
    with `options` for every type in it. ``ValueError`` for a prefix that
    is not an absolute IRI ending in ``/`` or ``#``, or that nests in,
    contains or equals another code family's, and for `options` with a
    ``compute`` (a family serves stored JSON types, never computed ones)."""
    register_code_family(prefix, options)


def family_type_specs() -> list[TypeSpec]:
    """The `TypeSpec`s of the built-in family types (the ``TypeFamily``
    and ``TypeDefinition`` resource types), each with its write hooks
    (`scrud_django.core.type_families`, `scrud_django.core.type_definitions`):
    what every ninja ``api()`` serves and ``scrud_django.drf.urls``
    registers. Built afresh on each call."""
    from scrud_django.core.type_definitions import (
        after_definition_destroy,
        after_definition_write,
        before_definition_destroy,
        prepare_definition_write,
    )
    from scrud_django.core.type_families import (
        before_family_destroy,
        prepare_family_write,
    )

    return [
        json_resource_type_spec(
            TYPE_FAMILY_TYPE_URI,
            TYPE_FAMILY_SLUG,
            revision="1",
            options=TypeOptions(
                prepare_write=prepare_family_write,
                before_destroy=before_family_destroy,
                # The viewset adds no authorization beyond the hooks.
                ui_authorization="core",
            ),
            schema_func=lambda: _static_document("TypeFamily-schema.json"),
            context_func=lambda: _static_document("TypeFamily-ld.json"),
        ),
        json_resource_type_spec(
            TYPE_DEFINITION_TYPE_URI,
            TYPE_DEFINITION_SLUG,
            revision="1",
            options=TypeOptions(
                prepare_write=prepare_definition_write,
                after_write=after_definition_write,
                before_destroy=before_definition_destroy,
                after_destroy=after_definition_destroy,
                # The viewset adds no authorization beyond the hooks.
                ui_authorization="core",
            ),
            schema_func=lambda: _static_document("TypeDefinition-schema.json"),
            context_func=lambda: _static_document("TypeDefinition-ld.json"),
        ),
    ]


def my_work(request, key: str) -> dict:
    """``my-work/mine/[?family=<prefix>]``: the instances of the family
    types the API serves (`served_family_types` for the serving label; of
    the family whose prefix is ``family`` alone, when given) that the
    requester may GET on their detail route (`object_readable`; the type's
    list grant is not asked) and may move along on their own grants
    (`scrud_django.core.moves.actionable`, ``grants_only``: an exit answered
    yes or depends), most recently modified first, then by key, each with
    its URL in the serving API, type, states and those exits.

    The rows are read in that order in one query across every type, and at
    most ``SCRUD_MY_WORK_MAX_ROWS`` (default: scoped-rbac's
    ``CONDITIONAL_LIST_MAX_ROWS``) are examined, readable or not: with more,
    ``complete`` is false. 401 for the anonymous (`check_authenticated`);
    404 for another key, and for a ``family`` no family served here has."""
    from scoped_rbac.conf import conditional_list_max_rows

    from scrud_django.core.computed import check_authenticated
    from scrud_django.core.families import all_families, served_family_types, serves
    from scrud_django.core.moves import Answer, Examined, actionable
    from scrud_django.core.urls import family_type_memo, type_reverse
    from scrud_django.core.versions import serving_label
    from scrud_django.models import Resource

    check_authenticated(request)
    if key != MY_WORK_KEY:
        raise Http404("No such list.")
    label = serving_label()
    prefixes = tuple(
        family.prefix for family in all_families() if serves(family, label)
    )
    wanted = request.GET.get(FAMILY_PARAMETER)
    if wanted is not None:
        if wanted not in prefixes:
            raise Http404("No such family.")
        prefixes = (wanted,)
    types = {
        row.pk: row
        for row in served_family_types(label=label)
        if row.type_uri.startswith(prefixes)
    }
    max_rows = (
        getattr(settings, "SCRUD_MY_WORK_MAX_ROWS", None) or conditional_list_max_rows()
    )
    rows = (
        Resource.objects.filter(resource_type__in=list(types))
        .select_related("resource_type")
        .order_by("-modified_at", "-pk")
    )
    # The cap counts every row read, readable or not: `_readable` counts
    # them against `max_rows` itself, as `actionable` sees only the
    # readable ones (its own count, against the same cap, is never ahead).
    read = Examined()
    examined = Examined()
    found = actionable(
        request.user,
        _readable(request, rows, types, limit=max_rows, examined=read),
        grants_only=True,
        limit=max_rows,
        examined=examined,
        like=request,
    )
    items = []
    with family_type_memo():
        for row, moves in found:
            resource_type = types[row.resource_type_id]
            items.append(
                {
                    "href": type_reverse(
                        resource_type, "detail", key=row.pk, request=request
                    ),
                    "type": resource_type.type_uri,
                    "states": list(moves.states),
                    "exits": [
                        {
                            "name": move.name,
                            "to": move.to_state,
                            "answer": move.answer.value,
                        }
                        for move in moves.exits
                        if move.answer is not Answer.NO
                    ],
                }
            )
    return {"items": items, "complete": not (read.capped or examined.capped)}


def _readable(request, rows, types, *, limit, examined):
    """The `rows` (resources of `types`, ``{pk: ResourceType}``) the
    requester may GET on their detail route (`object_readable`), in their
    order, read in chunks. At most `limit` rows are examined, readable or
    not, counted in `examined` (`scrud_django.core.moves.Examined`: its
    ``capped`` true only when a row beyond `limit` exists). Each type's
    requirement is built once."""
    from scrud_django.core.resources import object_readable
    from scrud_django.core.types import requirement_for

    requirements = {}
    for row in rows.iterator(chunk_size=_CHUNK):
        if examined.count >= limit:
            examined.capped = True
            return
        examined.count += 1
        resource_type = types[row.resource_type_id]
        requirement = requirements.get(resource_type.pk)
        if requirement is None:
            requirement = requirements[resource_type.pk] = requirement_for(
                resource_type
            )
        if object_readable(request, resource_type, row, requirement):
            yield row


_CHUNK = 500


def my_work_type_spec() -> TypeSpec:
    """The `TypeSpec` of the computed ``my-work`` type (`my_work`): what
    every ninja ``api()`` serving families serves beside
    `family_type_specs`, and what ``scrud_django.drf.urls`` registers
    (`scrud_django.drf.families.family_resource_type_urls`). Built afresh
    on each call."""
    return computed_resource_type_spec(
        MY_WORK_TYPE_URI,
        MY_WORK_SLUG,
        schema_func=lambda: _static_document("MyWork-schema.json"),
        context_func=lambda: _static_document("MyWork-ld.json"),
        compute=my_work,
    )
