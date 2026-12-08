"""The declarations of the versions of ``tests.versioned_urls``: stored type
specs (``todo-lists``, ``folders``, and ``tags`` in v2 only), a computed
type whose representation changes between versions (``word-count``, one
IRI), and own-model router factories (``posts/``, ``notes/`` in v1 and
``comments/`` in v2), each built afresh for the version that calls it
(`scrud_django.ninja.versions.ApiContext`).

The own-model routers serve a list and an item, GET and HEAD, authorized
by scoped-rbac's ninja blocks, each item with the ETag of its version's
representation. Each registers its version's documents of its type,
generated from its schema (``ctx.register_documents``), which its item's
Links name (``ctx.schema_link``, ``ctx.context_link``). The posts routers
also create (a POST to the list) and update (a PUT to an item) through the
workflow check, `POST_WORKFLOW`: every version governs ``Post`` with the
one canonical state `post_state`, over the model's fields, whatever names
its representation gives them (v2's ``headline`` and ``status``)."""

import functools
import hashlib
from datetime import UTC, datetime

from django.http import HttpResponse, JsonResponse
from ninja import Router, Schema
from scoped_rbac import access
from scoped_rbac.ninja import (
    authorize_write,
    checked_list,
    default_contexts_from,
    item_check,
    list_check,
    rbac_load,
    request_json,
    resolve_user,
    validate_body,
)
from scoped_rbac.policy import Permission
from scrudful.ninja import ScrudfulRouter, scrudful, scrudful_create, scrudful_list

from scrud_django import registration
from scrud_django.core.transitions import contexts_of
from scrud_django.exceptions import ScrudException
from scrud_django.ninja import workflow_check
from scrud_django.ninja.entry import entry

from .models import Note, Post
from .resource_types import TODO_LISTS_TYPE

POST = "tests://Post"
NOTE = "tests://VersionedNote"
FOLDER = "tests://Folder"
TAG = "tests://Tag"
WORD_COUNT = "tests://WordCount"

#: The deprecation of v1 in `tests.deprecated_urls`.
DEPRECATED_AT = datetime(2026, 1, 1, tzinfo=UTC)
SUNSET_AT = datetime(2027, 6, 1, tzinfo=UTC)
DEPRECATION_LINK = "https://example.org/docs/v1-deprecation"
SUNSET_LINK = "https://example.org/docs/v1-sunset"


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


def _folder_name(request, key):
    return {"key": key, "name": key}


