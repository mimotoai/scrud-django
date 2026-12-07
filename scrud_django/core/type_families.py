"""The write hooks of the built-in ``TypeFamily`` type (without DRF): a
stored family's prefix follows the rules of a code family's
(`families.check_prefix`), must not nest in, contain or equal another stored
family's or a differing code family's, nor cover a type IRI that code has
claimed, nor have an API serve a definition under it whose family route
would shadow another route there; and a family under whose prefix a type
is stored cannot be deleted."""

from scrud_django.core import families
from scrud_django.exceptions import TypeFamilyInUseError, TypeFamilyInvalidError


def _overlaps(prefix: str, other: str) -> bool:
    return prefix.startswith(other) or other.startswith(prefix)


def prepare_family_write(request, resource_type, body, *, instance, using):
    """Refuse (``TypeFamilyInvalidError``) a family whose prefix is not an
    absolute IRI ending in ``/`` or ``#``, overlaps another family's (a
    stored family's own prefix, on an update, is no other; a code family of
    the very same prefix is the same family) or covers a claimed type IRI.
    A change of prefix is refused (``TypeFamilyInUseError``) while a type
    is stored under the old one. Returns `body`."""
    from scrud_django.registration import claimed_iris

    prefix = body.get("prefix")
    try:
        families.check_prefix(prefix)
    except ValueError as exc:
        raise TypeFamilyInvalidError(str(exc)) from exc
    own = None
    if instance is not None and isinstance(instance.content, dict):
        own = instance.content.get("prefix")
    if own is not None and own != prefix:
        _refuse_when_in_use(own, using)
    stored = [p for p in families._stored_families(using) if p != own]
    code = [f.prefix for f in families.code_families() if f.prefix != prefix]
    for other in (*stored, *code):
        if _overlaps(prefix, other):
            raise TypeFamilyInvalidError(
                f"The type family {prefix!r} nests in, contains or equals the "
                f"family {other!r}."
            )
    covered = sorted(iri for iri in claimed_iris() if iri.startswith(prefix))
    if covered:
        raise TypeFamilyInvalidError(
            f"The type family {prefix!r} covers the type {covered[0]!r}, which "
            "code has claimed."
        )
    _refuse_shadowing(prefix, body.get("versions"), using)
    return body


def _refuse_shadowing(prefix, versions, using) -> None:
    """Refuse (``TypeFamilyInvalidError``, naming the slug) a family whose
    `versions` would have an API serve a definition under `prefix` whose
    family route shadows another route there (fixed routes always win,
    `type_definitions.shadowed_route`)."""
    from scrud_django.core.type_definitions import definitions_under, shadowed_route

    family = families.Family(
        prefix, None if not isinstance(versions, list) else tuple(versions)
    )
    for definition in definitions_under(prefix, using):
        slug = definition["slug"]
        served = definition.get("served", families.SERVED_EVERYWHERE)
        shadowed = shadowed_route(slug, family, served)
        if shadowed is not None:
            raise TypeFamilyInvalidError(
                f"versions: the type {slug!r} under the family {prefix!r} "
                f"would shadow another route: {shadowed}."
            )


def _refuse_when_in_use(prefix, using) -> None:
    from scrud_django.models import ResourceType

    rows = ResourceType.objects.using(families._types_db(using))
    if isinstance(prefix, str) and rows.filter(type_uri__startswith=prefix).exists():
        raise TypeFamilyInUseError(
            f"Types are stored under the type family {prefix!r}; delete their "
            "definitions first."
        )


def before_family_destroy(request, resource_type, instance, *, using) -> None:
    """Refuse (``TypeFamilyInUseError``) to delete a family while a type
    is stored under its prefix (each definition has such a row)."""
    _refuse_when_in_use(instance.content.get("prefix"), using)
