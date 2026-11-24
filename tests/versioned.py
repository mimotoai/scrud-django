"""The declarations of the versions of ``tests.versioned_urls``: stored type
specs (``todo-lists``, ``folders``, and ``tags`` in v2 only), a computed
type whose representation changes between versions (``word-count``, one
IRI), and own-model router factories (``posts/``, ``notes/`` in v1 and
``comments/`` in v2), each built afresh for the version that calls it
(`scrud_django.ninja.versions.ApiContext`).

The own-model routers serve a list and an item, GET and HEAD, authorized
by scoped-rbac's ninja blocks; their writes and workflow are not routed
here. Each registers its version's documents of its type, generated from
its schema (``ctx.register_documents``), which its item's Links name
(``ctx.schema_link``, ``ctx.context_link``)."""

from ninja import Schema
from scoped_rbac.ninja import checked_list, item_check, list_check, rbac_load
from scrudful.ninja import ScrudfulRouter, scrudful, scrudful_list

from scrud_django import registration

from .models import Note, Post
from .resource_types import TODO_LISTS_TYPE

POST = "tests://Post"
NOTE = "tests://VersionedNote"
FOLDER = "tests://Folder"
TAG = "tests://Tag"
WORD_COUNT = "tests://WordCount"


def _stored_documents(iri, title, *properties):
    """The schema and context functions of a stored test type `iri`."""
    schema = {
        "$id": iri,
        "$schema": "http://json-schema.org/draft-04/schema",
        "title": title,
        "type": "object",
        "properties": {name: {"type": "string"} for name in properties},
    }
    context = {
        "ex": f"http://example.org/{title.lower()}#",
        "@type": f"http://example.org/{title.lower()}#{title}",
        **{name: {"@id": f"ex:{name}"} for name in properties},
    }
    return {"schema_func": lambda: schema, "context_func": lambda: context}


todo_lists_spec = registration.json_resource_type_spec(**TODO_LISTS_TYPE)
folders_spec = registration.json_resource_type_spec(
    FOLDER, "folders", **_stored_documents(FOLDER, "Folder", "name")
)
tags_spec = registration.json_resource_type_spec(
    TAG, "tags", **_stored_documents(TAG, "Tag", "label")
)


def _words(key):
    return [word for word in key.split("-") if word]


def _count_v1(request, key):
    return {"key": key, "words": len(_words(key))}


def _count_v2(request, key):
    return {
        "key": key,
        "word_count": len(_words(key)),
        "characters": len(key.replace("-", "")),
    }


def _computed_documents(*properties):
    schema = {
        "$id": WORD_COUNT,
        "$schema": "http://json-schema.org/draft-04/schema",
        "title": "WordCount",
        "type": "object",
        "properties": {
            name: {"type": "integer" if name != "key" else "string"}
            for name in properties
        },
    }
    context = {
        "ex": "http://example.org/word-count#",
        **{name: {"@id": f"ex:{name}"} for name in properties},
    }
    return {"schema_func": lambda: schema, "context_func": lambda: context}


#: The same computed type (one IRI, one slug) in each version, its
#: content's fields renamed and extended in v2.
word_count_v1 = registration.computed_resource_type_spec(
    WORD_COUNT, "word-count", **_computed_documents("key", "words"), compute=_count_v1
)
word_count_v2 = registration.computed_resource_type_spec(
    WORD_COUNT,
    "word-count",
    **_computed_documents("key", "word_count", "characters"),
    compute=_count_v2,
)


class PostOutV1(Schema):
    id: int
    title: str
    body: str
    state: str
    rbac_context: str


class PostOutV2(Schema):
    """v2's post: ``title`` is ``headline``, ``state`` is ``status``, and
    the body is not represented."""

    id: int
    headline: str
    status: str
    rbac_context: str

    @staticmethod
    def resolve_headline(obj):
        return obj.title

    @staticmethod
    def resolve_status(obj):
        return obj.state


class NoteOut(Schema):
    id: int
    text: str
    rbac_context: str


def _context_of(schema):
    """The JSON-LD context of `schema`'s properties (a function: built when
    served)."""

    def context():
        vocabulary = f"http://example.org/{schema.__name__.lower()}#"
        properties = schema.json_schema()["properties"]
        return {
            "ex": vocabulary,
            **{name: {"@id": f"ex:{name}"} for name in properties},
        }

    return context


def _read_router(ctx, *, model, iri, schema, name):
    """A router of the version `ctx` serving `model`'s rows (type `iri`) as
    `schema`: a list (``<name>-list``) and an item (``<name>-detail``),
    GET and HEAD, each item's href reversed within the version, the item
    linked to the version's schema and context of the type, generated from
    `schema`."""
    detail = f"{name}-detail"
    queryset = model.objects.all()
    ctx.register_documents(iri, schema=schema.json_schema, context=_context_of(schema))

    def href(request, obj):
        return ctx.reverse(detail, kwargs={"pk": obj.pk}, request=request)

    load = rbac_load(model, iri, queryset=queryset)
    router = ScrudfulRouter()

    @router.api_operation(
        ["GET", "HEAD"],
        "/",
        response=list[schema],
        url_name=f"{name}-list",
        operation_id=f"{name}_list",
    )
    @scrudful_list(
        href_func=href,
        page_size=100,
        max_page_size=1000,
        **list_check(iri, lambda request, **params: queryset.order_by("pk")),
    )
    def list_rows(request):
        return checked_list(request)

    @router.api_operation(
        ["GET", "HEAD"],
        "/{pk}/",
        response=schema,
        url_name=detail,
        operation_id=f"{name}_retrieve",
    )
    @scrudful(
        load=load,
        schema_link_or_func=ctx.schema_link(iri),
        context_link_or_func=ctx.context_link(iri),
        **item_check(iri, load=load),
    )
    def retrieve_row(request, pk: str, obj):
        return obj

    return router


def posts_v1(ctx):
    return _read_router(ctx, model=Post, iri=POST, schema=PostOutV1, name="post")


def posts_v2(ctx):
    return _read_router(ctx, model=Post, iri=POST, schema=PostOutV2, name="post")


def notes_v1(ctx):
    return _read_router(ctx, model=Note, iri=NOTE, schema=NoteOut, name="note")


def comments_v2(ctx):
    """v2 serves v1's notes as comments (one type, one IRI)."""
    return _read_router(ctx, model=Note, iri=NOTE, schema=NoteOut, name="comment")
