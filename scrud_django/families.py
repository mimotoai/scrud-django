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
from scrud_django.registration import (
    TypeSpec,
    _static_document,
    json_resource_type_spec,
)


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
