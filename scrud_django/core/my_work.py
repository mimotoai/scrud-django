"""My work (#61, spec ``2026-12-08-may-act-and-my-work-design`` §2): the
``compute`` of the computed ``my-work`` type
(`scrud_django.families.my_work_type_spec`), ``my-work/mine/``: the
instances of the served family types the requester may read and move
along."""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404
from scoped_rbac.conf import conditional_list_max_rows

from scrud_django.core.authz import content_of
from scrud_django.core.computed import check_authenticated
from scrud_django.core.families import all_families, served_family_types, serves
from scrud_django.core.moves import Answer, Examined, actionable
from scrud_django.core.requirements import as_get
from scrud_django.core.resources import readable_content
from scrud_django.core.types import requirement_for
from scrud_django.core.urls import family_type_memo, type_reverse
from scrud_django.core.versions import serving_label
from scrud_django.models import Resource

__all__ = ["FAMILY_PARAMETER", "MY_WORK_KEY", "my_work"]

#: The one key of my work: ``my-work/mine/``.
MY_WORK_KEY = "mine"
#: The query parameter naming the one family my work narrows to.
FAMILY_PARAMETER = "family"

_CHUNK = 500


def my_work(request, key: str) -> dict:
    """``my-work/mine/[?family=<prefix>]``: the instances of the family
    types the API serves (`served_family_types` for the serving label; of
    the family whose prefix is ``family`` alone, when given) that the
    requester may GET on their detail route (`readable_content`, as
    `object_readable` asks it; the type's list grant is not asked) and may
    move along on their own grants (`scrud_django.core.moves.actionable`,
    ``grants_only``: an exit answered yes or depends), most recently
    modified first, then by key, each with its URL in the serving API,
    type, states and those exits (each its ``name``, target state ``to``,
    ``answer`` and ``policy``: the URN of the flow it is under, #70, or
    ``None`` under the type-bound policy or the settings default).

    The rows are read in that order in one query across every type, and at
    most ``SCRUD_MY_WORK_MAX_ROWS`` (`max_rows`; default: scoped-rbac's
    ``CONDITIONAL_LIST_MAX_ROWS``) are examined, readable or not: with more,
    ``complete`` is false. 401 for the anonymous (`check_authenticated`);
    404 for another key, and for a ``family`` no family served here has;
    ``ImproperlyConfigured`` for a ``SCRUD_MY_WORK_MAX_ROWS`` that is not a
    positive int."""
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
    limit = max_rows()
    rows = (
        Resource.objects.filter(resource_type__in=list(types))
        .select_related("resource_type")
        .order_by("-modified_at", "-pk")
    )
    # `_readable` counts every row read, readable or not, against the cap
    # (`actionable` sees only the readable ones, and is not capped itself).
    examined = Examined()
    found = actionable(
        request.user,
        _readable(request, rows, types, limit=limit, examined=examined),
        grants_only=True,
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
                            "policy": move.policy,
                        }
                        for move in moves.exits
                        if move.answer is not Answer.NO
                    ],
                }
            )
    return {"items": items, "complete": not examined.capped}


def max_rows() -> int:
    """The rows my work examines at most: ``SCRUD_MY_WORK_MAX_ROWS`` (a
    top-level setting; unset or ``None``: scoped-rbac's
    ``CONDITIONAL_LIST_MAX_ROWS``). ``ImproperlyConfigured`` for a value
    that is not a positive int (zero, negative, a ``bool``, a string, a
    float)."""
    value = getattr(settings, "SCRUD_MY_WORK_MAX_ROWS", None)
    if value is None:
        return conditional_list_max_rows()
    if type(value) is not int or value <= 0:
        raise ImproperlyConfigured(
            "SCRUD_MY_WORK_MAX_ROWS must be a positive int (the rows my work "
            f"examines at most), not {value!r}."
        )
    return value


def _readable(request, rows, types, *, limit, examined):
    """The `rows` (resources of `types`, ``{pk: ResourceType}``) the
    requester may GET on their detail route, in their order, read in
    chunks: `readable_content` of each row's content, asked of one GET of
    the detail route (`as_get`, made once, so the requester's policy is
    built once for every row; `object_readable` makes one per call). At
    most `limit` rows are examined, readable or not, counted in `examined`
    (`scrud_django.core.moves.Examined`: its ``capped`` true only when a
    row beyond `limit` exists). Each type's requirement is built once."""
    read = as_get(request)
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
        if readable_content(read, content_of(row), requirement):
            yield row