#: A computed type under ``folders``'s IRI (`tests.version_kind_change_urls`):
#: one IRI is a stored type or a computed type, not both.
computed_folders = registration.computed_resource_type_spec(
    FOLDER,
    "folders",
    schema_func=lambda: {
        "$id": FOLDER,
        "$schema": "http://json-schema.org/draft-04/schema",
        "title": "Folder",
        "type": "object",
        "properties": {"key": {"type": "string"}, "name": {"type": "string"}},
    },
    context_func=lambda: {"ex": "http://example.org/folder#"},
    compute=_folder_name,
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


class PostInV1(Schema):
    title: str = ""
    body: str = ""
    state: str = "draft"
    rbac_context: str = ""


class PostInV2(Schema):
    """v2's post as written: its fields are v1's (the model's) renamed."""

    headline: str = ""
    status: str = "draft"
    rbac_context: str = ""


#: The model fields v2's input names (the other fields keep their names).
V2_FIELDS = {"headline": "title", "status": "state"}


def post_state(post):
    """The canonical state of a ``Post``, over its model fields: the content
    ``Post``'s workflow policies read, whichever version carried the
    write."""
    return {"state": post.state, "title": post.title}


#: The workflow of ``Post`` in a version: ``POST_WORKFLOW(label=...)``,
#: called by each version's posts router with its label. Every version
#: passes the same `post_state` and the default ``contexts_for``, so the
#: versions govern ``Post`` alike (``scrud_django.E017`` otherwise).
POST_WORKFLOW = functools.partial(workflow_check, POST, model=Post, state_of=post_state)

#: A stored workflow policy of ``Post`` in context "a" (the `post_state`
#: fields): a draft is published only with a title.
POST_POLICY = {
    "resource_type": POST,
    "rbac_context": "a",
    "initial_states": {"draft": 'state == "draft"'},
    "states": {"published": 'state == "published" && title != ""'},
    "transitions": {"publish": {"from": "draft", "to": "published"}},
}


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


def _etag_of(schema):
    """The ETag of a row as `schema` represents it: each representation of
    one row has its own, which a write through any version changes when
    it changes what that representation shows."""

    def etag(obj):
        dumped = schema.from_orm(obj).model_dump_json()
        return hashlib.sha256(dumped.encode()).hexdigest()

    return etag


def _read_router(
    ctx, *, model, iri, schema, name, workflow=None, schema_in=None, fields=None
):
    """A router of the version `ctx` serving `model`'s rows (type `iri`) as
    `schema`: a list (``<name>-list``) and an item (``<name>-detail``),
    GET and HEAD, each item's href reversed within the version, the item
    linked to the version's schema and context of the type, generated from
    `schema`, with the ETag of `schema`'s representation. With `workflow`
    (a `scrud_django.ninja.ModelWorkflow`), also a create (POST to the
    list, ``<name>_create``) and an update (PUT to an item,
    ``<name>_replace``) of a body `schema_in` validates, its fields renamed
    to the model's by `fields` (input name to model field), saved through
    the workflow check, as ``tests.own_models``' are."""
    detail = f"{name}-detail"
    queryset = model.objects.all()
    etag = _etag_of(schema)
    ctx.register_documents(
        iri,
        schema=schema.json_schema,
        context=_context_of(schema),
        input_schema=None if schema_in is None else schema_in.json_schema,
    )

    def href(request, obj):
        return ctx.reverse(detail, kwargs={"pk": obj.pk}, request=request)

    # With a workflow, the checks run inside its covering, as
    # tests.own_models' do.
    load = rbac_load(
        model, iri, queryset=queryset, post_save_checked=workflow is not None
    )
    if workflow is not None:
        load = workflow.covered(load, item=True, queryset=queryset)
    before = item_check(iri, load=load)["before"]
    item_hooks = {
        "load": load,
        "before": before
        if workflow is None
        else workflow.covered(before, item=True, queryset=queryset),
    }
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
        etag_func=etag,
        schema_link_or_func=ctx.schema_link(iri),
        context_link_or_func=ctx.context_link(iri),
        **item_hooks,
    )
    def retrieve_row(request, pk: str, obj):
        return obj

    if workflow is None:
        return router

    def stored_check(request):
        """The object check `load` made of the row as it loaded it, made
        again on the row as ``save_checked`` reads it again and locks it
        (``check_stored=``): another request may have moved the row since
        the load."""
        permission = Permission(access.action_iri_for(request.method), iri)

        def check(stored):
            if access.stored_in_reserved_context(stored):
                raise access.ObjectNotFound()
            contexts = contexts_of(workflow.contexts_for, stored)
            # As the README's router checks: unreachable here, where every
            # model's contexts_for reads the rbac_context column checked above.
            if any(access.is_reserved_context(context) for context in contexts):
                raise access.ObjectNotFound()
            with workflow.covering(request, item=True):
                access.check_object_access(request, permission, stored, contexts)

        return check

    def values_of(request, content):
        values = validate_body(request, schema_in, content)
        return {(fields or {}).get(key, key): value for key, value in values.items()}

    @router.post(
        "/",
        response={201: schema},
        url_name=f"{name}-list",
        operation_id=f"{name}_create",
    )
    @scrudful_create(
        location_func=href,
        etag_func=etag,
        before=workflow.covered(before, item=False),
    )
    def create_row(request):
        resolve_user(request)
        content = request_json(request)
        contexts = access.call_contexts_from(
            default_contexts_from,
            access.contexts_body(content),
            where=f"create of {iri}",
        )
        with workflow.covering(request, item=False):
            authorize_write(request, iri, contexts, access.body_mapping(content))
        values = values_of(request, content)
        return workflow.save_checked(
            request,
            instance=None,
            values=values,
            save=lambda: model.objects.create(**values),
            queryset=queryset,
        )

    @router.put(
        "/{pk}/", response=schema, url_name=detail, operation_id=f"{name}_replace"
    )
    @scrudful(
        etag_func=etag,
        schema_link_or_func=ctx.schema_link(iri),
        context_link_or_func=ctx.context_link(iri),
        **item_hooks,
    )
    def replace_row(request, pk: str, obj):
        values = values_of(request, request_json(request))
        return workflow.save_checked(
            request,
            instance=obj,
            values=values,
            save=updater(obj, values),
            queryset=queryset,
            check_stored=stored_check(request),
        )

    return router


