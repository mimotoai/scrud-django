"""The schema and JSON-LD context documents each API version generates from
its own code (`register_documents`): its computed types' (their spec's
schema and context functions) and its own-model routers' (their ninja
schemas), keyed by ``(version label, type IRI)``, served at the version's
``type-documents/<slug>/json-schema/`` and ``.../json-ld/`` routes, which
their ``Link``s name. Nothing is stored: a version's documents are what its
builds registered, each build replacing in place those it registers again
(a label's declaration is fixed for the process). A stored type's documents are
its ``ResourceType`` row's, the same in every version, and are not here.
No DRF here: the ninja adapter calls this."""

import copy
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from django.core.exceptions import ImproperlyConfigured

from scrud_django.core.urls import absolute_reverse

#: A document as registered: the mapping, or a callable of no arguments
#: returning it (or its JSON text), called each time it is served.
Document = Mapping | Callable[[], Mapping | str]


@dataclass(frozen=True)
class TypeDocuments:
    """The documents a version generates for one type: the `slug` its
    ``type-documents/`` routes serve them under, its JSON Schema (`schema`)
    and its JSON-LD context (`context`), either ``None`` when it has
    none. `input_schema` is the JSON Schema of the body it accepts, when
    that is not its `schema` (the representation it returns); it is not
    served, it is what the checks compare across versions."""

    slug: str
    schema: Document | None = None
    context: Document | None = None
    input_schema: Document | None = None


#: The route serving each document of a version's type, by its
#: `TypeDocuments` field: ``type-documents/<slug>/json-schema/`` and
#: ``type-documents/<slug>/json-ld/``.
ROUTES = {"schema": "type-json-schema", "context": "type-json-ld"}

# (label, IRI) -> its documents; (label, slug) -> IRI.
_DOCUMENTS: dict[tuple[str, str], TypeDocuments] = {}
_SLUG_IRIS: dict[tuple[str, str], str] = {}
_lock = threading.Lock()


def clear_documents(label: str) -> None:
    """Forget the documents the version `label` registered
    (``scrud_django.ninja.api._forget_version``: a test's reset, or the
    label's first build failing). A version built again keeps them,
    registering again in place those it registers."""
    with _lock:
        for key in [key for key in _DOCUMENTS if key[0] == label]:
            del _DOCUMENTS[key]
        for key in [key for key in _SLUG_IRIS if key[0] == label]:
            del _SLUG_IRIS[key]


def register_documents(
    label: str,
    iri: str,
    *,
    slug: str,
    schema: Document | None = None,
    context: Document | None = None,
    input_schema: Document | None = None,
) -> None:
    """Register the documents the version `label` generates for the type
    `iri`, served under `slug`, replacing those it registered for `iri`
    before (`input_schema`: the body it accepts, kept for the checks). ``ImproperlyConfigured`` for a slug the version serves another
    type's documents under, or a type whose documents it serves under
    another slug."""
    with _lock:
        other = _SLUG_IRIS.get((label, slug))
        if other is not None and other != iri:
            raise ImproperlyConfigured(
                f"In the API version {label!r}, the documents of the types "
                f"{other} and {iri} are both served under the slug {slug!r}."
            )
        earlier = _DOCUMENTS.get((label, iri))
        if earlier is not None and earlier.slug != slug:
            raise ImproperlyConfigured(
                f"In the API version {label!r}, the documents of the type "
                f"{iri} are served under the slugs {earlier.slug!r} and "
                f"{slug!r}."
            )
        _DOCUMENTS[(label, iri)] = TypeDocuments(
            slug=slug, schema=schema, context=context, input_schema=input_schema
        )
        _SLUG_IRIS[(label, slug)] = iri


def documents_for(label: str | None, iri: str) -> TypeDocuments | None:
    """The documents the version `label` registered for the type `iri`,
    else ``None`` (never for no version)."""
    if label is None:
        return None
    with _lock:
        return _DOCUMENTS.get((label, iri))


def versions_documents(iri: str) -> dict[str, TypeDocuments]:
    """The documents of the type `iri` by version label, for each version
    that registered any."""
    with _lock:
        return {
            label: registered
            for (label, other), registered in _DOCUMENTS.items()
            if other == iri
        }


def registered_iris() -> list[str]:
    """The type IRIs any version registered documents for, in order."""
    with _lock:
        return list(dict.fromkeys(iri for _, iri in _DOCUMENTS))


def documents_for_slug(label: str | None, slug: str) -> TypeDocuments | None:
    """The documents the version `label` serves under `slug`, else
    ``None``."""
    if label is None:
        return None
    with _lock:
        iri = _SLUG_IRIS.get((label, slug))
        return None if iri is None else _DOCUMENTS.get((label, iri))


def resolved(document: Document) -> Mapping:
    """`document` as served, a copy (the caller may change it): called when
    it is a callable, its JSON text parsed (as
    ``registration.register_json_file`` reads a type's documents)."""
    value = document() if callable(document) else document
    if isinstance(value, str):
        return json.loads(value)
    return copy.deepcopy(value)


def document_url(
    registered: TypeDocuments, kind: str, *, request=None, namespace=None
) -> str | None:
    """The URL of the document `kind` (``"schema"``, ``"context"``) of
    `registered` at its route (`ROUTES`), reversed within the version
    (``core.urls.absolute_reverse``: absolute given a `request`, within
    `namespace` when there is no request resolved under one); ``None``
    when it has none."""
    if getattr(registered, kind) is None:
        return None
    return absolute_reverse(
        ROUTES[kind], args=[registered.slug], request=request, namespace=namespace
    )
