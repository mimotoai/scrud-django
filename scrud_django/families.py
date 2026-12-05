"""Type families, declared in code: a family is a prefix of type IRIs whose
stored types (definitions made through the API) are served by the family
router, with the hooks given here. See also the stored ``TypeFamily``
resource."""

from scrud_django.core.families import (  # noqa: F401
    TYPE_DEFINITION_SLUG,
    TYPE_DEFINITION_TYPE_URI,
    TYPE_FAMILY_SLUG,
    TYPE_FAMILY_TYPE_URI,
    register_code_family,
)
from scrud_django.core.types import TypeOptions


def type_family(prefix: str, *, options: TypeOptions = TypeOptions()) -> None:  # noqa: B008
    """Declare the family of type IRIs under `prefix` (process-global),
    with `options` for every type in it. ``ValueError`` for a prefix that
    is not an absolute IRI ending in ``/`` or ``#``, or that nests in,
    contains or equals another code family's."""
    register_code_family(prefix, options)