def posts_v1(ctx):
    return _read_router(
        ctx,
        model=Post,
        iri=POST,
        schema=PostOutV1,
        name="post",
        workflow=POST_WORKFLOW(label=ctx.label),
        schema_in=PostInV1,
    )


def posts_v2(ctx):
    return _read_router(
        ctx,
        model=Post,
        iri=POST,
        schema=PostOutV2,
        name="post",
        workflow=POST_WORKFLOW(label=ctx.label),
        schema_in=PostInV2,
        fields=V2_FIELDS,
    )


def notes_v1(ctx):
    return _read_router(ctx, model=Note, iri=NOTE, schema=NoteOut, name="note")


def comments_v2(ctx):
    """v2 serves v1's notes as comments (one type, one IRI)."""
    return _read_router(ctx, model=Note, iri=NOTE, schema=NoteOut, name="comment")


#: The legacy status of each refusal's code (scoped-rbac's
#: ``AccessError.code``), else 400.
LEGACY_STATUS = {"permission_denied": 403, "not_found": 404}


def updater(obj, values):
    """The save of an update, for ``ModelWorkflow.write``'s `save`: a
    callable that sets `values` (by model field) on `obj`, the row to
    update, saves it and returns it."""

    def save():
        for name, value in values.items():
            setattr(obj, name, value)
        obj.save()
        return obj

    return save


def _legacy_answer(status, write):
    """The legacy API's answer to `write()`: the post it returns as
    `PostOutV1` at `status`, 204 when it returns ``None``, or a refusal
    `ModelWorkflow.write` and ``.delete`` raise as the legacy body
    ``{"error": <code>, "message": <str>}``. A server error's client gets
    its generic ``default_detail`` (a ``CheckedBodyMismatch``'s
    ``diagnosis``, naming the model, the key, the type IRI and the fields,
    is logged where it is raised)."""
    try:
        post = write()
    except access.AccessError as error:
        return JsonResponse(
            {"error": error.code, "message": error.message},
            status=LEGACY_STATUS.get(error.code, 400),
        )
    except ScrudException as error:
        # A workflow refusal (WorkflowTransitionError, the client's), or a
        # save that wrote what it did not check (CheckedBodyMismatch, a 500:
        # the route's bug, whose diagnosis is for the server's log only).
        message = str(error)
        if error.status_code >= 500:
            message = error.default_detail
        return JsonResponse(
            {"error": error.default_code, "message": message},
            status=error.status_code,
        )
    if post is None:
        return HttpResponse(status=204)
    body = PostOutV1.model_validate(post, from_attributes=True)
    return JsonResponse(body.model_dump(mode="json"), status=status)


def legacy_posts(workflow):
    """The legacy API's posts (a plain ninja ``Router``, scrud's `entry`
    resolving the user): a create is a POST to the list (``post-list``), an
    update a POST to an item (``post-detail``, deliberately not a PUT), and
    a delete a DELETE of it, each written through `workflow`'s
    ``write`` and ``delete`` (`scrud_django.ninja.ModelWorkflow`), labelled
    ``"v0"``, with the model's own field names (`PostInV1`)."""
    router = Router()
    router.add_decorator(entry, mode="view")

    def found(pk):
        return Post.objects.filter(pk=pk).first()

    def missing():
        return JsonResponse({"error": "not_found", "message": "Not found."}, status=404)

    @router.post("/", url_name="post-list", operation_id="legacy_post_create")
    def create_post(request, payload: PostInV1):
        values = payload.model_dump(exclude_unset=True)
        return _legacy_answer(
            201,
            lambda: workflow.write(
                request,
                instance=None,
                values=values,
                save=lambda: Post.objects.create(**values),
                api_label="v0",
            ),
        )

    @router.post("/{pk}/", url_name="post-detail", operation_id="legacy_post_update")
    def update_post(request, pk: int, payload: PostInV1):
        post = found(pk)
        if post is None:
            return missing()
        values = payload.model_dump(exclude_unset=True)
        return _legacy_answer(
            200,
            lambda: workflow.write(
                request,
                instance=post,
                values=values,
                save=updater(post, values),
                api_label="v0",
            ),
        )

    @router.delete("/{pk}/", url_name="post-detail", operation_id="legacy_post_delete")
    def delete_post(request, pk: int):
        post = found(pk)
        if post is None:
            return missing()
        return _legacy_answer(
            204, lambda: workflow.delete(request, instance=post, api_label="v0")
        )

    return router
