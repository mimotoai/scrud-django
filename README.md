# scrud-django
A Django application for SCRUD REST services. Semantic REST API generation.

Requires Python 3.11+ and Django 5.2. Supported databases: SQLite,
PostgreSQL, MySQL 8.4+ and MariaDB 11.4+ (see [Databases](#databases)).

## Installation

```bash
uv add scrud-django
# or: pip install scrud-django
```

django-ninja is part of the base install, and `scrud_django.urls` serves the
API through it. Projects that serve the API through Django REST Framework
install the `drf` extra (see [Staying on DRF](#staying-on-drf)):

```bash
uv add "scrud-django[drf]"
```

(The `ninja` extra of 0.16 stays as an empty alias, so existing requirement
files keep working.)

The `search` extra (haystack) is deprecated in 0.22.0 and will be removed in
0.23.0 (see [Search (deprecated)](#search-deprecated)). To use it until then,
install it:

```bash
uv add "scrud-django[search]"
```

## Server-rendered UI

The optional `scrud_django.ui` app (`pip install "scrud-django[ui]"`) serves
a `text/html` page for every resource type at the site's own URLs
(`/todo-lists/7/`; `/api/` stays JSON only), rendered on the server through
templates and stylesheets stored as resources, layered per RBAC context and
shown exactly as the viewer is authorized, with htmx for editing. Include it
last in the root URLconf: `path("", include("scrud_django.ui.urls"))`. See the
[UI documentation](docs/ui.md) and
[Migrating to 0.17.0](#migrating-to-0170-the-ui-app).

## The API (django-ninja)

scrud-django serves its resource types through
[django-ninja](https://django-ninja.dev), answering as its DRF routes do (the
same statuses, headers and bodies; `tests/test_front_end_parity.py` replays
the same exchanges against both). `include("scrud_django.urls")` mounts
`scrud_django.ninja.api(types=[])`, in the URL namespace `scrud`, and
scoped-rbac's semantic documents at `semantic/` (see
[Configuration](#required)). To serve types of your own, build the API with
them and include it **instead of** `scrud_django.urls`:

```python
# urls.py
from django.urls import include, path

from scrud_django import registration
from scrud_django.ninja import api

scrud_api = api(
    types=[
        registration.json_resource_type_spec(
            # the IRI and slug, then the arguments of
            # registration.json_resource_type but viewset_class and
            # indexing_policy_resource, as keywords
        ),
    ],
)

urlpatterns = [
    path("api/", scrud_api.urls),  # in place of include("scrud_django.urls")
    path("api/semantic/", include("scoped_rbac.semantic_urls")),
]
```

* The factory is `scrud_django.ninja.api(*, types=(), urls_namespace=None,
  ui_types=True, **ninja_kwargs)`, in the URL namespace `scrud` unless
  `urls_namespace` names one (its versioning keywords, `label` first, are
  under [Versioned APIs](#versioned-apis); `version=` is ninja's, the
  OpenAPI document's `info.version`, passed on to `NinjaAPI`). `types` are `TypeSpec`s, from
  `registration.json_resource_type_spec(...)` and
  `registration.computed_resource_type_spec(...)`; it serves them and always
  the built-in types (`json-schema/`, `json-ld/`, `indexing-policies/`,
  `workflow-policies/`, `workflow-policy-revisions/`: every type's Links
  name its schema and context resources there), with the service catalog
  (`services/`), scoped-rbac's role routes and the collection documents. With `ui_types` (the default)
  it also serves the UI app's types when `scrud_django.ui` is installed
  (`ui-components/`, `ui-stylesheets/`, `ui-css/`, `ui-js/`, `ui-branches/`,
  `ui-branch-versions/`, `ui-pushes/`, with their write and read behaviour)
  and the studio's computed types when `scrud_django.ui.studio` is too
  (`ui-branch-items/`, `ui-branch-status/`, `ui-type-catalog/`,
  `ui-selectable-branches/`, `ui-push-previews/`), as `scrud_django.drf.urls`
  serves them on DRF; `ui_types=False` leaves them out (one API of several
  serves them). A type of yours cannot take one of their slugs.
  `json_resource_type_spec(..., options=TypeOptions(...))` gives a spec the
  hooks the keyword arguments do not (`scrud_django.core.types.TypeOptions`:
  write and read behaviour, the methods it serves), merged with `checks`,
  `object_checks` and `content_filter`.
* It serves no interactive docs and no OpenAPI document unless you pass
  `docs_url=` and `openapi_url=` (they go to `NinjaAPI`, as the rest of
  `ninja_kwargs` do); those routes are public. Each operation has an
  `operationId` of its own (`<slug>_list`, `<slug>_retrieve`, ...), so ninja
  logs no duplicate warning; one serving GET and HEAD is listed under both
  methods with that one id (see `ninja-openapi-head-operation-id` in the
  [follow-ups](docs/follow-ups.md)).
* Do not pass `auth=`: `api()` raises `TypeError`. scrud resolves the user of
  every request itself, so an anonymous request gets the anonymous user's
  grants and a hidden item is a 404.
* Authentication is scoped-rbac's `resolve_user`: the
  `SCOPED_RBAC["NINJA_USER"]` hook's user, else `request.auth` (set only on a
  router you add with its own `auth=`, as `api()` takes none), else the
  session's. DRF's `DEFAULT_AUTHENTICATION_CLASSES` are not read, so a Basic
  or token client of a DRF project is the anonymous user on ninja (a
  credential nothing maps is not refused) until a hook maps it. A hook
  returns the user, `None` for the anonymous user, or raises ninja's
  `AuthenticationError` to refuse the credentials (401). For Basic
  credentials:

  ```python
  import base64
  import binascii

  from django.contrib.auth import authenticate
  from ninja.errors import AuthenticationError


  def basic_user(request):
      header = request.headers.get("Authorization", "")
      scheme, _, credentials = header.partition(" ")
      if scheme.lower() != "basic":
          return getattr(request, "user", None)
      try:
          username, _, password = base64.b64decode(credentials).decode().partition(":")
      except (binascii.Error, UnicodeDecodeError):
          raise AuthenticationError() from None
      user = authenticate(request, username=username, password=password)
      if user is None:
          raise AuthenticationError() from None
      return user
  ```

  ```python
  SCOPED_RBAC = {..., "NINJA_USER": "myapp.auth.basic_user"}
  ```

  A hook replaces the session lookup; it does not add to it. With a hook set,
  only its result is the user, so a request without Basic credentials must get
  the session's user from the hook itself (the example returns
  `request.user`), or a logged-in session user becomes anonymous. A hook's
  user who is also the request's session user is CSRF-checked on an unsafe
  request, whether or not Basic credentials came with the cookie. A
  Basic-only client has no session cookie, so a write needs no token (the
  same caveat as below applies). When the session belongs to user A and the
  Basic credentials to user B, the hook gives B and no CSRF check applies (B
  is not the session's user). The hook's Basic user is not CSRF-checked,
  exactly as DRF's `BasicAuthentication` (also CSRF-exempt) is not: a
  browser re-sends cached HTTP Basic credentials on a cross-site request, so
  Basic credentials suit non-browser API clients, not browsers. Send Basic
  credentials only over TLS. See
  `ninja-drf-authenticators` in the follow-ups.

  To keep a DRF project's clients as they are, use scrud's own hook instead,
  which runs DRF's authentication classes on the ninja request (DRF
  installed):

  ```python
  SCOPED_RBAC = {..., "NINJA_USER": "scrud_django.drf.auth.drf_user"}
  ```

  It runs `REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]`, or the
  classes (or dotted paths) of the `SCRUD_DRF_AUTHENTICATION` setting when
  it is set, and the first that authenticates the request gives the user
  (none: the anonymous user). Each client is then the user it is on the DRF
  routes and is refused alike: credentials an authenticator refuses are the
  401 DRF answers (uniform errors on or off), any other error an
  authenticator raises (a `Throttled`, say) is answered as DRF answers it,
  a 401 carries the first authenticator's challenge as `WWW-Authenticate`
  as on DRF (`Basic realm="api"` when Basic authentication comes first;
  none when the session's does, DRF's default), a session user's write
  without a valid CSRF token is a 403 (`CSRF Failed: ...`) as with DRF's
  `SessionAuthentication`, and Basic and token clients need no CSRF token
  (`tests/test_ninja_auth.py` compares each with the DRF route). One
  difference, stricter and safe: when Basic or token authentication comes
  before the session's and a browser sends the session user's own Basic or
  token credentials together with that user's session cookie, DRF takes
  the write as Basic or token (no CSRF check) while ninja's `resolve_user`
  CSRF-checks the session's user however it was found: a write without a
  CSRF token is a 403 on ninja, a 200 on DRF.
* A computed type's `compute(request, key)` receives a plain Django
  `HttpRequest` on ninja (a DRF `Request` on DRF): read `request.GET` and
  `request.user`, not `request.query_params` or `request.data`, and do not
  hand it to a DRF permission's `has_permission(request, view)`. Raise
  `Http404` or `PermissionDenied` (Django's), as the DRF section says: a
  `compute` that raises DRF's own `APIException`s (`NotFound`,
  `ValidationError`, ...) is answered 404 or 400 on DRF but is a 500 on
  ninja.
* `TypeSpec` refuses, when it is built or derived with `dataclasses.replace`
  (`ImproperlyConfigured`): an empty slug or IRI; a slug, IRI, kind or
  `document_media_type` that is not a plain `str` (or `None`, for the
  media type; a subclass's own `==` would decide every comparison of it,
  and its own `__hash__` miss the registries keyed by it); a computed
  type that carries any hook but `compute` (`checks`, `object_checks` and
  `content_filter` would never be asked); a plain spec that reuses a built-in
  type's IRI or slug (use `built_in_type_specs()`); and a built-in type with
  hooks of its own. `json_resource_type_spec` refuses a
  `schema_func`, `context_func` or `indexing_policy_func` that is not
  callable, and `computed_resource_type_spec` a `compute` that is not (both
  `TypeError`); and `register_urls()` of a
  `ResourceTypeRegistration(build_urls=False)` is a `TypeError`. `api()`
  also refuses a slug that is not one URL segment (letters, digits, hyphens
  and underscores; DRF still accepts, for example, a dotted one), a reserved
  slug, and a slug or IRI two types share, before it registers anything.
* A router you add to the API (`scrud_api.add_router(...)`) gets no
  authentication and no CSRF check from scrud: ninja's views are
  CSRF-exempt, and scrud resolves the user only on its own routes. Give it
  its own `auth=`, or scrud's entry checks (the user resolved as on scrud's
  routes, a session user's unsafe request CSRF-checked; a PUT, PATCH,
  DELETE, and a POST carrying `If-Match`, `If-None-Match` or
  `If-Unmodified-Since`, in one transaction on scrud's write database,
  rolled back on a status of 400 or more; a plain POST is in none of the
  entry's):

  ```python
  from ninja import Router
  from scrud_django.ninja.entry import entry

  reports = Router()
  reports.add_decorator(entry, mode="view")
  scrud_api.add_router("reports/", reports)
  ```

* Two APIs in one process need distinct `urls_namespace`s. Links (`href`,
  `Location`, `Link` headers, `services/`) are reversed within the namespace
  the request was resolved under, and the UI finds a type's routes by it.
  Django reverses a namespace's names within its first include only, so an
  API of your own in the default namespace `scrud` beside
  `include("scrud_django.urls")` (also `scrud`) fails: every scrudful route
  of the one included second answers 500 (its HTTP Schema Resource route
  cannot be reversed), and links in the namespace point at the first.
  `manage.py check` reports a scrud API's namespace included more than once
  (`scrud_django.E010`). Include your `api()` in place of
  `scrud_django.urls`, or give it another `urls_namespace`.
* A URLconf of your own `api()` must also `include("scoped_rbac.semantic_urls")`
  once, as `scrud_django.urls` does: the role routes' (`roles/`,
  `role-assignments/`, `user-rbac-policy/`) semantic Links reverse those
  global names, and answer 500 without it.
* `services/` lists the types the serving API routes. A type registered in
  the process that it does not route (another API's, or a UI type on an
  `api(ui_types=False)`) is left out, on both front ends.
* Content negotiation is DRF's with DRF's default renderers (`JSONRenderer`,
  `BrowsableAPIRenderer`): an `Accept` none of a route's renderers serves
  (`Accept: application/xml`) is DRF's 406 (`not_acceptable`), and a
  `?format=` none of them has its 404, on both front ends. ninja does not
  read `REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]`: a project that changes
  it gets DRF's answer from its DRF routes only (follow-up
  `ninja-renderer-settings`). The document routes choose their media type as
  DRF does, and JSON is indented as DRF indents it for
  `Accept: application/json; indent=4`.
* The `ui-css-files` and `ui-js-files` views are the UI app's, at its base,
  whichever front end serves the API. A ninja route never answers
  `text/html`: a request that DRF would answer as HTML (`Accept: text/html`,
  `?format=api`) gets the JSON answer.
* A studio computed type's answer links to the API serving the request, so
  its ETag (the hash of that content) is that API's own: with both front
  ends mounted, the two answers differ only in those links and their ETag.

## Staying on DRF

The Django REST Framework front end is the `drf` extra, in the
`scrud_django.drf` package, and answers as it did before 0.17.0, apart from
the UI app's move off `/api/` (see
[Migrating to 0.17.0: the UI app](#migrating-to-0170-the-ui-app)):

```bash
uv add "scrud-django[drf]"
```

Add `rest_framework` to `INSTALLED_APPS`, set scrud's exception handler, and
include `scrud_django.drf.urls` where the ninja API's `scrud_django.urls`
would go, with scrudful's HTTP Schema Resource route once in the root
URLconf (see [Configuration](#required)):

```python
# settings.py
REST_FRAMEWORK = {
    ...,
    "EXCEPTION_HANDLER": "scrud_django.drf.exceptions.scrud_exception_handler",
}
```

```python
# urls.py (the root URLconf)
from scrudful.rest_framework import hsr_urls

urlpatterns = [
    path("api/", include("scrud_django.drf.urls")),
    path("", include(hsr_urls())),
]
```

`scrud_django.drf.urls` includes scoped-rbac's DRF role routes and its
semantic documents (`semantic/`). Register types of your own on it with
`registration.json_resource_type` (see
[Registering resource types](#registering-resource-types)); the views,
serializers, filters and permissions are in `scrud_django.drf` (see
[Migrating to 0.17.0: the DRF adapter](#migrating-to-0170-the-drf-adapter)).
DRF's authentication classes authenticate these routes as before; to keep
the same clients on a ninja API, use the `scrud_django.drf.auth.drf_user`
hook (see [The API (django-ninja)](#the-api-django-ninja)).

## Your own models with workflow (ninja)

An app's own Django models (not scrud resources) can be served through ninja
with scrud's workflow: its policies, its `scrud_post_save` and
`scrud_post_delete` signals and its `SCRUD_WORKFLOW_ACTIONS`. A model needs no
scrud base class. You write the router from scoped-rbac's public ninja blocks
and add `scrud_django.ninja.workflow_check`, which returns a `ModelWorkflow`:

```python
workflow_check(iri, *, model, schema_out=None, state_of=None, contexts_for=None, label=None)
```

* `iri` is the model's type IRI, the `resource_type` of its policies.
* Pass exactly one of `schema_out` (the state a policy's conditions read is the
  JSON the API answers with, `schema_out`'s `model_dump(mode="json")`) or
  `state_of` (a function of the instance returning a mapping); anything else is
  a `TypeError`. The default state reads an unsaved instance on a create, so
  `schema_out`'s fields the database fills in must be optional (`id: int | None
  = None`), else a create is a `TypeError` that says so; or pass `state_of=`.
* `contexts_for` is the instance's contexts, by default scoped-rbac's
  `object_contexts` (`rbac_contexts`, else `rbac_context`). Pass the same
  function to scoped-rbac's blocks. It gives a `str` (one context) or an
  iterable of `str` (`None` items allowed, as `object_contexts` gives a
  nullable `rbac_context`); anything else (`[ctx, 5]`, say) is a
  `TypeError` naming the model, on a checked save, on a save outside the
  check (the admin, the shell) and on `ModelWorkflow.delete`, not a context
  no policy names (`delete_checked` with a `stored_check` that reads the
  contexts through `contexts_of`, as below, raises it too; a plain
  `.delete()` does not).
* Call it once per model, where the router is built (once per API version
  that serves the model, `label` its label: see
  [Versioned APIs](#versioned-apis)). It also governs the model (below).

The router below is the one `tests/own_models.py` runs (the test suite checks
that the README shows it):

```python
from django.http import HttpResponse
from ninja import Schema
from scoped_rbac import access
from scoped_rbac.ninja import (
    authorize_write,
    checked_list,
    default_contexts_from,
    detail_iri,
    item_check,
    list_check,
    rbac_load,
    request_json,
    resolve_user,
    validate_body,
)
from scoped_rbac.policy import Permission
from scrudful.ninja import ScrudfulRouter, scrudful, scrudful_create, scrudful_list

from scrud_django.core.transitions import contexts_of
from scrud_django.ninja import workflow_check

from .models import Article


class ArticleIn(Schema):
    title: str = ""
    state: str = "draft"
    rbac_context: str = ""


class ArticleOut(Schema):
    # Optional: the workflow reads ArticleOut's JSON of a create's unsaved
    # instance too, which has no primary key yet.
    id: int | None = None
    title: str
    state: str
    rbac_context: str


ARTICLE = "myapp://Article"

# Its workflow reads the JSON the API answers with (ArticleOut's).
ARTICLE_WORKFLOW = workflow_check(ARTICLE, model=Article, schema_out=ArticleOut)

DETAIL = "article-detail"
QUERYSET = Article.objects.all()


def href(request, obj):
    return detail_iri(request, DETAIL, obj.pk)


def rows():
    return QUERYSET.order_by("pk")


# The request and object checks run inside ARTICLE_WORKFLOW.covering: a grant
# conditioned on scrud_workflow allows a POST to the list and a PUT to an item
# (the workflow check then decides the transition), and refuses anything
# else, as on scrud's resource routes. A list's GET is never covered.
# Both item hooks read the row from QUERYSET too, as the load does, when a
# condition (one reading `stored`) is decided on the row.
load = ARTICLE_WORKFLOW.covered(
    rbac_load(Article, ARTICLE, queryset=QUERYSET, post_save_checked=True),
    item=True,
    queryset=QUERYSET,
)
before = item_check(ARTICLE, load=load)["before"]
create_check = {"before": ARTICLE_WORKFLOW.covered(before, item=False)}
item_hooks = {
    "load": load,
    "before": ARTICLE_WORKFLOW.covered(before, item=True, queryset=QUERYSET),
}
listing = list_check(ARTICLE, lambda request, **path_params: rows())


def stored_check(request):
    """The object check ``load`` made of the row as it loaded it, for
    ``save_checked`` and ``delete_checked`` to make again on the row as
    they read it again and lock it (``check_stored=``): another request may
    have moved the row since the load."""
    permission = Permission(access.action_iri_for(request.method), ARTICLE)

    def check(stored):
        # A row in a reserved context is missing, even to a superuser: its
        # column, or any of its contexts (the object check drops those).
        if access.stored_in_reserved_context(stored):
            raise access.ObjectNotFound()
        contexts = contexts_of(ARTICLE_WORKFLOW.contexts_for, stored)
        if any(access.is_reserved_context(context) for context in contexts):
            raise access.ObjectNotFound()
        with ARTICLE_WORKFLOW.covering(request, item=True):
            access.check_object_access(request, permission, stored, contexts)

    return check


def updater(obj, values):
    """The save of an update: `values` set on `obj` (the row as
    ``save_checked`` locked it), then saved."""

    def save():
        for name, value in values.items():
            setattr(obj, name, value)
        obj.save()
        return obj

    return save


router = ScrudfulRouter()


@router.api_operation(
    ["GET", "HEAD"],
    "/",
    response=list[ArticleOut],
    url_name="article-list",
    operation_id="article_list",
)
@scrudful_list(href_func=href, page_size=100, max_page_size=1000, **listing)
def list_articles(request):
    return checked_list(request)


@router.post(
    "/",
    response={201: ArticleOut},
    url_name="article-list",
    operation_id="article_create",
)
@scrudful_create(location_func=href, **create_check)
def create_article(request):
    resolve_user(request)
    content = request_json(request)
    contexts = access.call_contexts_from(
        default_contexts_from,
        access.contexts_body(content),
        where=f"create of {ARTICLE}",
    )
    with ARTICLE_WORKFLOW.covering(request, item=False):
        authorize_write(request, ARTICLE, contexts, access.body_mapping(content))
    values = validate_body(request, ArticleIn, content)
    return ARTICLE_WORKFLOW.save_checked(
        request,
        instance=None,
        values=values,
        save=lambda: Article.objects.create(**values),
        queryset=QUERYSET,
    )


@router.api_operation(
    ["GET", "HEAD"],
    "/{pk}/",
    response=ArticleOut,
    url_name=DETAIL,
    operation_id="article_retrieve",
)
@scrudful(**item_hooks)
def retrieve_article(request, pk: str, obj):
    return obj


@router.put(
    "/{pk}/", response=ArticleOut, url_name=DETAIL, operation_id="article_replace"
)
@scrudful(**item_hooks)
def replace_article(request, pk: str, obj):
    values = validate_body(request, ArticleIn, request_json(request))
    return ARTICLE_WORKFLOW.save_checked(
        request,
        instance=obj,
        values=values,
        save=updater(obj, values),
        queryset=QUERYSET,
        check_stored=stored_check(request),
    )


@router.delete(
    "/{pk}/", response={204: None}, url_name=DETAIL, operation_id="article_destroy"
)
@scrudful(**item_hooks)
def destroy_article(request, pk: str, obj):
    ARTICLE_WORKFLOW.delete_checked(
        request, instance=obj, check_stored=stored_check(request)
    )
    # No content, so no Content-Type (ninja's would be application/json).
    response = HttpResponse(status=204)
    del response["Content-Type"]
    return response
```

* `save_checked` runs the whole write in one transaction: for an update it
  reads the stored row again, locked (`select_for_update`), runs the
  route's object check given as `check_stored=` on that row (above,
  `stored_check`: what `rbac_load` checked of the row as it loaded it,
  checked again where the row is now, in case another request moved it
  meanwhile), runs the workflow check against the stored and the proposed
  state, then copies the stored fields onto `instance` (dropping its cached
  related objects; a write refused before `save` leaves `instance` as you
  passed it, while one refused after it, by scoped-rbac's post-save check
  or `CheckedBodyMismatch`, is rolled back in the database but not on
  `instance`) and runs scoped-rbac's `save_checked` under
  `authorizing_write`, and your `save`.
  Both states are read from the stored row (the proposed one from a copy of
  it with `values` set), never from `instance`: `state_of` and
  `contexts_for` see stored fields and relations only, not a queryset
  annotation or a plain attribute of `instance`. So a router must pass
  every change through `values` and `save`: a field set on the instance
  beforehand is overwritten, and an edit to a cached related object is not
  saved through it (save the relation itself). A create is authorized
  where the row lands: the request's method on the IRI must be allowed on
  the saved row in one of its `contexts_for`, also for a model with no
  `rbac_context` of its own (its contexts read from a relation), which
  scoped-rbac's own post-save check skips (`AccessDenied`, rolled back).
  A create never updates a stored row: Django's `save()` of an instance
  whose primary key is stored updates that row, which would skip the
  update's object check, its readability check and the transition from
  its stored state. A create's `values` may name the primary key as
  `pk`, by the field's name or by its `attname`; for a multi-table child
  also by an ancestor's primary key (`id`) or the parent link
  (`<parent>_ptr` or `<parent>_ptr_id`), as saving the child with it
  would update the ancestor's row. Naming `pk` also names each parent's
  key Django's `Model.pk` setter sets (a parent whose link is not the
  primary key: a child with a primary key of its own, or a second
  parent), each refused or looked up on its own model. A key the
  database assigns (the
  model's primary key, or its multi-table root ancestor's, is an
  `AutoField`, `BigAutoField` or `SmallAutoField`) is refused, stored or
  free, before any lookup and before the workflow check reads the
  proposed state, with `scrud_django.exceptions.RequestFieldsInvalidError`
  (400, code `invalid`, its `errors` keyed by the name `values` used):
  leave it out (a free one would also take an id a PostgreSQL sequence
  gives later), or give it `None`, which names no key: the database
  assigns it. `None` names no key either for a primary key with a
  `default` (a UUID's `uuid4`, say), which Django's save fills, so a
  body whose optional key is `None` creates a row with a fresh key
  (unless it also names the key by another name: `{"pk": None, "id":
  <uuid>}` is refused after `save`, follow-up
  `checked-create-contradicting-key-names`). A
  key value the field cannot take (`"abc"` for an integer key, infinity,
  an integer outside the range the write database's column holds for
  the field, `integer_field_range`: 32 bits for an `IntegerField` on
  PostgreSQL, MySQL and MariaDB, 64 on SQLite, or `None` for a key the
  save does not fill: a natural key, or a primary key with only a
  `db_default`) is the same 400, also refused before the proposed state
  is read (a `schema_out` state could not read it). A key given as a
  model instance (a parent link by its name, `<parent>_ptr`) is read as
  Django's descriptor sets it: the instance's value of the field the link
  targets, not its `pk` (they differ for a subclass instance with a
  primary key of its own). A key the client chooses (a
  natural key, or a primary key with a `default` the client may supply,
  such as a UUID) is looked up after the workflow check, on the model's
  row and each ancestor's: when one is stored the create is refused with
  the same 400, the same answer whether or not the requester may read
  that row, and when none is the row is created. The lookup takes no
  lock, and only gives the friendlier 400: a row a concurrent write
  stores with the key after it is caught by the check after `save`
  below (the model's own row only: an ancestor's is the follow-up
  `checked-create-mti-parent-race`), or by the database's unique
  constraint (the insert fails: a clash on the model's own table). A
  composite primary key (Django 5.2's `CompositePrimaryKey`) named as
  `pk` (a tuple) is named and looked up like any key the client chooses
  (untested); a create naming a stored one by its member fields (`a`
  and `b` of `CompositePrimaryKey("a", "b")`) is not, and is caught only
  after `save`, as below. After `save`, the object it returns must be a
  row of the workflow's own model that `save` inserted (Django's
  `post_save` with `created`, of the model's concrete class, sent in the
  write); otherwise the write is rolled back,
  with the same `RequestFieldsInvalidError` when `values` names its key
  and `save` updated that row (a `post_save` of it without `created`: a
  concurrent write stored it after the lookup), else `CheckedBodyMismatch`
  (your `save` updated a stored row of another key, inserted an instance
  of another model, a subclass included, or wrote by a means that sends no
  `post_save`, such as a queryset `update` or `bulk_create`). A `save`
  that inserts the key `values` names by such a means (`bulk_create`, raw
  SQL, or a checked create of the same model nested in it) and then saves
  that row again cannot be told from the concurrent write: it gets the
  client's 400, unlogged, not the 500. So a create's `save` must insert
  an instance of the workflow's own concrete model, once. A model whose
  own `save()` derives its natural key (from other fields, say) should
  have the route put that key in `values`, so that a clash with a stored
  row is the client's 400 rather than the 500 of a save that updated a
  row no key named. The workflow checks the save against
  `router.db_for_write(model)`: a create whose instance a database router
  sends to another alias (one picking it from the instance,
  `db_for_write(model, instance=obj)`) gets scoped-rbac's
  `ImproperlyConfigured` (the save cannot be checked or rolled back), a
  500, before the workflow's own check, while a router that reads the
  instance and answers the same alias passes; `CheckedBodyMismatch` is for
  a save that returns a row of that database it did not insert there. The
  rollback covers that database only (the transaction is opened on it), so
  a route's `save` must not go to another alias: its row may stay there.
  That check sees the workflow model's own row only:
  when a multi-table child is saved, Django updates or inserts each
  ancestor's row without a signal of its own, so a save that writes onto
  a stored ancestor row is not seen. Never let a `save`, a create's or
  an update's, set a key itself: the model's own primary key (even one
  it restores before returning: a save that sets it to another row's,
  saves, then restores it has written that row), a parent's key, or a
  parent link (`<parent>_ptr` or `<parent>_ptr_id`). Each writes another
  row, and no check reads it: the key checks read `values`. Build the
  instance from `values`, which they have checked (follow-up
  `checked-create-mti-parent-race`).
  An update never writes another row through a key: its `values` may name
  the row's keys (`pk`, the primary key's name or `attname`, and for a
  multi-table child each ancestor's primary key and parent link,
  `<parent>_ptr` or `<parent>_ptr_id`) only with the values the stored
  row holds, compared as the field stores them, so a client echoing a key
  back is accepted, in any form the field takes (`"7"` for `7`, a UUID as
  its text): the object `save` returns is given the stored value of each
  key it holds equal to the stored one in another form (an echoed key,
  or a multi-table child's parent link, which Django's save copies from
  the parent's key as your `save` set it), so that scoped-rbac's
  `PrimaryKeyChanged`, which compares the saved object's primary key as
  it is after the save, sees the stored one (a `post_save` receiver of
  the save still sees the form your `save` set). Another value (`None`
  included) is refused after `check_stored` and before the workflow
  check, with the same
  `RequestFieldsInvalidError` (400, keyed by the name used, "A key cannot
  be changed."), and a value the field cannot take is the create's 400.
  Saving a multi-table child with another parent's key saves that
  parent's row at it, overwriting another row, which scoped-rbac's
  `PrimaryKeyChanged` (the model's own primary key only) does not see for
  a child with a primary key of its own or for a second parent. Naming
  `pk` sets each parent's key whose link is not the primary key too
  (Django's `Model.pk` setter), so `pk` must hold each of those as well:
  name a child's own key by its field's name instead.
  The transaction commits, and `scrud_post_save` and the `SCRUD_WORKFLOW_ACTIONS` for the IRI
  run on commit, with `sender` the model class, `instance`, `resource_type_uri`
  the IRI, `using` the write's database, `user` and `prior_content`, and
  `decision`, `transitions`, `transition_data` and `transition_error`
  computed from `state_of`, as for a resource. The outbox records an own
  model's writes too: its `content` is the decision's proposed state (`None`
  for a delete). `save_checked` sends the workflow check's decision (`checked`
  true). What it guarantees is that the checked values are saved, field by
  field as the field stores them, and that the transitions are the
  authorized ones: when `save` wrote something other than the checked
  values (a `Model.save` override, say), so that a field of `values` holds
  another value in the saved row, or the saved row's transitions are not
  the authorized ones, it raises
  `scrud_django.exceptions.CheckedBodyMismatch` (a 500), rolls the write back
  and sends nothing. The client gets its generic message as the problem's
  `detail`; its `diagnosis` (the model, the primary key, the type IRI and
  the fields that differ) is logged once at ERROR on `scrud_django.errors`
  where it is raised, answered or not.
  Values are compared as their fields store them (an aware
  datetime at another offset, or a decimal at another scale, is the same
  value), by `==` of the values the field prepares: a JSON field's `1`,
  `1.0` and `true` are one value (follow-up `checked-write-json-equality`).
  A value the database assigns, such as a create's primary key,
  is not compared. An instance in no context, `contexts_for` giving none, is
  checked and reported under the settings default, in context `None`. `save`
  must return the one instance it saved (a `TypeError` otherwise).
  `delete_checked` locks the row the same way
  (a 404 when another request deleted it meanwhile, and no signal), runs
  its `check_stored=` on it, and sends
  `scrud_post_delete` on commit, with the `user`. `check_stored=` is for
  an update or a delete: passed to a create (`instance` `None`, no stored
  row to check) it is a `TypeError`, never skipped.
* Per-transition grants (conditioned on `scrud_workflow`) work because the
  router wraps its request and object checks with `covering` and `covered`,
  which run them inside `authorizing_write`: a grant conditioned on
  `scrud_workflow` then allows a POST to the list and a PUT to an item, and the
  workflow check decides the transition, as on scrud's resource routes. Without
  the wrapper such a grant allows nothing. A covered check is allowed on the
  promise that the workflow check follows: wrap only the checks of a POST to
  the list or a PUT to an item whose write goes through
  `ModelWorkflow.save_checked`. A covered route that saves any other way lets
  those grants write unchecked.
* An item route's checks read the operation's facts (`stored`, `proposed`;
  see "Conditions that read the requester and the operation") as scrud's
  resource item routes do, though scoped-rbac's `before` and `rbac_load`
  make a strict request check. `covered` asks the request check of a GET,
  HEAD, PUT, PATCH or DELETE before the lookup first, where `stored` and
  `prior_states` are unknown: a condition decided there decides (a refusal
  is a 403, a missing row's too), and one it cannot decide (one reading
  `stored`, or a field the request lacks: any field on a body-less GET,
  HEAD or DELETE, one a PUT's body leaves out) is decided on the row the
  route names (the row of `covered`'s `queryset`, whose `lookup` field is
  the path parameter: pass the load's queryset and lookup, as above; by
  default the model's base manager and `pk`, and a route without that path
  parameter raises `ImproperlyConfigured`, as does a hook that loads
  another row; when there is none, the hook's checks read `stored` as
  unknown, so a condition reading it is a 404, whatever row the hook's
  own lookup finds): the hook runs with that row as `stored` and its
  fields (the model's `to_cel()`; none for a model
  without one) in its request and object checks (a PUT's body as
  `proposed`), and a refusal there is a 403 for a reader of the row and a
  404 for anyone else, as the object check hides it. This widens a
  conditional-only grant on fields the request lacks, as on scrud's item
  routes (`title != "t"` on a DELETE of a model with `to_cel()` now takes
  effect, decided on the row). The row is looked up in `item_check`'s
  `before`, which runs before ninja's throttles: a deferred request for a
  missing row is a 404 that no throttle counts. `stored` of a governed
  model's row is the workflow's state of it (`state_of`, or `schema_out`'s
  JSON), the content a PUT records for its later checks; it can differ
  from the plain fields a condition reads through `to_cel()` (a `Post`'s
  `stored` is `{"state", "title"}`, its fields also `body` and
  `rbac_context`). The update's and the delete's checks on the row as
  locked (`check_stored=`) read it too. `ModelWorkflow.write` and `.delete`
  defer the same, to their object check on the row as locked.
* The policies for a model are `WorkflowPolicy` resources whose `resource_type`
  is the model's IRI, or `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]`, as for
  a scrud type (see Workflow policies; a revisioned policy's adoption checks
  the model's rows too). The system checks E002, E003, E005, E021, W001
  and W015 cover them, and W006 accepts a governed model's IRI.
* A save of a governed model outside `save_checked` (the admin, the shell, a
  management command, an endpoint that forgot the check) is not refused: each
  context where it is invalid is logged as a warning on the
  `scrud_django.workflow` logger, as for a resource. Whether such saves should
  be refused is open (scrud-django's GitLab issue #56,
  https://gitlab.com/dcharbon/scrud-django/-/issues/56). Server code that has
  done the check itself wraps its saves in
  `scrud_django.core.transitions.checked_save(Model)`. As for a resource,
  `QuerySet.update()`, `bulk_create()` and `bulk_update()` send no signals and
  are not logged. The model's `state_of` and `contexts_for` run on every such
  save too: one that raises, or a `contexts_for` giving other than `str`
  contexts, fails it (in the admin, say).
* Deletes are not checked against the workflow, only authorized (follow-up
  `delete-no-workflow-check`).
* The router is written by hand because scoped-rbac 0.12.1's `crud_router`
  takes no extra checks (follow-up `scoped-rbac-crud-router-checks`). It
  leaves out what `crud_router` does beyond these blocks: its OPTIONS
  `allowed` hook (the private `_allowed_as_drf`; scrudful decides `Allow`
  from each method's `before` and `load` instead), its running a conditional
  create in one transaction (the private `_conditional_create_atomic`; the
  example's model has no validators, so a create takes no precondition), the
  detail-route mark (`DETAIL_MARK`, not exported), the PATCH route, and the
  schema and context links (`scoped_rbac.semantic`, which needs a type IRI
  without `/`). The router's own checks run before the write transaction, on
  the row as loaded; its update and delete make the object check again on
  the row as locked by passing it as `check_stored=`. A router that leaves
  `check_stored=` out acts on a row another request moved after its load,
  to a context the user may not write (follow-up
  `own-model-load-to-lock-race`).

The demo's `articles` app (`demo/articles/`) is a working copy: a model whose
policy has a draft and a published state.

## Types defined through the API

A resource type can come into existence at runtime, through the resource API,
and be served at once by every API that serves its family, with no restart and
no code. Two built-in types do it: a `TypeFamily` resource (type
`http://api.openteams.com/json-ld/TypeFamily`, slug `type-families`) names a
**family**, the type IRIs under a prefix, and a `TypeDefinition` resource
(`http://api.openteams.com/json-ld/TypeDefinition`, slug `type-definitions`)
defines one type: its `type_uri`, `slug`, `schema` (JSON Schema) and `context`
(JSON-LD), and optionally `served` and `rbac_context`. Both are ordinary
resources (grants, conditional requests, the deprecated haystack search
adapter if configured, the UI and the outbox apply),
and every ninja `api()` serves them, as it serves `WorkflowPolicy`.
`api(..., families=False)` leaves out the two built-in types and the family
router, and that API serves, lists and looks up no family type: its services
catalog lists none, its collection documents answer 404 for one, and the UI
bound to it serves none of their pages (each decided per request or per bound
API; a lookup made without a request, by version label alone, cannot tell two
unversioned APIs apart); `families=True` is the default, and
`api(based_on=...)` carries the base's choice.

```python
from scrud_django.core.types import TypeOptions
from scrud_django.families import type_family

# A family fixed in code: types under it get these options (hooks, ...).
type_family("https://example.com/types/", options=TypeOptions(...))
```

A family is declared in code with `type_family(prefix, *, options=...)`, which
raises `ValueError` for a prefix that is not an absolute IRI ending in `/` or
`#`, that equals, nests in or contains another code family's, or for `options`
with a `compute` (a family serves stored JSON types, never computed ones). A
family is also declared through a `TypeFamily` resource (`prefix`, and
`versions`, the API version labels that serve it; absent, every API does). A
prefix may be both: the code
declaration supplies the options and the stored resource the versions. Families
do not nest or overlap, and a family may not cover an IRI that code claims (a
type of `api(types=...)`, a built-in type or an own-model router's document).
An unversioned API serves only families that name no versions. A `TypeFamily`
is refused (400, `type-family-invalid`) for a prefix that is not an IRI ending
in `/` or `#`, that nests or overlaps another family, that covers a
code-claimed IRI, or whose `versions` would shadow a later route of a version
it widens to; changing a prefix, or deleting the family, while types are under
it is refused (409, `type-family-in-use`).

```http
POST /api/type-families/
{"prefix": "https://example.com/types/", "versions": ["v1"]}

POST /api/type-definitions/
{"type_uri": "https://example.com/types/note", "slug": "notes",
 "schema": {"type": "object", "properties": {"text": {"type": "string"}}},
 "context": {"@context": {"text": "https://example.com/types/note/text"}}}
```

After the second request `GET /api/notes/` lists the type's resources, and
`POST`, `PUT`, `DELETE` and `OPTIONS` work on it, in every API that serves the
family, as for a type written in code: the same documents, `Link` headers,
ETags, grants and workflow. Only a type a `TypeDefinition` defines is served:
a `ResourceType` row stored under a family's prefix without a definition (one
a server wrote itself) is not. A definition's `type_uri` must be at most 200
characters, without whitespace, under exactly one family (and not its prefix
itself), not claimed by code and not another definition's; its `slug` is one URL segment of letters, digits, hyphens and
underscores, at most 255 characters (its column's length), not reserved for a
route of scrud's own (nor for the UI's pages), not a slug a route declared in
code serves, not another stored type's, and not one a later view of any API
that serves the family mounts (the family would be shadowed). The `schema` may
use `$ref` only inside itself, and `rbac_context`, if the schema places it, is
absent or a top-level string property. A refused definition answers 400,
`type-definition-invalid`.

`type_uri` and `slug` are fixed once the definition exists (a PUT that changes
either is refused). `revision` is assigned by the server: 1 on create, one more
on a write that changes the `schema` or the `context`; a value the client sends
is overwritten. The type's `ResourceType` row is updated in place; earlier
revisions live in the definition's own reversion history, so every revision
stays recoverable. A write whose schema would reject a resource already stored
is refused, as is deleting a definition (409, `type-in-use`) while resources of
the type exist. `served` maps an API version label (or `"*"`, any other,
unversioned APIs included) to the revision it serves, and for now only
`"latest"` is accepted: serving an older revision needs a compatibility check
that comes later (issue #65, "S9"). Until then, every API that serves the family
serves the latest revision.

A family's routes (`<slug>/` and `<slug>/<key>/`, route names `family-list`
and `family-detail`, OpenAPI operation ids `family_list` to `family_destroy`)
are one router per API, mounted after every other route, on a path converter
that matches a slug only when a type defined under a family that API serves
has it (exactly, whatever the database's collation), code has not claimed its
IRI, and no route of the API (or of the UI) fixes that slug. A path no family type
owns falls through to the rest of the URLconf, as if the router were absent. A
family type's links (item `href`, `Location`, schema and context links, the
services catalog) are built by `core.urls.type_reverse` within the version that
served the request, so a link never leaves the version, and the services
catalog lists the family types the requesting API serves. The UI serves a
family type's pages in the version it is bound to, and embeds work on family
routes; the collection documents its list links to
(`collections-json-schema/<slug>/`, `collections-json-ld/<slug>/`) answer in
every API that serves it, versions included, and 404 in any other (one built
with `families=False`, or a version that does not serve it). In a describe-mode hypermedia document a family route names no schema
or context link, as no type is known without a request (`docs/follow-ups.md`,
`family-describe-links`).

DRF serves families too: `scrud_django.drf.urls` ends with the same router
(`scrud_django.drf.families.family_urls()`, route names `family-list` and
`family-detail`, kwargs `type_slug` and `slug`, served by
`FamilyResourceViewSet`), answering as ninja's does. A code family's hooks
(`TypeOptions`) apply there as on ninja: its `methods` (a method left out is
405 once the request check passed, and OPTIONS leaves it out of `Allow`), its
`read_view` (an item's content and ETag, a list's envelopes and ETag), its
`list_rows`, `content_filter`, `checks` and `object_checks`, and its write
hooks (`prepare_write` is given a copy of the body and returns the body
validated and saved; `after_write`'s answer is the write's). A DRF code type
served by plain `ResourceViewSet` honours only its `checks` and
`object_checks` (and `json_resource_type`'s `content_filter=`), not these
(`docs/follow-ups.md`, `drf-prepare-write`).
An app that composes its own DRF URL list from the registration helpers
instead of including `scrud_django.drf.urls` adds `family_urls()` last, or
leaves it out to serve no family types. A DRF code type's slug is a fixed
slug, so a definition cannot take it.

Family types are served only through Django's sync (WSGI) handler. Under ASGI
Django resolves a path on the event loop, where the family lookups cannot read
the database: there they answer as if no family existed (a family type's path
is a 404, every other path answers as without families), and the first such
lookup in the process logs a warning on the `scrud_django.urls` logger
(`docs/follow-ups.md`, `family-asgi`).

Writing a `TypeFamily` or a `TypeDefinition` is administrative, as writing a
`WorkflowPolicy` is: grants on the type in a context alone decide it. Whoever
may POST a `TypeDefinition` in a context can create a type, any schema and
context, under any family and serve it to every API that serves the family,
and one who may PUT a `TypeFamily` decides which APIs serve it; treat
`http.POST`, `http.PUT` and `http.DELETE` on
`http://api.openteams.com/json-ld/TypeFamily` and
`http://api.openteams.com/json-ld/TypeDefinition` as administrative grants. The
grants a new type's resources need are the ordinary ones, on the type's IRI.

A schema change through a `TypeDefinition` is checked against every stored
resource of the type, and its refusal names how many fail and up to 5 of their
keys, whatever the writer may read: a writer of definitions learns that much
of resources they may not read (definition writes being administrative).

`manage.py check --database default` warns (`scrud_django.W012`) where a type
IRI that code claims falls under the prefix of a stored family, naming both:
the family was stored before the code claimed the IRI. The code-declared type
wins: the family router never serves that IRI, and a definition of it stays
stored but is not served. Concurrent writes of families and definitions, and a stored-resource
scan that races a resource written at the same time, can pass the checks
together (`docs/follow-ups.md`, `family-write-races`).

## Versioned APIs

A production API has to change without breaking the clients it already has.
`scrud_django.ninja.api(label=...)` builds one **version** of a scrud API,
identified by its label,
and several versions are served side by side by one Django process, each a
mounted API with its own resources, its own prefix, its own URL namespace and
its own OpenAPI document. A later version can add resources, change an
own-model or computed resource's representation in breaking ways (field
names, nesting, schema), drop a resource or serve it under another slug,
while the earlier ones keep answering exactly as before. A version is
declared as an earlier one plus additions, minus removals, with
replacements: a resource nobody changed is not declared again.

A resource served by several versions is **one resource**: the same type
IRI, the same row, the same primary key (`/v1/posts/7/` and `/x/v2/posts/7/`
are one post). Its RBAC grants, its workflow policies and its state machine
belong to the type, not to a version: a role that may edit posts may do so
through every version that serves them, and a transition is decided the same
way whichever version carried the write. Every link a version emits points
into that version.

Versioning is a ninja feature: the DRF front end is not versioned
(`DEFAULT_VERSIONING_CLASS` stays unsupported), and versions are chosen by
URL path only, never by header or media type. An unversioned `api()`
answers as it did before.

### Declaring versions

The URLconf below is the one `tests/versioned_urls.py` runs (the test suite
checks that the README shows it): a hand-written `/v0/` beside the scrud
versions `v1` and `v2`, `v2` under an outer namespace, and the UI.

```python
import ninja
from django.urls import include, path

import scrud_django.ninja

from .versioned import (
    POST_WORKFLOW,
    comments_v2,
    folders_spec,
    legacy_posts,
    notes_v1,
    posts_v1,
    posts_v2,
    tags_spec,
    todo_lists_spec,
    word_count_v1,
    word_count_v2,
)

V0 = ninja.NinjaAPI(urls_namespace="legacy")
V1 = scrud_django.ninja.api(
    label="v1",
    types=[todo_lists_spec, folders_spec, word_count_v1],
    routers={"posts/": posts_v1, "notes/": notes_v1},
    docs_url="/docs",
    openapi_url="/openapi.json",
)
V2 = scrud_django.ninja.api(
    label="v2",
    based_on=V1,
    replace={
        "posts/": posts_v2,
        "word-count": word_count_v2,
        "todo-lists": todo_lists_spec.with_slug("todo-items"),
    },
    add=[tags_spec],
    add_routers={"comments/": comments_v2},
    remove=["notes/"],
    docs_url="/docs",
    openapi_url="/openapi.json",
)

#: The legacy API's workflow of posts: unversioned (the legacy API is no
#: scrud version). It registers the versions' one state (`post_state`), and
#: as Post is governed by versions, its writes are checked with the
#: governing registration's state, as v1's and v2's are.
V0_POST_WORKFLOW = POST_WORKFLOW()
V0.add_router("posts/", legacy_posts(V0_POST_WORKFLOW))

urlpatterns = [
    path("v0/", V0.urls),
    path("v1/", V1.urls),
    path("x/", include(([path("v2/", V2.urls)], "x"))),
    path("semantic/", include("scoped_rbac.semantic_urls")),
    path("", include("scrud_django.ui.urls")),
]
```

* `label` names the version: it is a plain `str` (not a subclass) matching
  `^[a-z0-9][a-z0-9._-]*\Z` whole (so no trailing newline), has at
  most 64 characters and is unique in the process. The version's URL
  namespace is `scrud-<label>` (`scrud-v1`) unless `urls_namespace` names
  one (a plain non-empty `str` without `:`, whitespace, a control
  character (Unicode Cc), a line or paragraph separator, or a lone
  surrogate), never `scrud`, the unversioned API's (`ImproperlyConfigured`).
  The registration helpers' `label=` (`TypeSpec.register`, `add_service`,
  `register_role_services`, `workflow_check`, `govern`,
  `core.types.register_type_options`) take only a
  version label (as above; `ValueError` otherwise, as `serving_as` raises
  it). A
  label's declaration is fixed for the process: declaring it again alike
  (the same types under the same slugs, the same router prefixes and the
  same namespace: a URLconf imported twice, or a second URLconf routing
  the same version) registers it again in place; with another served set,
  another namespace, deprecation or OpenAPI `version`, or another spec
  (hooks, schema or context function, ...) or workflow state for a type or
  model it serves (a governed model's
  `contexts_for` and `state_of` compared by the same by-value rule as
  hooks, below, so an inline lambda built again alike is the same; a
  workflow built with `schema_out=` instead of `state_of` has that class
  compared, by `==`), it is
  `ImproperlyConfigured`. A first build that fails declares nothing. A
  label is built by one `api()` call at a time: building it within its own
  build (a router factory of the version calling `api()` with its label,
  directly or through another label's build) is `ImproperlyConfigured`
  before its served set is checked or anything is registered. Test
  URLconfs that declare one label differently need distinct labels (a label
  is declared once per process).
  Without `label`, `api()` is unversioned, in the namespace `scrud`: it
  takes `types` and `routers` as below, but none of the versioning
  keywords (`based_on`, `add`, `add_routers`, `replace`, `remove`,
  `deprecated`, `sunset`, `deprecation_link`, `sunset_link`: a
  `TypeError`).
* `types` are the version's `TypeSpec`s (stored and computed types), as for
  an unversioned API; every version also serves the built-in types, the
  service catalog, scoped-rbac's role routes and, with `ui_types`, the UI's
  types. `routers` maps a prefix (`"posts/"`) to an own-model **router
  factory**, `callable(ctx) -> Router`, which `api()` calls with the
  version's context (below) and mounts after scrud's routes. A version takes
  factories only, not router instances (`TypeError`): each version builds
  its own routers, so that their links and HTTP Schema Resources are its
  own. An unversioned API still takes a `ninja.Router` instance.
* `based_on` (an API `api()` built) copies that API's **declaration**, its
  specs and router factories, not its built routers; `remove` (slugs and
  prefixes), then `replace` (a slug to a `TypeSpec`, a prefix to a factory),
  then `add` (specs) and `add_routers` (prefixes to factories) change it.
  Removing or replacing a key the base lacks, or adding one it has, is
  `ImproperlyConfigured`; `types` or `routers` beside `based_on` is a
  `TypeError`. Everything is built afresh for the new version: `v2` above
  serves `v1`'s `folders` (and the built-in and UI types) without declaring
  them again, and replaces `word-count` under the same IRI, all with `v2`'s
  links. The declaration is the types and the router factories only:
  neither `ui_types` nor django-ninja's own keywords (`docs_url`,
  `openapi_url`, `version`, ...) are carried over, so each version passes
  its own (`v2` above passes `docs_url` and `openapi_url` again).
* `api()` returns a `scrud_django.ninja.versions.ScrudNinjaAPI`, a
  `NinjaAPI` subclass, whose `scrud_version` (the `ApiVersion`: label,
  namespace, deprecation), `scrud_context`, `scrud_declaration` (what a later
  version is based on), `scrud_specs` (every spec it serves) and
  `scrud_routers` (the routers it mounted, by prefix) describe it. An
  unversioned `api()` returns one too, with `scrud_version` `None`.

A router factory receives a `scrud_django.ninja.versions.ApiContext`: its
`label` (the label; `None` for an unversioned API) and `urls_namespace`
(the short namespace, `scrud-v2`), and:

* `ctx.full_namespace()`: the namespace the URLconf routes the API in, outer
  namespaces included (`x:scrud-v2`), found from the URLconf, not guessed;
* `ctx.reverse(name, *, args=(), kwargs=None, request=None)`: a route of
  this API, reversed within its full namespace only (absolute given a
  request; `NoReverseMatch` when the API has no such route, never another
  API's route);
* `ctx.register_documents(iri, *, schema=None, context=None,
  input_schema=None)`: the type's JSON Schema and JSON-LD context as this
  version generates them (each a mapping, or a callable of no arguments
  returning one, called when served, and the schemas also when the system
  checks run: a callable that raises a database error there, say for want
  of a table `migrate` has not created yet, is `scrud_django.W011`), and
  the JSON Schema of the body it accepts (`input_schema`, never served:
  what `scrud_django.E018` compares, falling back to `schema`). Call it
  from the factory, on the context it is called with: a version serves
  them under the slug of the prefix the router is mounted at (below), and
  a factory registering through a context of another label than the API
  being built (another version's, or unversioned in a version) is
  `ImproperlyConfigured`;
* `ctx.schema_link(iri)` and `ctx.context_link(iri)`: `@scrudful`'s
  `schema_link_or_func` and `context_link_or_func` naming those documents
  (an unversioned API's are scoped-rbac's global `semantic/` documents, as
  before).

An outline of a factory. `posts_v2` and `_read_router` in
`tests/versioned.py` are the complete, tested one: a list, an item, a
create and an update. Its update passes `check_stored=` to `save_checked`,
as the [own-models router](#your-own-models-with-workflow-ninja)'s does, so
a row moved after its load is refused. Here `post_context` and `etag_of`
stand for your own JSON-LD context and ETag functions, and `item_hooks` for
the `load` and `before` hooks built as in
[Your own models with workflow](#your-own-models-with-workflow-ninja),
wrapped by `workflow.covered`:

```python
def posts_v2(ctx):
    # The version's workflow of Post, built for its label, with the one
    # canonical state every version passes (below): the router's create and
    # update write through workflow.save_checked.
    workflow = POST_WORKFLOW(label=ctx.label)
    ctx.register_documents(
        POST,
        schema=PostOutV2.json_schema,
        context=post_context,
        input_schema=PostInV2.json_schema,
    )

    def href(request, obj):
        return ctx.reverse("post-detail", kwargs={"pk": obj.pk}, request=request)

    router = ScrudfulRouter()

    @router.api_operation(
        ["GET", "HEAD"],
        "/{pk}/",
        response=PostOutV2,
        url_name="post-detail",
        operation_id="post_retrieve",
    )
    @scrudful(
        etag_func=etag_of(PostOutV2),
        schema_link_or_func=ctx.schema_link(POST),
        context_link_or_func=ctx.context_link(POST),
        **item_hooks,
    )
    def retrieve_post(request, pk: str, obj):
        return obj

    ...
    return router
```

`manage.py check` reports what one version, or the versions together, would
serve wrongly (each an Error, except the Warning `W011`; all with Django's
`urls` tag):

* `scrud_django.E010`: a version's namespace included more than once in the
  same full namespace;
* `scrud_django.E014`: a version routed under several namespaces
  (`a:scrud-v1` and `b:scrud-v1`), or declared by the URLconf but not routed;
* `scrud_django.E015`: within a version, a slug served twice (two types, a
  type and a router's prefix, or either and a route of scrud's own), or a type
  IRI served under two slugs. A version `api()` builds refuses its own types
  sharing a slug or an IRI, or taking a reserved slug, before E015 runs
  (`ImproperlyConfigured` from `api()`), so E015 reports only what involves
  an own-model router's prefix; an IRI a router serves is not seen (follow-up
  `versioned-e015-own-model-iris`);
* `scrud_django.E016`: a stored type served by versions with different specs,
  or its IRI served as a computed type by another version (both of which
  the registration already refuses, `ImproperlyConfigured`: see "Same
  resource, same rules");
* `scrud_django.E017`: an own model governed by versions with different
  states (below);
* `scrud_django.E018`: a type whose versions place `rbac_context`
  differently in the documents they generate for it (below): an own-model
  router's (`ctx.register_documents`, its `input_schema`, else its
  `schema`) and a computed type's (its spec's schema). It calls a document
  callable to read it, follows local `$ref`s (a self-referencing model's
  root `$ref`, percent-encoded pointers too) and reads an Enum's type as
  its JSON type (a `str` Enum is a string, an `int` Enum an integer;
  `rbac_context` reached by several models of a union has all their
  types); a schema it cannot read (a class, what is not a JSON Schema
  object, a `$ref` pointing at nothing) is reported as an E018 too, naming
  the type and the version. It walks `properties` (through `$ref`, `allOf`,
  `anyOf` and `oneOf`) only: an `rbac_context` under `items` or
  `additionalProperties` is not seen. The schema `false` admits nothing,
  as `enum: []` does, and differs from `true` (anything);
* `scrud_django.W011` (a Warning): a document callable that raised a
  database error (`django.db.DatabaseError`, or `InterfaceError`: a
  closed or unusable connection) when the checks called it,
  naming the type, the version and the exception; E018 leaves that version
  out of its comparison. When the default database's connection is
  inside an atomic block (a test's transaction, an `ATOMIC_REQUESTS`
  request) the call runs under a savepoint there, so a failed query does
  not abort the enclosing PostgreSQL transaction; otherwise it is called
  as it is, with no wrapper, which opens no connection (a callable that
  queries opens its own). A callable that queries another database alias
  is not wrapped. Any other exception from the call
  is an E018;
* `scrud_django.E019`: a version whose types' routes (`<slug>-list`,
  `<slug>-detail`) do not reverse within its namespace as scrud reverses its
  links (a prefix that captures a path parameter, say);
* `scrud_django_ui.E003`: the UI cannot tell which version to read through
  (see [the UI](#the-ui-and-versions)).

### Mount locations and namespaces

A version may be mounted at any prefix (`/v1/`, `/api/v1/`, `/svc/api/`)
and under any outer namespace (`v2` above is at `/x/v2/`, in `x:scrud-v2`).
Every link a version emits is reversed within its full namespace: item
`href`s, `Location`, the `Link` headers (schema, context, HTTP Schema
Resource), pagination links, the `services/` catalog, a workflow policy's URL
in an error body, its HTTP Schema Resources and its documents. Within a
version, a reverse that fails never falls back to another API's route or to
a route outside any namespace: it is logged at ERROR on the
`scrud_django.urls` logger, naming the version and the route, and raises
`NoReverseMatch` (a 500). `manage.py check` catches what it can before a
request does (`E010`, `E014`, `E019`). An unversioned API under an outer
namespace now describes its links there too. Outside versions the order is
as before (the request's namespace, then the bare name, then the other
APIs'), and a fallback to the bare name is logged at DEBUG.

scoped-rbac's role routes (`roles/`, `role-assignments/`,
`user-rbac-policy/`) are mounted in every version, and their data is the
same in each; their semantic documents stay global, so the URLconf includes
`scoped_rbac.semantic_urls` once.

A plain `NinjaAPI` of your own (`V0` above) is no scrud API: scrud's links,
its checks (`E010`, `E011`) and the UI ignore it. It can still use scrud's
`entry` decorator (`router.add_decorator(entry, mode="view")`), and its
writes to governed models go through the workflow (see
[Writing governed models from a hand-written API](#writing-governed-models-from-a-hand-written-api)).

### Same resource, same rules

* **A stored type has one representation.** Its row stores one schema and
  one JSON-LD context, so every API that serves it, unversioned or a
  version, uses the same spec: a version may include it, omit it, or
  serve it under a slug of its own (`spec.with_slug("todo-items")`),
  nothing else. The process keeps the first spec registered for each
  stored type's IRI (by an unversioned `api()`, a version, `json_resource_type`
  or `TypeSpec.register()`), and a later one that differs from it
  (`registration.representation_differences`: its hooks, schema or
  context function, revision, or any other argument it is stored with but
  `register_service`, which touches no column of the row: an API may
  leave the type out of its service catalog;
  functions compared by value, as hooks are, below, but a document
  function may also be a `functools.partial`, the same when its function
  is the same by these rules (`functools.partial(SCHEMA.copy)` built again
  is) and its arguments and keywords are the same
  type-strictly, or a callable object of one type and equal by its own
  `__eq__`: one without an `__eq__`, built again, is another
  representation, so give it one, or define it once at module level; a
  built-in method such as `SCHEMA.copy` is the same when it is the same
  method of the same object) is
  `ImproperlyConfigured`, naming both registrations and what differs, in
  either order and whoever registers it: an unversioned API and a
  version, two versions, a label declared again, or two unversioned APIs
  (whose hooks alone keep their own rules: under the same slug, a second
  unversioned registration replaces them, with a warning, while no
  version serves the type). A function's module globals, and anything it
  reads when called (settings, say), are not compared: the same function
  executed again under other globals (a URLconf module imported again
  under other settings) counts as the same. Nor may a type IRI be both a
  stored type and a computed type (`computed_resource_type_spec`, or
  DRF's `computed_resource_type`, with or without `viewset_class`): the
  later registration of the other kind is `ImproperlyConfigured`, naming
  both registrations and both kinds, whoever registers them, two
  unversioned APIs included; give the computed type an IRI of its own.
  (Two computed registrations of one IRI, by different API versions or
  unversioned, are each one's own, follow-up
  `versioned-computed-row-churn`; one version registering it again with
  another spec is `ImproperlyConfigured`, its declaration being fixed.)
  `api()` refuses either before it registers anything; the same spec
  built again (a URLconf imported again, or one spec served by several
  APIs) is accepted. A registration
  that fails withdraws its claim, and so does an `api()` build that fails
  after registering its types (a router factory raising, say), so that a
  corrected one may register another schema or context; an earlier
  registration's claim stands. A row write the failed one left pending
  on a database error (run on the type's next read) is dropped with its
  claim, so that a later read does not write the failed schema over a
  corrected one's (a read already running it in another thread still
  does: follow-up `failed-build-leftovers`), while a standing
  registration's stays pending. The rest of what the
  failed one recorded stays until a registration replaces it (follow-up
  `failed-build-leftovers`): its hooks and its service-catalog entry, and
  a failed `api()` build's `ResourceType` row, which stays even for a
  version's failed first build (that build forgets the label's hooks,
  catalog, documents and claims). Other hooks are refused against those
  as against a standing registration's: by a version, or unversioned
  under another slug (unversioned under the same slug, they replace them,
  with a warning). A `ResourceTypeRegistration` constructed
  directly claims nothing and is not checked: register through a spec
  (or `json_resource_type` / `computed_resource_type`) to have the
  check. Otherwise each
  registration would rewrite the one row, and every API would check
  writes against whichever schema came last (a computed type's, which
  also stops the stored type's revision history). `scrud_django.E016`
  reports both between the versions a URLconf routes, should the
  registration have been bypassed. Its
  `ResourceType` row keeps the slug of the type's first registration,
  unversioned or by a version (under `DEBUG` an unversioned registration
  sets its own slug; a version's never does); a version's routing never
  reads the row's `ResourceType.slug` column (a built-in type's slug
  aside): it finds the row by the type's IRI, under any slug the version
  serves it at. (An unversioned API still finds a row by its slug column,
  so outside `DEBUG` a type a version stored first under another slug
  answers 404 there,
  follow-up `unversioned-slug-column-ambiguity`.) Its content and ETag are
  the same in every version.
* **A stored type has one set of hooks.** A version that serves a stored
  type an unversioned `api()` (or `TypeSpec.register()`) also registers
  brings the very same hooks (its `TypeOptions`): otherwise the later of
  the two registrations, in either order, is `ImproperlyConfigured` naming
  both, and nothing of it is recorded. The versions of a stored type agree
  with each other in the same way (its representation, above). Hooks are
  compared by value, so a URLconf imported again, which builds new
  closures, is accepted: the same code, the same closed-over values and
  defaults, and for a hook bound to an object (a bound method) the same
  object or one equal to it by an `__eq__` of its own (a plain object
  built afresh is not); a hook with no code of its own (a
  `functools.partial`, a callable object) matches only itself. So for a
  stored type served both unversioned and by a version, a hook built
  afresh each time the URLconf is imported (a `functools.partial` or a
  callable object, with or without an `__eq__`; a method bound to an
  object without an `__eq__` of its own; a closure over a closure built
  afresh) is `ImproperlyConfigured` when that URLconf is imported again in
  the same process (a test's `urls` mark, say): define the hook once at
  module level, in a module the URLconf imports, so both registrations
  hold the same object, or, for a bound method, give its object an
  `__eq__`. A computed
  type is registered per version and is exempt, and a type IRI registered
  as one kind and elsewhere as the other is refused (one representation,
  above).
* **A version answers from its own registrations only.** Inside a version,
  a slug and a type's hooks are looked up in that version, then in the
  unversioned registrations, never in another version's. An unversioned
  slug is not used when the version uses that slug for another type, or
  serves its type under another slug: v2's
  `collections-json-schema/todo-lists/` answers 404, as v2 serves that type
  at `todo-items`. A slug only another version serves answers 404 too.
  A type the version does not serve has no hooks there: its routing
  answers 404 first. `core.types.type_options` then falls back to the
  unversioned registration, gives a built-in type `TypeOptions()`, and
  raises `LookupError` only for another type IRI that neither the version
  nor any unversioned API registered, never answering with none.
* **An own model has one state machine.** Each version's own-model router
  has its own schemas, but the workflow check of a write reads one canonical
  state, whichever version carried it. A model served by several versions
  is given the same `state_of`, over the model's fields and defined once
  (or the same `schema_out` class), and the same `contexts_for`, in every
  version's `workflow_check` (`label=` names the version it is built
  for). The first registration governs the model; versions registering
  different states are `scrud_django.E017`. From `tests/versioned.py`:

  ```python
  import functools

  from scrud_django.ninja import workflow_check

  from .models import Post

  POST = "myapp://Post"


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
  ```

  v2 represents a post's `title` and `state` as `headline` and `status`;
  its policies still read `title` and `state`, through every version.
* **Grant conditions read the raw body.** scoped-rbac evaluates a write's
  grant conditions, and reads its target contexts, from the request body as
  the version shaped it. So across every version that serves a type,
  `rbac_context` and every body field a grant's condition reads keep the
  same name, position and meaning; a version may change any other part of
  its representation. `scrud_django.E018` checks what it can statically:
  each version's input schema (`register_documents(..., input_schema=...)`,
  else its `schema`) has `rbac_context` at the same path with the same type.
  The fields a CEL condition reads are grants' data and are not checked
  (follow-up `versioned-rbac-canonical-body` in the
  [follow-ups](docs/follow-ups.md)). An own model with a grant whose
  condition is CEL needs a `to_cel()` method returning the mapping the
  condition reads, for scoped-rbac's post-save check (a `TypeError`
  otherwise).
* **ETags are per representation.** Each version's own-model router has its
  own `etag_func`, so `/v1/posts/7/` and `/x/v2/posts/7/` have different
  ETags. A write through one version makes the other's `If-Match` fail
  (412) when it changes what that version represents: an ETag hashed from a
  representation does not change for a field the representation does not
  show.
* **Signals, decisions and the outbox name the version, for audit only.**
  `scrud_post_save` and `scrud_post_delete` send `api_label`, the label of
  the version that carried the write (`"v1"`; `None` for an unversioned API
  or server code; a hand-written API's own label with
  `ModelWorkflow.write(..., api_label=...)`), and `WorkflowDecision.api_label`
  and `OutboxEvent.api_label` record it. It never changes what is decided:
  policies, `authorized_transitions` grants and `SCRUD_WORKFLOW_ACTIONS` are
  the type's, in every version.

### Documents per version

A version serves the JSON Schema and JSON-LD context its own code generates
for its computed and own-model types: a computed type's from its spec
(`schema_func`, `context_func`), an own-model type's from what its factory
registers (`ctx.register_documents`). They are at
`type-documents/<slug>/json-schema/` and `type-documents/<slug>/json-ld/`
under the version's mount (the routes `type-json-schema` and `type-json-ld`),
and the type's `Link` headers name them, not the type's stored row and not
scoped-rbac's global `semantic/` routes. A stored type's documents are its
stored row's, served under each version's mount. A type the version serves
through a type spec (stored, computed or built-in) has only its spec's
documents: a factory's `ctx.register_documents` for it is
`ImproperlyConfigured`, and so is a type spec of the version for a type
whose documents one of its factories registered. HTTP Schema Resources are
per version, and name only the version's routes. No storage and no migration
is involved.

### Deprecation and sunset

```python
from datetime import UTC, datetime

V1 = scrud_django.ninja.api(
    label="v1",
    ...,
    deprecated=datetime(2026, 1, 1, tzinfo=UTC),
    sunset=datetime(2027, 6, 1, tzinfo=UTC),
    deprecation_link="https://example.org/docs/v1-deprecation",
    sunset_link="https://example.org/docs/v1-sunset",
)
```

Every response the version's routes answer (a success, an error, a 304, an
OPTIONS, an HTTP Schema Resource, its docs) then carries `Deprecation` (RFC
9745), `Sunset` (RFC 8594) and a `Link` relation for each link, appended
with `", "` to the relations the response already links:

```text
Deprecation: @1767225600
Sunset: Tue, 01 Jun 2027 00:00:00 GMT
Link: <https://example.org/docs/v1-deprecation>; rel="deprecation"; type="text/html", <https://example.org/docs/v1-sunset>; rel="sunset"; type="text/html"
```

* `deprecated` and `sunset` are timezone-aware datetimes (RFC 9745 has no
  "deprecated, no date"); a `date`, a naive datetime, a `sunset` without
  `deprecated`, a `sunset` before it, a date the headers cannot write (a
  `sunset` late on 31 December 9999 west of UTC is in the year 10000 in
  GMT), or a link without its date is `ImproperlyConfigured`. They need a
  `label` (`TypeError`).
* A link holds only the characters a URI holds unencoded (RFC 3986: a
  query string and a fragment included) and percent-encoded octets (`%`
  and two hex digits); any other (a space, `"`, `<`, `>`, a control or
  non-ASCII character, a `%` not followed by two hex digits) is
  `ImproperlyConfigured`: percent-encode it (an IDN host in its punycode
  form), as it is written in a `Link` header.
* Three answers do not carry the headers, as no view of the version
  answers them (Django's handlers do): Django's 404 for a path under the
  version's prefix that matches none of its routes; Django's 404 for the
  version's root itself (a GET of `/v1/` for a version mounted at `v1/`),
  whose route, django-ninja's `api-root`, only names the root for
  reversing and raises `Http404` for any request; and an exception that
  escapes the view as a 500 outside `DEBUG`.
* The version's OpenAPI document marks every operation `deprecated: true`.
* Nothing stops serving at the sunset date: a version is turned off by
  removing it from the URLconf.

### OpenAPI per version

Each version has its own `docs_url` and `openapi_url` (none unless passed,
as for an unversioned API), served under its mount and outer namespaces;
its document's `info.version` is the label unless `version=` (ninja's own
keyword, passed on to `NinjaAPI` as for an unversioned API) names another.
Operation ids are unique within a version's document, except that the GET
and HEAD of one route share one (django-ninja describes the route under
both methods with its one id; follow-up `ninja-openapi-head-operation-id`),
and may repeat across versions.

### The UI and versions

The UI app reads and links through one API. With several scrud APIs, one of
them a version, name the version with `SCRUD_UI = {"API_VERSION": "v2"}`
(see the [UI documentation](docs/ui.md#enabling-the-app)); with a single
scrud API it needs no setting.

### Writing governed models from a hand-written API

A hand-written route (a plain `NinjaAPI`'s, such as a legacy `/v0/` kept for
its callers) is not a side door around the workflow. `ModelWorkflow.write`
and `ModelWorkflow.delete` give it every check a scrud own-model route
applies, raising the same errors, untranslated, for the route to answer in
its own shapes:

```python
ModelWorkflow.write(request, *, instance, values, save, queryset=None, api_label=None)
ModelWorkflow.delete(request, *, instance, delete=None, api_label=None)
```

The legacy routes below are the ones `tests/versioned.py` serves at `/v0/`
(the test suite checks that the README shows them):

```python
from django.http import HttpResponse, JsonResponse
from ninja import Router
from scoped_rbac import access

from scrud_django.exceptions import ScrudException
from scrud_django.ninja.entry import entry

from .models import Post
from .versioned import PostInV1, PostOutV1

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
```

* **The method rule.** `write` authorizes a create (`instance` `None`) as a
  POST to the list and an update as a PUT to the item, whatever the route's
  own method (the legacy update above is a POST to the item): the user
  resolved (scoped-rbac's `resolve_user`), the write authorized in the
  contexts `values` writes (`rbac_context`), inside `covering` (so a grant
  conditioned on `scrud_workflow` allows it and the workflow check decides).
  A create is authorized again where the row lands, as `save_checked`'s is
  (above): the method must be allowed on the saved row in its
  `contexts_for` (`AccessDenied` otherwise, rolled back).
  Then, in one transaction, for an update: the row read again and locked,
  and `write`'s own object check, the PUT on that freshly read row in its
  contexts; then what `save_checked` does: the workflow check against the
  governing state, your `save`, scoped-rbac's post-save check, the
  checked-body check, then `scrud_post_save` and the
  `SCRUD_WORKFLOW_ACTIONS` on commit, and the outbox. `delete` authorizes a
  DELETE, then, in one transaction, reads the row again, locks it and
  checks the DELETE on it, then deletes it as `delete_checked` does (no
  workflow check: a delete runs none, as an own-model route's does not,
  follow-up `delete-no-workflow-check`). An update's or a delete's
  request check is asked before the lookup: what it cannot decide there
  (a condition reading `stored`) is decided by the object check on the
  row as locked, which always follows, reading that row as `stored`. These object checks are `write`'s
  and `delete`'s, not `save_checked`'s or `delete_checked`'s: a route that
  calls `save_checked` or `delete_checked` directly must still authorize
  the row itself (scoped-rbac's `rbac_load`, as the own-model router above
  does), and passes that object check as `check_stored=` to have it made
  again on the row as locked (follow-up `own-model-load-to-lock-race`).
  The lock is taken
  before the check, so no write moves the row between the check and the
  save. Every check `write` and `delete` make, RBAC and workflow, reads the
  row as stored, read again under the lock, never your `instance`: an
  instance the route changed first (its `rbac_context`, a cached parent a
  `contexts_for` of your own reads, an `rbac_contexts` attribute), or read
  before another write moved the row, is checked where the row is and in
  the state it is stored in.
  So `state_of` and `contexts_for` see the row's stored fields and
  relations only, not a queryset annotation or a plain attribute of your
  `instance`; this holds for `save_checked` called directly too. Your
  `instance` contributes `values` and your `save` only: once every check
  before your `save` (or the delete) has passed, it is given the stored
  column values and loses its cached related objects (a refused call,
  a 404 for a row the user may not read included, leaves it as you passed
  it), so `values` are all the write changes, and an edit you made to a
  cached related object is not saved through it (save the relation
  yourself). The checks read a copy of `request` with that method;
  `request` itself is left as it was. So scoped-rbac's record of the
  objects `save_checked` saved lands on the copy: a
  hand-written route that also loads the row with scoped-rbac's `rbac_load`
  under scrudful does not see that record on its own request, so when the
  write moved the row out of what the user may read, scrudful's reload
  after the write is refused rather than skipped. Load the row yourself, as
  the legacy routes do.
* **The errors**, raised untranslated, with nothing saved or sent:
  * an RBAC refusal: `scoped_rbac.access.AccessDenied` (403); a row the
    user may not read, one in a reserved context (its `rbac_context`
    column, or any context `contexts_for` gives, a superuser included) or
    one another request deleted meanwhile, is
    `scoped_rbac.access.ObjectNotFound` (404), and a body naming a
    reserved context `scoped_rbac.access.ReservedContext`, and a list
    `rbac_context` holding an array or object
    `scoped_rbac.access.InvalidContext` (400), all in the
    `access.AccessError` family;
  * a workflow refusal: `scrud_django.exceptions.WorkflowTransitionError`
    (400, code `workflow_transition_invalid`) or a subclass
    (`HiddenWorkflowTransitionError` for a requester who may not read the
    policy or the row, `WorkflowInvalidInitialStateError`,
    `WorkflowInvalidStateError`), or, for a transition's unmet
    [requirements](#transition-requirements),
    `scrud_django.exceptions.WorkflowRequirementUnmetError` (400, code
    `workflow_requirement_unmet`), which is not a subclass of it;
  * a create whose `values` names a key the database assigns, a key
    value its field cannot take, or the natural key of a stored row (a
    create never updates one; see `save_checked` in
    [Your own models with workflow](#your-own-models-with-workflow-ninja)),
    or an update whose `values` names a key of the row with a value its
    field cannot take, or with another value than the stored row's (`None`
    included), before the save:
    `scrud_django.exceptions.RequestFieldsInvalidError` (400, code
    `invalid`, its `errors` keyed by the name `values` gave the key);
  * a save that wrote something other than it checked (a create's save
    that updated a stored row, inserted another model's row, a
    subclass's included, or wrote without sending `post_save`):
    `scrud_django.exceptions.CheckedBodyMismatch` (500, code
    `checked_body_mismatch`), the route's error, not the client's (see
    [Your own models with workflow](#your-own-models-with-workflow-ninja)).
    Its `diagnosis` names the model, the primary key, the type IRI and the
    fields that differ (none when only the transitions differ): it is for
    the server's log, not the client, and is kept apart: its `detail`,
    `str()` of it and DRF's view of it (`as_drf`, DRF's own exception
    handler) are the generic `default_detail`. scrud's own error handlers
    answer `default_detail` as the problem's `detail`; the diagnosis is
    logged once at ERROR on `scrud_django.errors` where the error is
    raised, whether a handler answers it or it escapes as a 500;
    the legacy routes above, which answer in their own shape, answer
    `default_detail` the same way.
* **The label.** With `api_label` the write records that label: its
  decision, `scrud_post_save` (or `scrud_post_delete`), outbox event and the
  workflow actions it schedules carry it, for audit (`"v0"` above). Without
  one, they carry the label of the version serving the request, if any. It
  is an audit label only: the lookups (slugs, hooks, the catalog) still read
  the version serving the request, never the one the label names
  (`scrud_django.core.versions.audit_as`, beside `serving_as`). A label is
  a plain `str` (not a subclass) of 1 to 64 characters, which the outbox's
  column holds, without a control character (Unicode Cc, a trailing newline
  included), a line or paragraph separator, or a lone surrogate; it need
  not look like a version's label (`"legacy V0"` is one). Any other
  is a `ValueError` before any check.
* **No conditional request.** `write` and `delete` evaluate no
  precondition: no `If-Match` (412) and no required precondition (428),
  which scrudful's routes evaluate. Two clients that read the same row and
  then write it through a hand-written route both succeed, the second
  overwriting the first. A route that compares the row's ETag itself
  before the call narrows that window but does not close it: the
  comparison runs outside the lock, so another write can land between it
  and the lock `write` takes. Closing it needs the comparison made under
  the lock (follow-up `model-workflow-write-if-match`). Your `save` and
  `delete` callables do run under it, in the write's transaction, after
  `instance` is given the stored column values: one that compares there
  and raises rolls the write back, though only after the other checks
  (RBAC, and a write's workflow check) have answered.
* Writes through `write` are checked saves: nothing is logged as skipping the
  workflow check. A model that versions govern is checked against the
  governing state, so `/v0/` decides a transition exactly as `/v1/` and
  `/v2/` do.

## Configuration

### Required

Add `django.contrib.auth`, `django.contrib.contenttypes`, `reversion`,
`scoped_rbac` and `scrud_django` to `INSTALLED_APPS` (and `rest_framework`
on DRF, see [Staying on DRF](#staying-on-drf)):

```python
INSTALLED_APPS = [
  ...
  'django.contrib.auth',
  'django.contrib.contenttypes',
  'reversion',
  'scoped_rbac',
  'scrud_django',
  ...
]
```

Include the scrud-django URLs, the ninja API (`scrud_django.ninja.api`, in
the URL namespace `scrud`). They include scoped-rbac's semantic URLs
(`semantic/`), which serve the schemas and JSON-LD contexts of scoped-rbac's
own Role, RoleAssignment and Policy resources (the role endpoints' `Link`
headers point there); a scrud resource type's schema and context are its
`json-schema/<id>/` and `json-ld/<id>/` resources:

```python
urlpatterns = [
    path("api/", include("scrud_django.urls")),
]
```

On DRF, include `scrud_django.drf.urls` instead (it includes the semantic
URLs too). If you mount URLs yourself (your own `api()`), include
`scoped_rbac.semantic_urls` once, for example
`path("semantic/", include("scoped_rbac.semantic_urls"))`.

Set the base URL the API is served at, and, on DRF, include scrudful's HTTP
Schema Resource route once, in the root URLconf (the ninja API serves its
routes' HTTP Schema Resources itself). An OPTIONS is a 204 without content
whose `Link` names the path's HTTP Schema Resource (HSR), a JSON document
describing its methods that a GET serves; scrudful builds it without a request,
so its links, and the HSR link each response carries, resolve against
`SCRUDFUL["BASE_URL"]` (scrudful resolves only relative links against it;
scrud's other response Links are absolute URLs built from the request).
`Allow` lists the methods the requester's grants allow there. A list's POST is
checked without a body, so it is listed when they may write in some context,
whatever conditions their grants put on the body. A detail route's methods are
checked against the stored resource, which the OPTIONS loads as the first
method the requester may use somewhere loads it: a resource that is missing, or
that method may not reach, is a 404; a requester who may use no method there
gets 204 with `Allow: OPTIONS` whether or not it exists.

```python
# urls.py (the root URLconf), on DRF
from scrudful.rest_framework import hsr_urls

urlpatterns = [
    path("api/", include("scrud_django.drf.urls")),
    path("", include(hsr_urls())),
]
```

```python
# settings.py
SCRUDFUL = {"BASE_URL": "https://api.example.com"}
```

On DRF, without the include, every request of a scrud view raises
`ImproperlyConfigured` (and `manage.py check` reports `scrudful.E003`). On
ninja, without `SCRUDFUL["BASE_URL"]`, the HTTP Schema Resources whose links
are relative (those of each type's routes and of the role routes) fail (500,
ninja's `ConfigError`), and `manage.py check` warns (`scrud_django.W009`).

### Databases

scrud-django supports SQLite, PostgreSQL, MySQL 8.4+ and MariaDB 11.4+. CI
runs the suite on SQLite, PostgreSQL 14, MySQL 8.4 and MariaDB 11.4.

Run the database at READ COMMITTED, the supported transaction isolation level
(PostgreSQL's default; Django's MySQL backend, which MariaDB uses too, sets it
unless `OPTIONS["isolation_level"]` says otherwise). `manage.py check --database
<alias>`, with the alias your router gives for `Resource` writes (and
`migrate` of it), warns about another (`scrud_django.W002`). The database
checks (`W003`-`W006`, and `E002`, `E003`, `E005`, `E021`, `W001` and
`W015` for stored workflow policies and their revisions) report nothing on a database
whose scrud_django migrations are not all applied, so that `migrate` can run, nor on one where
your routers' `allow_migrate` keeps scrud_django's tables out (an analytics
database); one that fails reading a migrated database (a missing grant, a
schema out of step with the migrations) warns `scrud_django.W007`, naming
the check and the error, rather than passing. A file SQLite database that
takes concurrent writes needs
`"OPTIONS": {"transaction_mode": "IMMEDIATE"}`: otherwise a second concurrent
writer fails with "database is locked" instead of waiting.

MySQL and MariaDB:

- Use Django's MySQL backend with [mysqlclient](https://pypi.org/project/mysqlclient/),
  InnoDB tables (the default), and a utf8mb4 database (MariaDB stores a
  resource's JSON content as text in the database's character set) and
  connection (Django's default `OPTIONS["charset"]`).
- Contexts are matched exactly, code point for code point, whatever the
  database's collation: the `ResourceContext` and `ResourceRemoval` contexts
  are stored as their UTF-8 bytes (`VARBINARY(2048)`), so `"acme"`,
  `"ACME"`, `"acmé"` and `"acme "` are four contexts, as on the detail route.
- On MariaDB a request body may be nested at most 31 levels deep (it is 100
  elsewhere): MariaDB's JSON column refuses a deeper document.

### Registering resource types

Both front ends serve the built-in types (JSON Schemas, JSON-LD contexts,
indexing and workflow policies, workflow policy revisions). On ninja, a
type of your own is a `registration.json_resource_type_spec(...)` (the
same arguments as below, but `viewset_class` and
`indexing_policy_resource`) passed to your own
`scrud_django.ninja.api(types=[...])`, which takes the place of
`scrud_django.urls` (see [The API (django-ninja)](#the-api-django-ninja)).
On DRF (`scrud_django.drf.urls`, the `drf` extra), register each type of
your own with `registration.json_resource_type`, which stores the type, its
JSON Schema and its JSON-LD context (as resources) and returns the URLs of
its list (`<slug>/`: GET, HEAD, POST) and detail (`<slug>/<pk>/`: GET, HEAD,
PUT, DELETE) routes, named `<slug>-list` and `<slug>-detail`:

```python
from django.urls import include, path
from scrud_django import registration

NOTE = "https://example.com/json-ld/Note"

urlpatterns = [
    path("api/", include("scrud_django.drf.urls")),
    path(
        "api/",
        include(
            registration.resource_types(
                registration.json_resource_type(
                    resource_type_uri=NOTE,
                    slug="notes",
                    schema_func=lambda: {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                    context_func=lambda: {
                        "@context": {"text": "https://schema.org/text"}
                    },
                ),
            )
        ),
    ),
]
```

`schema_func` and `context_func` return the document (a `dict`, or its JSON
text, for example read from a file of your package, as the demo's
`demo/demo/urls.py` does). A POST or PUT body is validated against the
schema, whose `$ref`s may only point inside it (`#/...`). The registration
runs when the URLconf is imported. When the database fails then, it still
returns the routes and logs the failure (logger
`scrud_django.registration`): a warning while the database is
unreachable, not migrated (before the first `migrate`, which is expected),
or its migration state cannot be read (a database error); an error when it
is reachable and migrated (a missing grant, a schema out of step with the
migrations), which needs fixing, or when its migration state cannot be told
for another reason (a broken migration graph, logged with its traceback).
Whether it is migrated is asked once for the registrations that fail
together, not once each. The type is registered when a request (or code)
next reads it, so the process serves it once the database is back, and
until then a request for it fails (500), not 404. A process start stores
nothing when the type and its documents are unchanged; under `DEBUG`, a
type's row follows the registration's arguments (`slug`, `revision`,
`schema_uri`, ...); outside
it, the stored row keeps its slug, revision and URIs, and only its
documents (and `uses_reversion`) are updated. Pass
`viewset_class=ResourceViewSetGenericFilter` (`scrud_django.drf.views`) for a
list that filters on its query parameters (`?text=...`; with `scrud_django.ui`
installed, its URL parameters `ui-branch`, `ui-branch-confirm`, `ui-scope`,
`ui-mode` and `ui-safe` are not filters).

Hooks on `json_resource_type`, honoured by every front end, narrow what the
grants allow (they can only refuse, and refuse superusers too, as an
`IsAuthorized` subclass does). A hook must return `True` to allow: any other
return (`None`, `"yes"`, `1`) refuses.

- `checks`: callables `(request, resource_type, body, context) -> bool` that
  govern **writes**: asked of a write in each context it writes, of the
  stored resource of a PUT, PATCH or DELETE in each of its contexts, of the
  saved resource in each of its contexts, and of a workflow transition in
  each context it is authorized in. Unlike an `IsAuthorized` subclass, whose
  object check allows a PUT or DELETE when any context the resource is
  stored in allows it, `checks` must allow in every one: a resource in
  `["a", "b"]` whose check refuses `"b"` can be neither updated (not even
  moved to `"a"`) nor deleted (403). They never hide a read, and a type with
  only `checks` lists by SQL; a type that wants both registers both.
- `object_checks`: callables `(request, resource_type, obj) -> bool` that
  govern **reads and objects**, asked of a resource's content wherever the
  object is checked (the detail route of every method, each listed
  resource). A refused resource is hidden (404). A write of a resource they
  would hide is refused too (403, after the save, which is rolled back).
- `content_filter=True`: the list filters on its query parameters. It is read
  when the routes are built, so registering a slug again replaces the other
  hooks but not an already built route's filter.

Hooks are keyed by the type's IRI: registering a type again replaces the
hooks registered for it before (a different set logs a warning on
`scrud_django.core.types`), and `requirement_for` imports `ROOT_URLCONF`
once per process, so a worker that never served a request still has them.
Slugs sharing a type IRI must register the very same hook objects, or the
second gets `ImproperlyConfigured`: use module-level functions, since
closures a factory builds in the URLconf are new objects each time it is
imported, and a re-import then raises.

To move the rule of an `IsAuthorized` subclass's `has_context_permission`
to hooks, register it twice. As a `checks=` callable it governs writes, but
it no longer hides reads, and it is stricter on a resource stored in
several contexts: the subclass allowed a PUT or DELETE that any of them
allowed, a check must allow it in every one. To hide what the subclass
refused to read, add an `object_checks=` callable that applies the same rule to each of the
resource's contexts (`rbac_contexts_of(obj)`, from
`scrud_django.mixins.resource_mixin`) and combines the answers as the
subclass did. scoped-rbac's `has_object_permission` allows when any context
allows, so use `any` unless the subclass overrode it:

```python
from scrud_django.mixins.resource_mixin import rbac_contexts_of


def not_archived(request, resource_type, obj, context):
    return context != "archived"


def readable_somewhere(request, resource_type, obj):
    return any(
        not_archived(request, resource_type, obj, context)
        for context in rbac_contexts_of(obj)
    )


json_resource_type(..., checks=[not_archived], object_checks=[readable_somewhere])
```

The UI app (`scrud_django.ui`) reads through the core, which asks a type's
grants and hooks but never a DRF view's own permissions, so it fails closed
on a type registered with a custom `viewset_class` (any but
`ResourceViewSet`, `ResourceViewSetGenericFilter`, the document types' own
and `ComputedResourceViewSet`, or the `content_filter=True` variant of one):
whatever authorizes there (`IsAuthorized` subclasses, their `&`, `|` and `~`
compositions, the viewset's own methods) is DRF's only. Its pages, embeds,
prefixes and studio previews answer 404, as for a slug the UI does not
serve, and the system check `scrud_django_ui.W003` names it, unless the type
opts in with either:

- both `checks=` and `object_checks=`: its rules declared to the core, which
  then applies them on the UI as on every front end; or
- `ui_authorization="core"` (on `json_resource_type` or
  `computed_resource_type`): a statement that the core's checks (its grants
  and any hooks) are already complete for it, because the viewset adds no
  authorization of its own. The UI then serves it by those checks alone, so
  declare it only when that is true.

The UI serves a type only when the views its API routes resolve to (in the
URLconf serving the request) were built by registration: a type whose
`<slug>-list` or `<slug>-detail` you route yourself
(`MyViewSet.as_view(...)`, or a registration's view wrapped in a decorator)
is refused the same way, since nothing tells what authorizes it. The UI finds
a type's routes by those names outside any URL namespace (registration's)
or in the `urls_namespace` of a scrud ninja `api()` (which notes it,
`scrud_django.core.urls.note_api_routes`; `core.urls.api_route_name` and
`api_reverse` look in both), so it serves the types of a DRF, ninja or mixed
project alike; a namespace an outer `include` nests the API in is not looked
in. The system check `scrud_django_ui.W004` names each registered type with
no such route, and
`scrud_django_ui.W005` each type whose slug is one of the UI app's own route
segments (`ui-css-files`, `ui-js-files`, and `studio` with the studio
installed), whose pages those routes shadow. Such a type
opts in by registering its options with
`scrud_django.core.types.register_type_options(type_uri,
TypeOptions(ui_authorization="core"), slug=slug)` (or both hooks). ninja's
`json_resource_type_spec` takes no `ui_authorization=`: a type registered on
both front ends records the hooks of whichever registration runs last, so
without it there the DRF declaration is replaced (a warning is logged) and the
UI refuses the type.

Grant roles (scoped-rbac) on the type URI for its resources (`http.GET`,
`http.POST`, `http.PUT`, `http.DELETE`) and `http.GET` on its list type,
`https://api.openteams.com/json-schema/ResourceCollection?contents_type=<type URI>`
(`scrud_django.collection_type_uri_for`), in each context whose resources a
user may list. A resource's context is its content's `rbac_context` (the
default context `""` without one).

A grant conditioned on the `scrud_workflow` operator
(`{"condition": {"operator": "scrud_workflow", "authorized_transitions": ["cancel"]}}`)
grants workflow transitions and nothing else: the transitions it lists, in a
POST or PUT the workflow check covers, a scrud viewset's `create` (POST to
the list) or `update` (PUT to the detail route). It never allows a GET, a
list or a DELETE, even with the action `"*"`, nor any other write, such as an
`@action` of a viewset subclass, which the workflow check does not see, so a
role that should read needs its own `http.GET` grant, and one that should
call such an action its own grant for its method. `authorized_transitions` must be a list of transition names
(`__INITIALIZE__` for a create, `__SAME_STATE__` for an update that keeps its
state); anything else refuses everywhere. A condition may also name, in
`policy`, the workflow flow it draws its transitions from, instead of the
type's policy in the context (see
[Workflow flows shared through roles](#workflow-flows-shared-through-roles)).

#### Conditions that read the requester and the operation

A grant's condition reads the content's top-level fields and, over them, the
operation's facts, which scrud supplies through scoped-rbac's
`SCOPED_RBAC["REQUEST_FIELDS"]` hook (`scrud_django.core.facts.request_fields`,
installed by default; see below):

| Variable | Value |
|---|---|
| `requester` | `{"iri": ...}`, the requester's IRI, or `null` for an anonymous request. |
| `action` | The permission's action IRI (`http.GET`, `http.PUT`, ...). |
| `stored` | The content before the operation, as it is in the context evaluated. `null` for a create, a move into the context, or a list's request check. Unknown in an item route's request check, which runs before the lookup (see the deferral below). |
| `proposed` | What the operation writes, as it is in the context evaluated. `null` for a read, a list, a delete. |
| `prior_states` | The names of the states `stored` is in under the context's workflow policy: a list, `[]` with no `stored` or no policy. Unknown where `stored` is. In the `when` of a grant naming a flow (`policy`), the states under that flow. |
| `transition` | The transition the workflow check is authorizing; `null` outside it. In the `when` of a grant naming a flow, the write's transition under that flow, or, deciding whether the writer [may act from the prior state](#workflow-flows-shared-through-roles), a candidate one. |

These names are reserved: a fact wins over a content field of the same name,
and a body cannot set one.

A type should not declare a top-level property with one of these names: a
condition would read the fact, never the field. `manage.py check --database
default` warns (`scrud_django.W013`) for each type registered by code (through
`api(types=...)`, `scrud_django.registration`, `ResourceTypeRegistration`, a
computed type, the UI's and a family's code-declared types) whose JSON Schema
does, naming the type and the property; a schema known by URI alone is not
read. A `TypeDefinition` whose `schema` has one is refused (400,
`type-definition-invalid`). Only top-level properties are reserved:
`meta.stored` is fine.

scrud registers its CEL functions with scoped-rbac when the app is ready, for
every grant condition. `changed(stored, proposed, keys)` is true when any key
in the list `keys` differs between the two mappings; a key present on one
side only counts as changed, and when `stored` is `null` every key present in
`proposed` counts. JSON values compare as JSON: `1` is `1.0`, `true` is not
`1`. A call of another shape (a `null` `proposed`, a key that is not a
string) is an evaluation error, which does not allow.

A `scrud_workflow` condition may take a `when`, a CEL expression: a listed
transition is then allowed only when `when` is `true`. Without one, the grant
means what it always meant. `when` reads the body's top-level fields and the
configured `REQUEST_FIELDS` hook's fields over them (an application's own
fields when its hook extends scrud's), as a CEL condition does, and scrud's
facts over those: the facts `when` reads are always scrud's, whatever the hook
answers for them. It is compiled in scoped-rbac's configured environment. A
hook that fails (it cannot be resolved, raises, or answers something other than
a mapping) is logged at ERROR and the `when` does not allow. It is evaluated in
the workflow check, where every fact is known; in a write's other checks (its
request, object and post-save checks) the operator allows as without it, as the
workflow check follows and decides. An evaluation error, or a result that is
not a `bool`, refuses the transition (400, `workflow-transition-invalid`, under
a type-bound policy; 403 where only flows apply). A `when` that is not a
string, or does not compile, makes the condition invalid: it refuses everywhere
and is logged at ERROR once per value, as a malformed `authorized_transitions`
is. A superuser's write is not asked. `__INITIALIZE__` and `__SAME_STATE__` are
transitions like any other here.

For example, on a checklist type whose states hold `assignees` (a mapping of
a state's name to the IRI of the user who acts there), a Participant role in
an organization's context:

```json
{
  "http.GET": ["myapp://Checklist"],
  "http.PUT": {
    "myapp://Checklist": {
      "condition": {
        "operator": "scrud_workflow",
        "authorized_transitions": ["__SAME_STATE__", "submit"],
        "when": "prior_states.exists(s, s in stored.assignees && stored.assignees[s] == requester.iri)"
      },
      "message": "Only the assignee of the checklist's current step can change it."
    }
  }
}
```

lets only the assignee of a state the stored checklist is in change it in
place or submit it. An Assigner role holds `__INITIALIZE__` with no `when`,
and `__SAME_STATE__` with
`"when": "!changed(stored, proposed, ['answers', 'submitted', 'review'])"`: it
may create checklists and reassign them, never answer them. A rule on another
method is a plain CEL condition, for instance "only the assignee may delete
while filling", `http.DELETE` conditioned on
`"filling" in prior_states && stored.assignees.filling == requester.iri`.

scrud installs its hook: when the app is ready it makes
`scrud_django.core.facts.request_fields` scoped-rbac's default
`REQUEST_FIELDS`, so a project that leaves the setting out gets the facts in
every condition. A project may set `SCOPED_RBAC["REQUEST_FIELDS"]` to
`"scrud_django.core.facts.request_fields"`, or to a hook of its own that
calls it, extends what it returns and sets `extends = True` on itself (scrud
trusts such a hook to call its own). Any other hook is a configuration error
(`scrud_django.E020`, a system check that `manage.py check`, `runserver` and
`migrate` run; a WSGI or ASGI server does not run system checks when it starts): conditions
would read none of the facts, and a body's field named like one would be
read in its place.

The facts describe the operation, not the check: in every check of a write's
own (the request, object, workflow and post-save checks, and the reasons of a
refusal) they read the same `stored`, the content before the write, and `proposed`, what the
write writes, so `stored.owner == requester.iri` on `http.PUT` lets an owner
hand the resource over (the post-save check, which sees the row as saved,
reads the stored content, not the saved one). A check of a stored resource
that scrud marks as one (whether it is readable, the controls a page offers)
reads it as `stored`, with `proposed` null (a POST's, as a hypothetical
create: `stored` null and `proposed` the resource). During a request that carries a
body (POST, PUT, PATCH), a check that is neither reads `stored` and
`proposed` as null: a condition reading a field of either
(`stored.owner == requester.iri`) fails closed there, but one testing for
null (`stored == null`, `proposed == null`) is true, so never grant on that
form for such a check. An app's own hook that checks something during a
write is not told a fact it cannot know. A field the body sets is decided
on the saved row by the write's post-save check, where it makes one (a
plain condition, `owner == requester.iri`, reads the saved row's field).

A check of `http.GET` or `http.HEAD` always reads its resource as `stored`,
whatever the request's method. In app code: a hook's `http.GET` check during a
write reads the resource it is given as `stored`, so never hand a GET check a
request body (it would read the body as the stored content).

On an item route (GET, HEAD, PUT, PATCH, DELETE) the request check runs before
the item is looked up, so a condition that reads `stored` or `prior_states`
is unknown there. The request check defers every decision it cannot make,
not only those: a condition is decided at the request check when it can be
decided there, and one that cannot (one reading `stored` or `prior_states`,
or a content field the request lacks: any field on a body-less GET, HEAD or
DELETE, a field a PUT's body leaves out) passes that check, and the object
check (then a write's workflow and post-save checks) decides. A reader the
grant conditions only on `stored` therefore gets a 404 or the item where it
used to get a 403 from the request check. This widens existing grants: a
conditional-only `http.GET`, `http.HEAD` or `http.DELETE` grant on a type's
content fields, inert on its detail route until now (its request check
refused it, unless another grant passed that check), now takes effect
there, decided by the object check on the stored content; so does a
`http.PUT` grant on a field the body leaves out.
Review such grants before upgrading. The public
`scrud_django.core.resources.check_request` stays strict. On DRF, a view
override that skips `get_object()` under a deferred grant would never run the
deciding check, so it fails with `ImproperlyConfigured` and its write rolls
back. A view that sets its own `permission_classes` keeps `IsAuthorized`; one
of scrud's own resource viewsets that inherits the default gets
`ItemRequestDefers`.

The resource routes (ninja's, and DRF's viewsets that inherit their
permissions), the family routes and the UI's item pages defer. An app's own
model's routes on ninja (`ModelWorkflow.covered`, `ModelWorkflow.write` and
`.delete`) behave as they do: a plain `stored.title == requester.iri` on its
GET, PUT or DELETE allows the owner and refuses anyone else (a 403 for a
reader, a 404 for anyone else), its request check deferring what it cannot
decide to the row (see
[Your own models with workflow](#your-own-models-with-workflow-ninja)). There,
an own model's `stored` is the row as its workflow reads it (`state_of`),
never `null`. A check scrud makes of a model's row reads it as `stored`: a
governed row as its workflow state, any other as a plain condition reads
it, its `to_cel()`, else `{}`; so does the object check of DRF's
`GenericViewMixin`, whose PUT or PATCH reads `proposed` as the body as sent
(its request check too, with `stored` null there), as ninja's covered
routes do: `proposed.text == "ok"` allows a write of `"ok"` and nothing
else, and `proposed == null` allows no write. The write's facts are only
its own checks' (its action, on its type, of its row): a check an app's
permission class makes of another type during the write reads `stored` and
`proposed` as null (one of the write's type and action on another row is
told apart only when it names that row as a model instance and the check
knows the write's row: follow-up `facts-same-type-other-row`). On DRF, an app's own
`GenericViewMixin` view keeps the `permission_classes` it sets: with
`IsAuthorized`, its request check is strict, so a condition reading
`stored` refuses at it, the owner included (follow-up
`own-model-drf-request-check`).

**Never write `stored == null || ...` for a write served outside those
routes.** A PUT or PATCH of an own model served by scoped-rbac's blocks
alone (`rbac_load`, `item_check`, `crud_router`, not wrapped in
`ModelWorkflow.covered`) checks the row with `stored` and `proposed` null
(scrud cannot tell such a check from one of the body, so it reads neither),
so that form is true there for every holder of the grant, and any of them
may write any row (follow-up `own-model-blocks-unmarked-writes`). It is
safe only where an object check reads the row: on `ModelWorkflow.covered`
routes, `ModelWorkflow.write` and `.delete`, scrud's resource, family and
UI routes, and DRF's `GenericViewMixin` views whose `update` and `destroy`
look the row up with `get_object()`. An override that looks it up any
other way runs no object check, so the request check decides alone, with
`stored` null, and that form lets every holder write or delete any row
(follow-up `own-model-drf-owed-object-check`). A plain
`stored.x == requester.iri` fails closed everywhere.

Cost: `prior_states` matches the stored content against the workflow policy's
state expressions in each check that reads the facts (each row of a
conditional list). It is computed whenever the text of the requester's
policy, all of their roles' grants, mentions `prior_states` anywhere, not
only for the conditions that read it: one grant reading it makes every check
of that requester's requests compute it. Each type's workflow policy in a
context is looked up once per request.

A 401 or 403 problem, and a workflow 400 other than
`workflow-requirement-unmet` (which has its requirements' messages), carries
`reasons`: the messages of the conditions that refused (a grant's `"message"`).
The flows' `workflow-transition-invalid` (a write that is no valid transition
under the flows that let the writer act, [Workflow flows shared through
roles](#workflow-flows-shared-through-roles)) has none of those: its
`reasons` name the flows tried.
A 404, and a workflow refusal answered as a 404 to hide the item, never carry
it, nor does a refusal of a requester who may not read the object; the UI lists
the reasons in its notice and its refused form. A refusal with no messages
answers as before. A settings-default policy needs the list form for a
condition with a message: `{ctx: {action: [{type: {"condition": ..., "message":
...}}]}}`.

Deferred work on all this is in
[Follow-ups](docs/follow-ups.md) (`own-model-drf-request-check`,
`own-model-blocks-unmarked-writes`, `own-model-drf-owed-object-check`,
`facts-same-type-other-row`,
`deferral-keyed-on-method`, `item-request-defers-unguarded`,
`dispatch-clears-owed-object-check`, `facts-projections`, `refusal-reasons-to-non-readers`,
`stored-definitions-with-reserved-names`, `request-fields-default-hook`).

A list shows what the detail route shows, as far as the view's
`IsAuthorized` permissions (and subclasses of it) decide: an object such a
subclass refuses to read is missing from the list and a 404 on its detail
route, for every method (an object the user may read but not write gets
403). Another DRF
`BasePermission` on the view, such as an owner check in
`has_object_permission`, is not asked for lists, as in DRF: its detail route
refuses a resource that its list still shows. Put such a rule in an
`IsAuthorized` subclass (override `has_object_permission` or
`has_context_permission`), or apply it in a filter backend of the view (or its
`get_queryset`), for the list to follow it.

A POST to a list evaluates its `If-Match`, `If-Unmodified-Since` and
`If-None-Match` (RFC 9110) against the list's `ETag` and `Last-Modified` as
the requester would GET them from that URL: a failed one is a 412 and
nothing is created. Computing them is a GET of the list, so where that GET
is a 400 `conditional_list_too_large` (past
`SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]` rows evaluated one by one), so is
such a POST. `If-Match: *` and `If-None-Match: *` need no validators (the
list always exists): the first creates as an unconditional POST does, the
second is always a 412. A POST that needs the validators evaluates them and
creates in one transaction holding its type's `ResourceType` row, so two
such POSTs with the same `If-Match` give one 201 and one 412.

A write is checked in the contexts the resource ends up in, every one of
them, and (by the object check of a PUT or DELETE) in any one context it is
stored in. Removing a resource from a context, by a PUT whose `rbac_context`
leaves it out, needs no grant in that context unless a workflow policy, or
one of the writer's workflow flows, applies there (so a grant there
conditioned on `scrud_workflow` without `policy` does not refuse it
either), as a DELETE allowed in one context deletes the resource from all of
them.

An `rbac_context` that is a list of strings stores the resource in each of
them. Any other value that is not a string (`null`, a number, an object,
or a list holding a number, bool or null) stores it in the default context
`""`. A list holding an array or an object is a 400 (`invalid`, naming
`rbac_context`).

A grant's CEL condition that reads `rbac_context` reads the context it is
evaluated in: the content with that context as its `rbac_context`. scrud's
post-save check, the object checks of a detail route (and whether a refused
resource is a 404 or a 403) and lists read every context so, and the
workflow check every context it checks, those an update moves the resource
out of included; scoped-rbac's request check of a POST or PUT reads each
value of a list of strings so, and any other body as written. So
`rbac_context != "x"` refuses a write into `"x"` (or into `""` with an
`rbac_context` that is not a string), and refuses a resource in `"x"`
however it is stored. A resource stored in several contexts is readable,
and may be updated or deleted, where any one of its contexts allows it:
`rbac_context != "x"` does not hide a resource stored as `["x", "y"]` from
a grant that holds in `"y"`. To keep a grant out of a context, assign it
in the contexts it covers (`RoleAssignment.rbac_context`) instead.

Code of your own reads what it always did: an operator function, and a
`has_context_permission` of your own, get the content as stored (or the
body as sent), its `rbac_context` the whole value. Its `super()` call reads
that too; to have scoped-rbac's check read each context as the object is
there, pass it `scrud_django.drf.permissions.condition_resource(obj, context)`.
On a view with such an override, the scrud views also ask the grants,
each context read as the resource is there, on the detail route and after
a write, as its list does: the override narrows what the grants allow.
A context that a `contexts_for` of your own names, and that is not one of
the resource's, leaves the object as it is (`docs/follow-ups.md`,
`custom-contexts-conditions`). A view of your own that composes scoped-rbac's
`AccessControlledAPIView` with `ResourceViewMixin` puts
`scrud_django.drf.mixins.ReadableMixin` first, as the scrud viewsets
do, so that a refused write of a resource readable in one of its contexts is
a 403, not a 404.

Configure Django REST Framework to authorize with scoped-rbac and to answer
errors as [RFC 7807](https://tools.ietf.org/html/rfc7807) problem details while
keeping scrud-django's own validation and workflow error bodies (the scrud
views' other errors, precondition failures included, are problem details while
scoped-rbac's `SCOPED_RBAC["UNIFORM_ERRORS"]` is on, its default, and DRF's
native `{"detail": ...}` bodies when it is off):

```python
REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": ["scoped_rbac.permissions.IsAuthorized"],
    "EXCEPTION_HANDLER": "scrud_django.drf.exceptions.scrud_exception_handler",
    ...
}
```

Request bodies must be JSON: a form or multipart body gets 415, and a POST or
PUT with an empty body, or without a `Content-Length` (chunked), 400. JSON
Schema `default` values are not applied: a resource is validated against its
type's schema, stored and checked against its workflow policy exactly as it
was sent, so send every value you want stored.

If you use `DATABASE_ROUTERS`, route the writes of `scrud_django`'s models
(`Resource`, `ResourceType`, `ResourceContext`, `ResourceRemoval`) to one
database alias:
scrud-django writes a resource, its context rows and its removal stamps in one
transaction there, and the `scrud_django.E004` system check reports a split.
Routing these models by instance hint is not supported.

Server code that writes a `WorkflowPolicy` or `WorkflowPolicyRevision`
resource should go through `ResourceRegistration`, which skips the API's
checks of both (the stranded-instance check of an adoption included) and
leaves a policy's `last_revision` as it is when it registers a revision:
set it on the policy too, or the next revision drafted through the API
takes the same number. Code that locks a policy's row itself
(`Resource.objects.select_for_update()`) and then saves or deletes it must
call `scrud_django.registration.lock_if_workflow_policy` in the same
transaction, on every database, **before** the `select_for_update()`: the
save or delete takes the `WorkflowPolicy` type lock, and taking it after the
row's lock deadlocks with an API write of the policy, which holds the type
lock and waits for the row. Read the type without locking the row:

```python
from django.db import transaction

from scrud_django.models import Resource
from scrud_django.registration import (
    get_resource_type_for,
    lock_if_workflow_policy,
    write_db,
)

db = write_db()
with transaction.atomic(using=db):
    # Before the row lock; the type is read without it.
    lock_if_workflow_policy(get_resource_type_for("workflow-policies", using=db), db)
    policy = Resource.objects.using(db).select_for_update().get(pk=pk)
    policy.content = new_content
    policy.save()  # or policy.delete()
```

A plain `save()` or `delete()`, without a row lock of its own, takes the type
lock before the row by itself.

Lists filter resources by their `ResourceContext` rows, one per context the
content names, which `Resource.save()` (and so `ResourceRegistration` and the
API) keeps in step. Rows written with `QuerySet.update()`, `bulk_create()` or
`bulk_update()` go stale (and run no workflow action, see
[Workflow actions](#workflow-actions)). `manage.py scrud_sync_contexts
--check` lists the resources whose rows disagree with their content (exit
status 1 if any), and `manage.py scrud_sync_contexts` re-syncs them; the
`scrud_django.W004` database check reports resources that have no row at
all. The workflow policy of a context is found by those rows too, and also
by the policy's content, so that stale rows do not hide a policy (see
`scrud_django.workflow.stored_policies_in` for the one case they still can).

DRF's own default permission is `AllowAny`. The scrud-django viewsets set
`IsAuthorized` themselves, but any other view in your project (and any view you
build on scoped-rbac) relies on `DEFAULT_PERMISSION_CLASSES` to fail closed.

Permission checks get plain data, as scoped-rbac's own do. On a POST or PUT,
your `IsAuthorized` subclasses (`has_permission`, `contexts_from`) and the
operators of your grants' conditions get the parsed body itself
(`request.data`); the workflow check gives their `has_context_permission`
and operators the body as sent, with the transition it authorizes as
`scrud_django.drf.permissions.current_transition()`; and every object check of a
`Resource` view (the detail route's, the post-save check, a list's
per-object check) gives `has_object_permission`, `has_context_permission`,
`contexts_for` and operators the resource's content, the `dict` the
`Resource` holds (`{}` for content that is not a JSON object). These are
exact `dict`s and `list`s, so on `Resource` views an operator that evaluates
CEL itself passes what it got. `GenericViewMixin` views give their object
checks your model's instance, as scoped-rbac does, so an operator there
that evaluates CEL itself passes the model's `to_cel()`: give the model one.
`scoped_rbac.access.cel_mapping(None, obj)` reads it too, but without a
request it leaves out the fields a model's `cel_resource(request)` gives the
policy's CEL, and for a model without `to_cel()` it is `{}`. An operator
written as a denial (`not cel.is_true(...)`) must therefore refuse when the
fields it reads are missing: on `{}` the CEL result is undetermined, and
`not` turns it into an allow. A check must only read what it gets (`obj.get("owner")`, never
`obj.pop("owner")`): one that changes it changes what is stored (or, on a
read, what the response shows), a bug in that check. Scoped-rbac's default
`contexts_for` reads a resource's contexts from its content on the scrud
views, whatever your `get_permissions` returns; a `contexts_for` of your own
calls `scrud_django.drf.permissions.resource_contexts(obj)` where it would call
`super().contexts_for(obj)`, which cannot read a `dict` (a 500, failing
closed).

Resource type metadata is public by design: the service list (`services/`),
each type's collection schema (`collections-json-schema/<slug>/`) and
collection JSON-LD context (`collections-json-ld/<slug>/`) answer anyone,
anonymous users included. Clients need the schemas and contexts to build
requests, and resource types are global, not per context. The resources
themselves, a type's schema and context documents among them, are
RBAC-checked on their own routes.

The Django admin shows `Resource` and `ResourceType` to superusers only: a
write there bypasses scoped-rbac, the workflow and JSON Schema validation.

#### What a user may do now, and my work

`scrud_django.core.moves` answers which workflow moves a user may make on a
resource now, as the whole PUT making the move would be decided (framework
neutral, with no HTTP request of the caller's; it asks on a request of its
own and never marks or writes the caller's):

```python
from scrud_django.core.moves import actionable, may_act_on
from scrud_django.models import Resource

# `user` is whose moves are asked, `request` a live request (lent for its
# host and scheme only, never written to) and `checklist` a stored `Resource`.
moves = may_act_on(user, checklist, like=request)
moves.states  # ("filling",): the states its content is in
moves.exits  # (Move(name="submit", from_state="filling", to_state="awaiting", answer=Answer.YES, policy=None),)
moves.in_place  # the answer for an edit that stays in the state, or None

# the resources of a queryset the user may move along (an exit yes or depends)
queryset = Resource.objects.filter(resource_type=checklist.resource_type)
for resource, found in actionable(user, queryset, like=request):
    print(resource.pk, [move.name for move in found.exits])
```

`may_act(user, type_iri=..., content=..., contexts=..., pk=...)` asks about
content that is not stored yet (an assignment being written, say).
`contexts` defaults to the content's `rbac_context` and must name the contexts
the content is stored in: the object check reads those from the content.
`may_act_on(user, resource, grants_only=False, like=None)` reads a stored
`Resource` (its type, content, contexts and pk) and takes `grants_only` and
`like` as `may_act` does (below). `actionable` walks a
queryset in its own order and yields each resource with at least one exit
answered yes or depends, on one asking request, so the user's policy is built
once; `limit=` caps the rows examined.

Each move is answered:

* **yes**: the PUT making the move is allowed for every body whose content is
  in exactly the target state, keeps its contexts and meets the transition's
  [requirements](#transition-requirements), which are not evaluated here (a
  body failing them is refused). (A body that moves the content into other
  contexts is checked in the new ones; a body matching several states is
  refused by the policy itself, whatever the grants.)
* **no**: the PUT is refused for every body.
* **depends**: anything else. A condition that reads the unknown body (`proposed`,
  or a plain field of what the PUT would write), such as the Assigner's
  `!changed(stored, proposed, [...])` above; a type with hooks (`checks` or
  `object_checks`: its `checks` narrow the transition by the body and check
  the saved resource); a `REQUEST_FIELDS` hook that fails on the asking
  request (below); or a condition that errors on the stored data alone.
  Over-reporting depends is by design: a wrong yes or a wrong no is a bug, a
  depends is not.

The answer covers the whole PUT: the object check on the stored row (the
user's grants on the stored content, the type's `checks` and `object_checks`),
then the workflow check in every context of the resource, all of which must
pass, as a write requires. In a context whose policy defines its states
differently from the move's, which transition a body makes there depends on the
body, so the answer is no only if every transition that policy allows from the
content's state is refused, else depends. In the Participant and Assigner
example above, on the two-state checklist flow `filling --submit--> awaiting`
(initial state `filling`, `state == "filling"`; state `awaiting`,
`state == "awaiting"`; one transition, `submit`, from `filling` to
`awaiting`), the assignee of `filling` gets `submit` yes, a user who is not
the assignee gets no, and an Assigner's in-place edit is depends.

A superuser's write overrides the workflow policy, so without `grants_only`
their moves are yes, except where the type has hooks: hooks may refuse (no),
and any type with hooks (`checks` or `object_checks`) caps every answer at
depends, a superuser's included. With `grants_only=True` only their grants
count (the settings and staff defaults included), as `my-work` asks. Pass
`like=request` when the `USER_IRI` hook builds URLs from the request, so that
the requester's IRI is the one the route sees.

The questions are asked on a request of `core.moves`' own, which the type's
hooks and the `USER_IRI` and `REQUEST_FIELDS` hooks receive: its method is
PUT, its user the one asked about (with `grants_only`, a superuser is asked
as a copy that is no superuser, never saved), its host and scheme those of
`like`; it carries no session, headers, body, authentication or
`resolver_match`. A hook that reads those may fail there: a type's hook
raising anything but a refusal propagates, as on the route, and a
`REQUEST_FIELDS` hook that fails (it cannot be resolved, raises, or answers
something other than a mapping) makes the `when` it feeds undetermined, so
the move depends (it is still logged at ERROR; a live write it fails on is
refused, as above).
Moves are updates (PUT) only, and a scrud `Resource`'s: an app's own models
(`govern`) are not answered yet (follow-up `may-act-own-models`).

Every `api()` that serves type families (and `scrud_django.drf.urls`) serves
a computed type, `my-work`, whose one key is `mine`: `GET my-work/mine/` lists
the instances of the family types served where the requester may move the
work along:

```json
{"items": [{"href": "https://example.com/api/checklists/4f2c.../",
            "type": "myapp://Checklist",
            "states": ["filling"],
            "exits": [{"name": "submit", "to": "awaiting", "answer": "yes", "policy": null}]}],
 "complete": true}
```

An exit's `policy` is the URN of the workflow flow it is under, `null` under
the type's own policy or settings default (a `Move`'s `policy` likewise; see
[Workflow flows shared through roles](#workflow-flows-shared-through-roles)).
An item is listed if the requester may GET it on its detail route (the
type's list grant is not needed: a participant holding only the item's `GET`
sees their work) and has at least one exit answered yes or depends on their
own grants (`grants_only`), so a superuser sees what their grants give them,
not everything. `exits` lists only the yes and depends moves. Items are the
most recently modified first. `?family=<prefix IRI>` narrows the list to
one family (404 for a family not served here). It requires authentication,
and, like `ui-selectable-branches/mine/`, any other key is a 404.

Grants are evaluated row by row, so `SCRUD_MY_WORK_MAX_ROWS` (a top-level
setting, default scoped-rbac's `CONDITIONAL_LIST_MAX_ROWS`) caps the rows
examined, readable or not, newest first. When the cap is reached `complete` is
`false`: more rows than the cap exist, and the answer never tells which. It
never raises `conditional_list_too_large`. What it costs is measured, and
recorded in follow-up `my-work-cost`; `uv run pytest tests/test_my_work_bench.py --run-bench -s`
reruns it. Notifying an assignee is an action policy's work (see
[Action policies](#action-policies), whose `only_if_may_act` asks as
`my-work` does); an "all work" view for superusers is later work (follow-up
`my-work-all-work`).

### Computed resource types

A computed type has a schema and a JSON-LD context like any resource type, but
its content is computed per request, never stored: a read-only view of data
the server derives for the requesting user. Write its `compute(request, key)`
(return a mapping; raise `Http404` or `PermissionDenied`) and give the API
its spec, `registration.computed_resource_type_spec`:

```python
from scrud_django import registration
from scrud_django.ninja import api


def branch_summary(request, key):
    # Return only what request.user may read as JSON.
    return {"name": key, "items": []}


scrud_api = api(
    types=[
        registration.computed_resource_type_spec(
            resource_type_uri="http://example.org/BranchSummary",
            slug="branch-summaries",
            schema_func=lambda: SCHEMA_JSON,
            context_func=lambda: CONTEXT_JSON,
            compute=branch_summary,
        ),
    ],
)
```

It routes `branch-summaries/<key>/` only (route name `branch-summaries-detail`,
in the API's namespace: `scrud:branch-summaries-detail`; no list route, so a
computed type is not in the service catalog, which gives each type's list URL)
and adds no revision history. A GET answers the content with an
`ETag` (the SHA-256 of its canonical JSON) and a 304 for a matching
`If-None-Match`; any method other than GET, HEAD and OPTIONS is a 405. The response carries the
`Link` headers to the type's schema and JSON-LD context, as a stored resource's
does. The route requires an authenticated
user and applies no authorization of its own to the content: `compute` must ask
the same checks the stored resources' views do. The type is registered, so a
published branch's prefix claims its slug, and the UI's page for it renders it
through the UI cascade as view-only content. Registering a slug again replaces
its `compute`.

On DRF (the `drf` extra), register it with
`registration.computed_resource_type` instead, which takes the same
arguments and returns the URL patterns to add (route name
`branch-summaries-detail`, outside any namespace), served by
`scrud_django.drf.computed.ComputedResourceViewSet`:

```python
urlpatterns += registration.computed_resource_type(
    resource_type_uri="http://example.org/BranchSummary",
    slug="branch-summaries",
    schema_func=lambda: SCHEMA_JSON,
    context_func=lambda: CONTEXT_JSON,
    compute=branch_summary,
)
```

In place of `compute=`, it takes a `viewset_class=`: a subclass of
`ComputedResourceViewSet` implementing `compute(self, request, key)`. One of
the two is needed; a type registered with only a DRF `viewset_class` has no
UI page and is served on DRF alone.

### Search (deprecated)

The haystack adapter (`scrud_django.search`, `scrud_django.search_indexes`,
the `search` extra) is deprecated in 0.22.0 and will be removed in 0.23.0.
scrud never queries its index. The index is written after the commit, in the
on-commit callback, and an index error is only logged, so it can drift from the
database. With a file-locked store such as Whoosh the request waits on its lock
with no timeout, and a delete that meets the lock fails, is only logged, and
leaves the resource in the index. Indexing policies (the `indexing-policies/`
type, `indexing_policy_func`) are read only by the adapter (or your copy of
it), so once it is removed they have no effect; whether #67's `SearchDocument`
uses them is decided there. Search is planned to return as a database-backed
`SearchDocument`, written in the write's transaction
(scrud-django issue [#67](https://gitlab.com/dcharbon/scrud-django/-/issues/67)):
it is not in this release.

What you see: a `DeprecationWarning` once a process for each of the processor
and `ResourceIndex` (Python's default filters hide it unless it is attributed
to `__main__`, so outside a test run, where pytest and `manage.py test` show
it, most projects never see it), and two system checks:
`scrud_django.W020` while `HAYSTACK_SIGNAL_PROCESSOR` names scrud's processor,
and `scrud_django.W021` while haystack is installed and a
`HAYSTACK_CONNECTIONS` entry does not list `ResourceIndex` in
`EXCLUDED_INDEXES`. `SILENCED_SYSTEM_CHECKS` silences either
(`["scrud_django.W020", "scrud_django.W021"]`).

What to do depends on whether you query resources through haystack.

If you do not, stop using the adapter:

- If `HAYSTACK_SIGNAL_PROCESSOR` names
  `scrud_django.search.OnCommitSignalProcessor`, remove it. That stops all
  signal-driven indexing, your own models' too (scrud's processor indexes
  every model with an index). If your own models need it, set haystack's
  `RealtimeSignalProcessor` (which indexes inside the write) or your own
  processor instead. A project already on another processor keeps it. Any
  other signal processor, such as `RealtimeSignalProcessor`, also indexes each
  resource on save, inside the write.
  A processor that subclasses `scrud_django.search.OnCommitSignalProcessor`
  is still scrud's adapter: no system check detects it, and it will fail to
  import in 0.23.0. Base it on haystack's `BaseSignalProcessor` or
  `RealtimeSignalProcessor`, or on a copy of the adapter.
- If you keep haystack for your own models, add
  `"EXCLUDED_INDEXES": ["scrud_django.search_indexes.ResourceIndex"]` to each
  `HAYSTACK_CONNECTIONS` entry: removing the processor alone does not stop
  `update_index` and `rebuild_index` from indexing resources through
  `ResourceIndex`. (haystack builds `ResourceIndex` whenever it loads its
  indexes: `update_index`, `rebuild_index`, a query, a signal processor
  handling a save.)
- If nothing else uses haystack, remove `haystack` from `INSTALLED_APPS`,
  `HAYSTACK_CONNECTIONS` and the `search` extra (once 0.23.0 drops the extra,
  an `INSTALLED_APPS` naming haystack would fail at startup, unless
  django-haystack is installed some other way).

If you do query the index, depend on django-haystack directly and copy the
adapter into your project before 0.23.0. Following either check's message
alone, by excluding `ResourceIndex` or removing the processor, silently stops
resource search, so copy first:

- Put the copy in a `search_indexes.py` of one of your installed apps.
- Point `HAYSTACK_SIGNAL_PROCESSOR` at the copy's processor.
- Remove the copy's `warn_deprecated(...)` calls, its `warn_deprecated`
  function and `_WARNED` (the function refers to `deprecation_message`,
  which the copy no longer imports), its `warnings` import (only that
  function used it), and its imports of `scrud_django.search` and
  `scrud_django.search_deprecation`. The copied `ResourceIndex.__init__`,
  which then only calls `super().__init__()`, can go too.
- Make its `.models` and `.utils` imports absolute (`scrud_django.models`,
  `scrud_django.utils`).
- Until you upgrade to 0.23.0, add the `EXCLUDED_INDEXES` entry above to each
  `HAYSTACK_CONNECTIONS` entry, so that scrud's own `ResourceIndex` and yours
  do not both handle `Resource`. Without it, haystack raises
  `ImproperlyConfigured` ("has more than one 'SearchIndex" handling the model)
  when it first loads its indexes, not at startup: Django starts and
  `manage.py check` passes, but a save while a signal processor is connected
  fails, as do `update_index` and a query. So does `migrate` on any database
  with a migration to apply (fresh, or upgrading scrud): recording the
  migration is a save, and it can leave the database partly migrated. The
  entry also stops scrud's index warning and W021.

Until 0.23.0, to keep using it: with the `search` extra, also add `haystack`
to `INSTALLED_APPS` and configure a connection, for example:

```python
HAYSTACK_CONNECTIONS = {
    "default": {
        "ENGINE": "haystack.backends.whoosh_backend.WhooshEngine",
        "PATH": BASE_DIR / "whoosh_index",
    },
}
HAYSTACK_SIGNAL_PROCESSOR = "scrud_django.search.OnCommitSignalProcessor"
```

`OnCommitSignalProcessor` updates the index when a write commits. haystack's
own `RealtimeSignalProcessor` indexes inside the write, so a write that
scrud-django then rolls back (for example with 403, when the stored resource
lands in a context the writer may not write in) would stay in the index.

### Workflow policies

A workflow policy (a `WorkflowPolicy` resource for one type in its
`rbac_context`, else the type's `SCRUD_WORKFLOW["DEFAULT_WORKFLOW_POLICIES"]`
entry) names its states in `initial_states` (where a create may put a
resource) and `states` (the others); a state is named in one of them, not
both. Each state's condition is a CEL expression over the resource's content,
each top-level property a variable. Unlike a grant's condition, it reads
`rbac_context` as stored: the whole value (a list for a resource in several
contexts), the same in every context the write is checked in, not the context
being checked. State conditions are compiled without type checking, so a
misspelled property (`stauts == "done"`) is accepted, never present, and its
state unreachable: `manage.py check --database default` warns
(`scrud_django.W005`) where a default policy's state condition or transition
requirement ([below](#transition-requirements)) reads a property its
type's JSON Schema does not define (`rbac_context` is always allowed); stored
type-bound policies are not checked (a flow's adopted revision is, against
each type in its domain: `scrud_django.W022`, see
[Workflow flows shared through roles](#workflow-flows-shared-through-roles)). It says nothing where it cannot tell: for a type not
registered on that database or whose schema is not stored there, a schema
without a `properties` object or one that may allow other properties
(`additionalProperties` `true` or a schema; absent counts as `false`) or add
some (`patternProperties`, `allOf`, `anyOf`, `oneOf`, `$ref`,
`if`/`then`/`else`, `dependencies`, `dependentSchemas`,
`unevaluatedProperties`), a default that is invalid (`scrud_django.E001`), or
a database that is not migrated. A condition that fails to evaluate (a
property the content lacks) is no match, and is logged at DEBUG on the
`scrud_django.workflow` logger, naming the policy and the state.

A settings default is a fallback, not a floor: a stored `WorkflowPolicy` for
a type in a context replaces the default for that type there (deleting it
restores the default); it is not combined with it and need not be stricter.
Writing a `WorkflowPolicy` is authorized by grants on the `WorkflowPolicy`
type in its context alone, not on the type it governs. So whoever may POST a
`WorkflowPolicy` in a context can, with no rights on the governed type, give
any type there a workflow of their own, looser than the default, and rename or
redefine its transitions, which changes what every `scrud_workflow` grant in
that context allows (its `authorized_transitions` name transitions). Treat
`http.POST`, `http.PUT` and `http.DELETE` on
`http://api.openteams.com/json-ld/WorkflowPolicy` as administrative grants;
no deployment-wide workflow invariant can be enforced through the defaults
(`docs/follow-ups.md`, `policy-defaults-are-fallbacks`). The same holds for
a revisioned policy (see "Policy revisions and adoption" below): adopting a
revision is a `http.PUT` of the policy and changes, at once, what every
`scrud_workflow` grant in the context allows, with no right on the governed
type; and whoever may POST or DELETE a
`http://api.openteams.com/json-ld/WorkflowPolicyRevision` in a context
decides which states the next adoption there may put in effect. Treat those
grants as administrative too, and so the writes of
`http://api.openteams.com/json-ld/ActionPolicy`, which make the server send
email to a context's users (see [Action policies](#action-policies)). A flow
(see [Workflow flows shared through roles](#workflow-flows-shared-through-roles))
reaches further: a `http.PUT` of it, or a revision drafted for it, in its
own `rbac_context` changes what grants naming it allow in **every** context
whose roles name it, whatever organization those contexts belong to.

A policy's state conditions must be mutually exclusive: content is in the
one state whose condition it meets. The order of the conditions decides
nothing, since a policy stored in a JSON column does not keep it
(PostgreSQL's `jsonb` and MySQL's JSON reorder an object's keys). Content
that meets the conditions of more than one state is ambiguous: a create or
update whose body is ambiguous, or an update of a resource whose stored
content is, is refused (400, `workflow-transition-invalid`, with the states
it meets in `matching_states` and in its message, unless the error is
hidden from a writer who may not read the policy or the resource). A policy
whose conditions overlap is not refused when it is written (whether two CEL
conditions can both hold is not decidable in general); write each condition
so that it excludes the others (`status == "review" && !published`, not
`status == "review"` beside `published`).

Superusers override the workflow policy where it would refuse their write
(#31). A superuser here is an active one (`is_active` and `is_superuser`,
`scrud_django.core.authz.is_workflow_superuser`). In each context the write
concerns, including those it enters (a create, a move in) and those it leaves,
a write the policy would refuse is allowed for them: content stored or proposed
in no state or in several, a transition the policy lacks, a `restrict_update`
state edited in place, a create or move in in no initial state. Their write is
then the transition `__OVERRIDE__` there (see "Workflow actions"), and is
logged. A transition's requirements ([below](#transition-requirements)) are not
asked of them. Where the policy allows a superuser's write, it is reported as
its real transition (`submit`, `__SAME_STATE__`, `__INITIALIZE__`), not as an
override, and nothing is logged. What still applies to them: the type's JSON
Schema (a body that fails it is a 400), the RBAC checks (request, object and
post-save; scoped-rbac allows superusers), and the type's own hook checks
(`TypeOptions.checks`), which are asked about the transition `__OVERRIDE__`
(`current_transition()` returns it), so a hook can refuse an override.
scoped-rbac decides superusers by `is_superuser` alone, without `is_active`,
while the workflow requires an active user (`docs/follow-ups.md`,
`superuser-is-active`). A grant conditioned on `scrud_workflow` that names
`__OVERRIDE__` gives anyone else nothing: only a superuser's write is ever an
override. A superuser is also outside every workflow flow (see [Workflow flows
shared through roles](#workflow-flows-shared-through-roles)): their writes
record no flow transition and fire no action keyed by one.

#### Transition requirements

A workflow answers two questions about a move. Who may take a transition is
authorization: `scrud_workflow` grants, their `authorized_transitions` and
`when`. What the content must meet for the move to be made, by the writers
the workflow governs, is the transition's `requires`, a list of requirements:

```json
{
  "submit": {
    "from": "filling",
    "to": "awaiting_approval",
    "requires": [
      {"if": "complete", "message": "Answer every required item before submitting.", "name": "complete"}
    ]
  }
}
```

(a `transitions` object). State conditions only say where content is; keep a
rule about a move in `requires`, so that content breaking it is told why and
changing it strands no stored instance.

- `if` (required) is a CEL condition, compiled and evaluated as a state
  condition is, over the content to be stored: each top-level property a
  variable (`rbac_context` its whole value, as a state condition reads it),
  and nothing else. It cannot read
  `requester`, `stored` or a grant's facts; what depends on who is writing
  belongs in a grant's `when`.
- `message` (required, a non-empty string) is shown to the refused writer as
  written.
- `name` (optional, a string, unique within the transition) lets a client map
  an unmet requirement to a field or a hint.
- `requires` may be left out or empty, and is accepted wherever `transitions`
  is: a legacy policy, a revision (a flow's too) and a settings default. A
  value that is not a list, an entry that is not an object with these keys
  alone, a repeated `name`, an `if` that does not compile, and an `if` calling
  a function the workflow's CEL environment lacks (it has CEL's standard
  functions and macros, `has()` among them, and no registered one such as
  `changed`) are refused (400, `workflow-policy-invalid`; a settings default
  is `scrud_django.E001`, a stored policy or revision `scrud_django.E005`).

A requirement is met only when its `if` is `true`. One that cannot be decided
(an evaluation error, such as a property the content lacks, or a result that
is not a boolean) is unmet, and is logged at WARNING on the
`scrud_django.workflow` logger, naming the policy, the transition and the
requirement (its name, else its position in the list).

Requirements apply to the transitions a policy names, never to
`__INITIALIZE__`, `__SAME_STATE__` or `__OVERRIDE__`: a create, and an edit
within a state with no named transition from it to itself, are governed as
before by `initial_states`, `restrict_update` and grants. A type-bound policy's
requirements bind every writer it validates, plain grants included, superusers
excepted; a flow's bind the writers who write through a grant naming it (see
[Workflow flows shared through roles](#workflow-flows-shared-through-roles),
which also says how a refusal is answered). The writer is authorized first: one
who is not is never told of a requirement. Adopting a revision checks no
requirement against stored instances, and asking what a user may do
([above](#what-a-user-may-do-now-and-my-work)) evaluates none, having no
content to ask it of.

#### Policy revisions and adoption

A `WorkflowPolicy` is in one of two forms, told apart by its content:

- **Legacy** (every policy stored before revisions existed): its own
  `initial_states`, `states` and `transitions` (all three; a body with only
  some of them is refused) and, optionally, `restrict_update` and a `name`.
  An edit takes effect at once, as it always has.
- **Revisioned**: none of those three, and at least one of `name`,
  `adopted` and `last_revision` (in practice a `name`, which it needs). Its
  states live in immutable `WorkflowPolicyRevision` resources, and nothing
  changes what is in effect but an explicit adoption.

Content with neither form's fields (`{"resource_type": ..., "rbac_context":
...}` alone, or stored content that is not an object) is the legacy form:
a POST or PUT of it is refused for its missing state fields (400), and one
stored past the API (`ResourceRegistration`, `loaddata`) is in effect as an
empty policy in which no content is in a state, refusing every write of its
type in its context, as it always was; `manage.py check --database default`
warns of it (`scrud_django.W015`, as of any legacy policy lacking some of
the three: it fails closed, so a Warning).

```json
{
  "rbac_context": "acme",
  "resource_type": "https://checklists.example/types/acme/mr-checklist",
  "name": "review-approve",
  "last_revision": 2,
  "adopted": 2
}
```

- `name` is required, a non-empty string. It names the policy to people;
  the one-policy-per-type-per-context rule is unchanged.
- `adopted` is the number of the revision in effect, or `null` (or absent)
  for none. A revisioned policy adopting none is not in effect: its type
  falls back to its settings default in that context (none: no workflow),
  as if no policy were stored. It still counts as that type's policy there.
- `last_revision` is the server's: the number of the policy's last revision
  drafted. A POST of a policy that sends one is refused, and a PUT must send
  it exactly as stored (left out when the policy has none): GET the policy,
  change what you mean to, and PUT it back.
- A body with state fields and `adopted` both is refused, as is
  `restrict_update` in the revisioned form (its revisions hold it): 400,
  `workflow-policy-invalid`, with the reason.
- A revisioned policy, or one that has revisions, cannot change its
  `resource_type` or `rbac_context` (400): its revisions were drafted for
  them. A revisioned policy cannot be PUT back into the legacy form (400).

Revisions are resources of the built-in type
`http://api.openteams.com/json-ld/WorkflowPolicyRevision` (slug
`workflow-policy-revisions`, served beside `workflow-policies/` by every API,
ninja and DRF alike):

```json
{
  "rbac_context": "acme",
  "policy": "42",
  "revision": 3,
  "initial_states": {"filling": "!submitted"},
  "states": {"awaiting_approval": "submitted && !has(review.decision)"},
  "transitions": {"submit": {"from": "filling", "to": "awaiting_approval"}},
  "restrict_update": ["awaiting_approval"]
}
```

- **Drafting** is a POST. `policy` is the key of a stored `WorkflowPolicy`
  (either form) as a canonical string (its primary key, `"42"`; not `42` or
  `"042"`), and `rbac_context` must be that policy's (absent is the default
  context, `""`); otherwise it is refused (400), alike for a key no policy
  has and for a policy in another context. Its state fields pass the checks
  a legacy policy's do (400, `workflow-policy-invalid`, with the reason). A
  policy stored past the API in neither form takes no draft: it is missing
  some of `initial_states`, `states` and `transitions`, or all of them with
  none of `name`, `adopted` and `last_revision`. The POST is refused (400,
  `workflow-policy-invalid`, naming the missing fields); PUT the policy, in
  either form, first. `revision` is sent by the client and must be the
  policy's `last_revision + 1` (the first is 1): a wrong or missing number
  is refused, naming the expected one. The POST also writes the policy: it
  records the number as the policy's `last_revision` (a new ETag for the
  policy). It does so under the `WorkflowPolicy` type lock, so a number is
  never reused, even once its revision is deleted, and of two drafts racing
  for one number the second is refused. Drafting changes no other write's
  outcome.
- **A revision cannot be changed**: every PUT of one is refused (400,
  `workflow-policy-invalid`, "a WorkflowPolicyRevision cannot be changed;
  draft a new revision").
- **Deleting** a revision is refused while its policy adopts it (409,
  `workflow-policy-revision-in-use`), and allowed otherwise. Deleting a
  policy that has revisions is refused (409, `workflow-policy-in-use`,
  naming how many); revisions in any context count, so one stored past the
  API in another context blocks the delete too. To remove a revisioned
  policy, PUT it with `"adopted": null`, delete its revisions, then delete
  it.

**Adopting** a revision is a PUT of the policy that changes `adopted`: to
another revision (later or earlier), or to `null`, which puts the settings
default back in effect. An adoption is always a PUT: a revision names a
stored policy, so none can exist for a policy being created, and a POST of a
policy with a non-null `adopted` is refused (400). `adopted` must be the
number of one of the policy's own revisions, in its context (400 otherwise),
whose states pass the policy checks (a revision stored past the API that
does not, `scrud_django.E005`, is refused with a 400
`workflow-policy-invalid` naming it). A PUT that leaves `adopted` as stored
(renaming the policy) is no adoption. From the adoption's commit, the write
check, `may_act`, `may_act_on`, `actionable` and `my-work/mine/` all answer
by the adopted revision: they read it through the one policy lookup.

An adoption is refused when it would strand an instance: in the write's
transaction, every instance of the policy's `resource_type` in its
`rbac_context` must be in exactly one state (initial or not) of what the
adoption puts in effect (the revision; for `null`, the settings default,
with no check when there is none). Content in no state could not be updated
afterwards, and content in several would be refused as ambiguous. The
instances are the type's resources whose contexts include the policy's, and
the rows of each of an app's own models governed under the type's IRI
(`govern`, see
[Your own models with workflow (ninja)](#your-own-models-with-workflow-ninja))
whose `contexts_for` includes it, read through its `state_of`, on the
database the model is written on (`router.db_for_write(model)`); a row in no
context is under the settings default only and is not checked. The instances are read with their rows locked, so
an update of one waits for the adoption and is then decided under what it
put in effect: rows on another database than the policy's are locked in a
transaction there that the write opens first and ends after the policy's
has committed (the two do not commit atomically: `docs/follow-ups.md`,
`adoption-cross-database-commit`). The refusal is a 409:

```json
{
  "type": "https://api.openteams.com/http-problem/workflow-policy-revision-stranded",
  "title": "Workflow revision would strand resources",
  "status": 409,
  "detail": "Revision 3 of workflow policy 'review-approve' leaves 3 resources of https://checklists.example/types/acme/mr-checklist in context 'acme' in no state or in several: 41, 57, checklists.Step 9.",
  "revision": 3,
  "count": 3,
  "stranded": [
    {"key": "41", "href": "https://example.com/api/acme-mr-checklist/41/", "states": []},
    {"key": "57", "href": "https://example.com/api/acme-mr-checklist/57/", "states": ["approved", "rejected"]},
    {"model": "checklists.Step", "key": "9", "href": null, "states": [], "error": "KeyError"}
  ]
}
```

- `stranded` names each instance by key, with its link (`null` when the
  API serving the adoption has no route for its type) and the states of
  the adopted policy it is in (`[]` for none), resources first, up to 100;
  `count` counts them all. A row of an own model also names its `model`
  (`app_label.Model`) and has no link (`href` `null`: scrud cannot reverse an
  app's own routes); when its `state_of` or `contexts_for` raised, it is
  stranded in no state with `error`, the exception's class name (it could
  not be written either), and the exception is logged as a warning, with
  its traceback, on the `scrud_django.workflow` logger. A database error is
  raised, not reported.
- The refusal names the instances whatever the adopter may read: adoption
  is administrative, as a `TypeDefinition`'s schema check is.
- It applies to superusers too: it is an integrity check, not workflow
  authorization, which superusers override (#31).
- Server-side writes (`ResourceRegistration`) skip it, as they skip a
  policy's validation.
- A create (or a move into the context) committing while an adoption checks
  is not seen (`docs/follow-ups.md`, `adoption-create-race`), and a write
  racing an un-adopt followed by a delete of the revision can fail
  (`adopted-revision-read-race`).

**Converting** a legacy policy: POST its revisions (their `policy` naming
it, in its context), then PUT the policy in the revisioned form, with its
`resource_type`, `rbac_context`, a `name`, `last_revision` as stored, and
`adopted`. That PUT is an adoption and is checked as one.

Workflow errors under a revisioned policy name the revision: the problem's
`revision` is its number and its message ends "(revision N of the workflow
policy)"; `ContextDecision.policy` (a `StoredPolicyReference`, its URL the
policy's) carries the revision too (`revision`, `revision_number`) to
receivers and actions. An error shows the policy and its states only to a
writer who may GET both the policy and the adopted revision; to anyone else
it is hidden, as it is from a writer who may not read a legacy policy, on
ninja and DRF alike.

Drafting and adopting are granted on two types, so a role may hold one
without the other, with no conditions needed. Each grant is asked in the
policy's `rbac_context`:

| Act | Grant |
|---|---|
| Create a policy (either form) | `http.POST` on `WorkflowPolicy` |
| Draft a revision | `http.POST` on `WorkflowPolicyRevision` |
| Adopt (or un-adopt) a revision, convert a policy | `http.PUT` on `WorkflowPolicy` |
| Remove a draft | `http.DELETE` on `WorkflowPolicyRevision` |
| Delete a policy | `http.DELETE` on `WorkflowPolicy` |

No right on the governed type is needed for any of them. Finer rules use
what exists: grant conditions (`changed(stored, proposed, ['adopted'])` on a
`http.PUT`), or a `WorkflowPolicy` whose `resource_type` is
`http://api.openteams.com/json-ld/WorkflowPolicy` (or `...WorkflowPolicyRevision`)
with `scrud_workflow` grants on its transitions. For instance, in "org":

```json
{
  "resource_type": "http://api.openteams.com/json-ld/WorkflowPolicy",
  "rbac_context": "org",
  "initial_states": {"idle": "adopted == null"},
  "states": {"live": "adopted != null"},
  "transitions": {"go_live": {"from": "idle", "to": "live"}}
}
```

A role granted `http.PUT` on `WorkflowPolicy` with
`"authorized_transitions": ["go_live"]` may then adopt a first revision of
an idle policy; one granted only `["__SAME_STATE__"]` is refused (400,
`workflow-transition-invalid`). A condition reading a property the content
lacks matches nothing, so a revisioned policy in that context must send
`"adopted": null` rather than leave it out. A legacy-form policy cannot
send `adopted` at all (a body with both is refused), so in that context
every legacy-form policy is in no state, this one included (it governs
itself): only a superuser can create or update one there. Use such a
policy only in a context that holds revisioned policies alone, or write
conditions that cover the legacy form too (an `idle` of
`adopted == null || initial_states != null` holds for a legacy policy:
a missing property fails its side of `||` only).

Drafting a revision also writes its policy, server-side: it records the
revision's number as the policy's `last_revision`
(`ResourceRegistration.update_locked`, under the type lock). That write is
authorized by the draft's own grant (`http.POST` on
`WorkflowPolicyRevision`) alone: a policy over `WorkflowPolicy`, as above,
does not decide it. Where the policy's new content is in no state of it, or
the write is no transition it allows (a `restrict_update` of `["live"]`
above, for a live policy), the write is still made and only logged, at
WARNING on the `scrud_django.workflow` logger, as any save that skipped
the workflow check is. And it is a policy update to everything downstream:
the outbox (when `WorkflowPolicy` is in `SCRUD_OUTBOX["TYPES"]`) records an
update event for it, and `scrud_post_save` is sent for it, beside the
revision's own create.

Adopting a revision re-points everything that names a transition, as
editing a legacy policy does: every `scrud_workflow` grant in the context
(a grant naming a transition the revision lacks, renamed or dropped, then
allows nothing), and every `on_transition` action (see "Workflow actions";
one keyed by a name the revision renames stops firing for it). Adoption
does not scan roles for such grants (`docs/follow-ups.md`,
`adoption-grant-scan`): check them before adopting. (A flow's adoption reads
the roles naming it, to find its contexts, but does not report their grants
either.)

`manage.py check --database <alias>` reports a stored revision whose state
fields fail the policy checks (`scrud_django.E005`, naming the revision and
its policy) and a revisioned policy whose `adopted` names none of its own
revisions in its context, as one stored past the API can
(`scrud_django.E021`): until it is fixed, every write of its type in that
context fails with `ImproperlyConfigured` (a 500), as with two policies
there. A type-bound policy (legacy or revisioned) applies to one type in
one context, and several of them for one type in one context are not
supported (#40); one flow for several types, families and contexts is the
domain form, below.

#### Workflow flows shared through roles

A `WorkflowPolicy` in the **domain form** is a *flow*: one stored policy, with
its name, revisions and adoption as above, that can govern any number of
types in any number of contexts. It is chosen by roles, not by types: a
`scrud_workflow` grant names the flow it draws its transitions from, so the
association of a workflow with a type is made where the role is defined and
assigned. Types and resources never name their workflow. A checklist app can
ship "Simple" and "Review & approve" once and give them to every
organization that uses it; adopting a revision of one changes it for all of
them, under the stranded-instance check (below).

A flow is a `WorkflowPolicy` with a `domain` in place of `resource_type`:

```json
{
  "rbac_context": "checklists",
  "urn": "urn:scrud:workflow:checklists:review-and-approve",
  "name": "Review & approve",
  "domain": ["https://checklists.example/types/"]
}
```

- `domain` is a non-empty list of distinct entries, each a type IRI that is
  registered (a `ResourceType` row, a type code claims, or the IRI an app's
  own model is governed under, `govern`) or a type family's prefix (stored
  or declared in code); anything else is refused (400,
  `workflow-policy-invalid`). It declares the types whose properties the
  flow's states read; a family entry covers the types added to the family
  later. A PUT may change it.
- A body with both `domain` and `resource_type` is refused (400), and a
  policy cannot change between the domain form and the forms bound to one
  `resource_type`. The rest is the revisioned form's: a `name` is required,
  the states live in `WorkflowPolicyRevision`s, drafted, adopted and
  deleted exactly as above (the revisions are in the policy's
  `rbac_context`), there is no `restrict_update` on the policy, and a POST
  adopts nothing.
- `rbac_context` is where the flow is stored and administered (who may PUT
  it, draft its revisions, delete it), never where it applies: a grant in
  any context may name it. It cannot change.
- Any number of flows may share a type and a context: the URN is a flow's
  identity, and the one-policy-per-type-per-context rule is the type-bound
  forms' only. A flow is never found by the type-bound lookup (a type with
  no `WorkflowPolicy` of its own in a context falls back to its settings
  default there, whatever flows exist); it applies only through grants.

**URNs.** Every `WorkflowPolicy`, in any form, has a `urn` in its content,
`urn:scrud:workflow:<authority>:<name>`. The prefix is compared exactly (in
lowercase), `<authority>` has no `:` and is chosen freely by the app or
organization that writes the policy (a provisional rule, which may be
tightened), `<name>` is the rest (`:` allowed); both are non-empty and use
RFC 8141's NSS characters, and a URN is at most 255 characters. A POST
without one gets `urn:scrud:workflow:uuid:<uuid4>`, and the migration
`scrud_django.0011_resource_urn` gives every policy stored before it one,
so run `migrate`. A malformed URN is refused (400), one another resource
has is a 409 (`resource-urn-taken`, also when a concurrent write took it
first), and a PUT that changes it is a 400; a PUT that leaves it out keeps
it. The URN is content, so conditions read it as they read `rbac_context`;
scrud mirrors it into a unique column of `Resource` (`Resource.urn`) for
lookups. Only a `WorkflowPolicy`'s `urn` is mirrored: another type's `urn`
property is ordinary content. A role template that names flows by URN works
unchanged in every deployment that stores the flows with those URNs; two
apps choosing the same `<authority>:<name>` conflict (409) only when
installed together.

**Grants naming a flow.** A `scrud_workflow` condition takes an optional
`policy`, the flow's URN or a relative URI of its `workflow-policies`
detail route on any scrud API, ninja or DRF, unversioned or of any version
or mount (`/api/v1/workflow-policies/12/`; only the route's key is used):

```json
{
  "http.PUT": {
    "https://checklists.example/types/release-checklist": {
      "condition": {
        "operator": "scrud_workflow",
        "policy": "urn:scrud:workflow:checklists:review-and-approve",
        "authorized_transitions": ["submit", "__SAME_STATE__"]
      }
    }
  }
}
```

- The grant draws its transitions from that flow's adopted revision, in
  every context where the role is assigned: it allows a write whose
  transition under the flow is one it lists, and its `when` (above) reads
  `prior_states` and `transition` under the flow. With `policy`,
  `"authorized_transitions": ["*"]` lists every transition of the flow's
  adopted revision, `__INITIALIZE__` and `__SAME_STATE__` included, so a
  grant written today needs no edit when a later revision adds a
  transition; without `policy`, `"*"` is still a transition's name.
- It allows nothing when its `policy` names no `WorkflowPolicy`, one bound
  to a `resource_type`, one whose domain does not cover the grant's type,
  or one adopting nothing (until it adopts a revision), and when the write
  is no valid transition under the flow (content in no state of it, or in
  several, or no transition of it between the two states). A transition it
  lists must also meet the flow's
  [requirements](#transition-requirements) for it, or the grant allows
  nothing (see "How a refused write is answered" below).
- Naming a flow needs only the right to write the role: the role's writer
  and the requester need not be able to read it. Role writes are
  scoped-rbac's, which cannot refuse a bad `policy`; `manage.py check
  --database default` warns of each (`scrud_django.W023`: not a URN nor a
  relative URI, `null` included, naming no policy, a type-bound one, or one
  whose domain does not cover the type), and the grant fails closed.
- A grant without `policy` means what it always meant: transitions of the
  type-bound policy (stored, or the settings default) of the type in the
  context.

**Whose flows, and how grants combine.** A write's flows are the
*writer's*: the flows their grants on the type (or `"*"`), for the write's
method, name in the write's contexts, read from their role assignments
(assigned in that context or in `"*"`) and the settings defaults
(`POLICY_FOR_AUTHENTICATED`, `POLICY_FOR_STAFF`, or `POLICY_FOR_UNAUTHENTICATED`
for an anonymous writer), each grant on its own; a role whose definition
scoped-rbac refuses names none. A superuser is a platform administrator,
outside every flow: no flow is gathered for them, and their writes record no
flow transition. In each context of a write:

1. The type-bound policy, if any, applies exactly as before: a write
   invalid under it (content in no state or several, a transition it lacks,
   a `restrict_update` edit) is refused, whatever grants or flows say.
2. Each of the writer's flows there computes its own prior and proposed
   states and transition. A write invalid under a flow, or one that does not
   meet the requirements of its transition there, is allowed nothing by that
   flow's grants; another grant may still allow it.
3. The write is allowed when any grant allows it (scoped-rbac's any-of): a
   plain grant (no workflow restriction), a `scrud_workflow` grant without
   `policy` (under step 1), or one naming a flow (under step 2). In a
   context with no type-bound policy, a `scrud_workflow` grant without
   `policy` still allows nothing (403).

A write that removes the content from a context (a PUT whose
`rbac_context` leaves it out) makes its transition there from the stored
content, under the type-bound policy or the writer's flows alike. Where
neither applies there it needs no grant there, as before; where only the
writer's flows do, it is asked there like any other write: a plain grant
there allows it, and a flow grant only if it lists that transition (a
writer holding a flow grant there that does not is refused, 403).

So **a plain grant is not restricted by any flow**: a role allowed to PUT a
type in a context with no workflow condition may put the content in any
state there, or none. That is the application's design to get right, not
the platform's: give application administrators `scrud_workflow` grants
naming each flow with `["*"]` rather than plain grants, and give plain write
grants to nobody who acts in a flow, so every change records its transition
and fires its actions. Tooling to find roles whose plain grants bypass a
flow is later work (`docs/follow-ups.md`, `flow-plain-grant-tooling`). Two
grants naming different flows for one type both apply: a transition either
allows is allowed (overlapping flows, #40). A plain grant is bound by no
flow's [requirements](#transition-requirements) either; a type-bound policy's
still bind it.

**How a refused write is answered.** Under a flow, each step is asked in this
order: the states of the content, the transition between them, whether a
grant authorizes it (`authorized_transitions`, then `when`), and then the
transition's requirements. Requirements bind everyone who writes through a
grant naming the flow, an application administrator with `["*"]` included; a
writer whose plain grant allows the write, and a superuser, are not bound.
Where no type-bound policy applies in the context and no grant allows the
write, the answer is the first of these that fits:

1. **400, `workflow-requirement-unmet`**: a flow grant authorized the
   transition, and the content does not meet the flow's requirements for it.
2. **400, `workflow-transition-invalid`**: the write is no valid transition
   under a flow (content in no state of it or in several, or a move it lacks),
   and the writer *may act from the prior state* under that flow. That is: a
   grant naming the flow, for the write's method and type in that context,
   lists a candidate transition and its `when`, if any, holds with
   `transition` bound to that candidate. The candidates are the flow's
   transitions from the stored content's state, `__SAME_STATE__` among them
   unless the state is in `restrict_update` or a named transition leads from
   it to itself (from a `restrict_update` state, a transition leading back to
   it is a candidate only when it is the state's in-place one); for a create,
   or a move into the context, `__INITIALIZE__` alone. `["*"]` lists them
   all, and the `when` is asked for each candidate listed, in turn, until one
   holds (an evaluation error is not holding). Stored content in no state of
   the flow, or in several, has no candidates (content in several is logged
   at WARNING on the `scrud_django.workflow` logger, naming the flow, its
   revision and the stored resource).
3. **403**, as for any writer no grant authorizes, with the grants' messages.
   A writer who is not authorized learns nothing of a flow's requirements.

So an assignee who proposes content the flow has no state for is told so, and
a bystander is told only that the write is not theirs. A write another grant
allows is not refused by any of this. A check of the view or type that
narrows the grants (DRF's `IsAuthorized` permissions, a type's
`TypeOptions.checks`) is asked before either 400 is given: a write it
refuses is refused as that check's refusal always was, whether a grant
allowed the write or none did, so a writer it refuses learns nothing of a
flow's requirements or states.

Where a type-bound policy applies, it answers first, as before: a write
invalid under it is its 400, and a writer it does not authorize gets its 400
("The user isn't authorized to perform this state transition on this
resource."), except that a flow grant that authorized the move, refused by its
flow's requirements, makes it a `workflow-requirement-unmet`. Its own
requirements are checked once the write is authorized by any grant; when a
flow grant was to authorize it, the unmet requirements of the flow and of the
policy are all listed. A write in several contexts is decided first in the
contexts where a type-bound policy applies (a write invalid under any
type-bound policy is that refusal, before any writer is authorized), then in
those where none does; the first context that refuses it gives the answer.

A `workflow-requirement-unmet` problem, the same from the ninja and the DRF
API, to a writer who may read the flow:

```json
{
  "type": "https://api.openteams.com/http-problem/workflow-requirement-unmet",
  "title": "The move's requirements are not met",
  "status": 400,
  "detail": "Answer every required item before submitting.",
  "unmet": [
    {
      "policy": "urn:scrud:workflow:checklists:review-and-approve",
      "revision": 1,
      "transition": "submit",
      "requirements": [
        {"name": "complete", "message": "Answer every required item before submitting."}
      ]
    }
  ]
}
```

- `unmet` is always a list, with one entry per flow (by URN) whose
  requirements refused the write, then one for the type-bound policy;
  `requirements` lists those unmet in the order the transition lists them,
  `name` left out of an unnamed one. `detail` joins their messages with a
  space. The problem has no `reasons`.
- `policy` is the flow's or policy's URN and `revision` its adopted
  revision's number, `null` for a type-bound policy without one (a settings
  default has neither).
- The messages are always shown. `policy`, `revision` and `transition` are
  left out (the keys absent) for a writer who may not GET the policy and its
  revision, or, for an update, the stored resource.
- It is its own problem type, and in Python its own exception,
  `scrud_django.exceptions.WorkflowRequirementUnmetError` (not a subclass of
  `WorkflowTransitionError`).

The `workflow-transition-invalid` of item 2 names no policy or states of its
own: its `reasons` name the flows, "... saw no valid transition.", to a
writer who may read them; where the content is in several states of a flow,
its reason names them, "... saw no valid transition: the content meets the
conditions of more than one of its states ('awaiting_approval',
'flagged').".

A 403's `reasons`, and a type-bound policy's refusal of a writer it does not
authorize, name the flows tried, "The workflow
urn:scrud:workflow:checklists:review-and-approve (revision 2) saw the
transition 'approve'." (or "saw no valid transition"), each only for a
writer who may GET both the flow and its adopted revision; to anyone else it
is left out. A grant whose `policy` did not resolve, or does not cover the
type, is not named (`flow-reference-refusal-reasons`; `W023` reports it).

The facts other conditions read stay type-bound: `prior_states`,
`transition` and `current_transition()` in a plain CEL condition, a
permission class or a type's hooks (`TypeOptions.checks`) are the type-bound
policy's (none where it has none); only a flow grant's `when` reads its
flow's.

**What a write records.** `ContextDecision` (see
[Workflow actions](#workflow-actions)) keeps its type-bound `policy`,
`transition` and `error` as before, and adds `flows`: a
`FlowTransition` (`urn`, `revision`, the number of the flow's adopted
revision, `transition`, a `TransitionData`, and `entered`, the states
entered) for each of the writer's flows in that context under which the
write is a valid transition, by URN, whichever grant allowed it (a writer
holding a plain grant beside a flow grant still records the flow's
transition, even when that flow's requirements are unmet: the plain grant
is bound by none, the transition is made, and actions on it run). A context
where no type-bound policy applies now has a
decision when the writer's flows record one there:
`ContextDecision.flows_only` is true, and its `policy`, `transition` and
`error` are `None`. A `scrud_post_save` receiver or `on_save` action that
reads `entry.policy` or `entry.transition` of each of `decision.contexts`
must allow for that (skip `entry.flows_only`). `WorkflowDecision`'s
`transitions`, `transition_data` and `transition_error` (and the keyword
arguments of those names) read the type-bound entries only, and
`on_transition` actions fire for type-bound transitions only: an action on a
flow's transition is an action policy's (below). A superuser's write, and a
save no workflow check decided (`ResourceRegistration`, the admin, server
code), record no flow.

`OutboxEvent.transitions` keeps its type-bound entries, and
`OutboxEvent.flow_transitions` lists the flows' as `{"context", "workflow",
"revision", "transition", "prior_state", "proposed_state", "leaving"}`
(`workflow` the flow's URN; `[]` for a write without one and for events
stored before it). The outbox app's migration
`scrud_django_outbox.0004_outboxevent_flow_transitions` adds the column:
run `migrate`.

Action policies fire for flows too: a rule keyed by a transition fires for
that name taken under the type-bound policy or any of the writer's flows,
and one keyed by a state for the states entered under any of them. A run
from a flow has `workflow` (the flow's URN) and `revision` in its
`trigger`; a type-bound run's trigger has neither, so a `to` reading it
tests it first (`has(trigger.workflow) ? ... : ...`), as reading a missing
key is an evaluation error that names nobody. One rule records one run per
source of its trigger: a write that takes `submit` under the type-bound
policy and under a flow records two runs (two emails to one recipient). At
send time a flow's run is judged under the flow's adopted revision then
(its state rule skipped as `"state left"` when the instance is in none of
it, `"no workflow"` when the flow is gone, adopts nothing, or no longer
covers the type), not under the context's type-bound policy; whether a role
in the run's context still names the flow is not asked. With
`only_if_may_act`, a recipient counts only with an exit of the run's own
flow (`Move.policy`, below), a type-bound run's only with a type-bound one.

**Moves and my work** answer through the same flows as the write: the user's
flows in each context add their states and moves after the type-bound ones,
each `Move` naming its flow in `policy` (its URN; `None` for a move under the
type-bound policy or a settings default), since two flows may each offer a
`submit` to states of their own; `my-work/mine/` exits carry it too (`"policy":
...`), and an instance is listed when any of the user's flows offers it a move.
Neither evaluates a transition's requirements, which depend on the content the
move would propose: a move offered may still be refused for them. Where no
type-bound policy applies, a user whose grants name no flow there has no states
and no in-place answer (`None`), while one whose grants name a flow gets the
in-place answer even for content in none of the flow's states (no transition
under the flow, so their other grants decide it: a plain grant answers yes).

**Adopting** a revision of a flow (a PUT changing `adopted`) runs the
stranded-instance check over:

- the **contexts** the flow is used in: every context a role naming it (by
  URN or relative URI, in any `scrud_workflow` grant of its definition) is
  assigned in; every context holding an instance of a domain type when a
  settings default, or a role assigned in `"*"`, names it;
- the **types** in its domain at the time of the PUT (a family entry's
  current types);
- the **instances**: those types' resources in those contexts, and the rows
  of the app's own models governed under them, read and locked as for a
  type-bound adoption.

The contexts and the types are taken apart: in each context the flow is
used in, every instance of every type in its domain is checked, even one
whose grants there name another flow. Give a flow the domain of the types
it governs (or a family all of whose types it suits), or its adoption is
refused for instances another flow governs (`docs/follow-ups.md`,
`flow-adoption-scope`).

An instance in no state or in several of the revision is stranded, and the
adoption is refused with the same 409, each `stranded` entry also naming its
`type` and the `context` it was found stranded in (each instance once, its
first context in order):

```json
{
  "type": "https://api.openteams.com/http-problem/workflow-policy-revision-stranded",
  "title": "Workflow revision would strand resources",
  "status": 409,
  "detail": "Revision 2 of workflow policy 'Review & approve' (urn:scrud:workflow:checklists:review-and-approve) leaves 1 resource of its domain in contexts 'acme', 'globex' in no state or in several: 41 (https://checklists.example/types/release-checklist in 'globex').",
  "revision": 2,
  "count": 1,
  "stranded": [
    {"type": "https://checklists.example/types/release-checklist", "context": "globex", "key": "41", "href": "https://example.com/api/release-checklists/41/", "states": []}
  ]
}
```

A context no role assignment brings the flow into is not checked, nor is
un-adopting (`"adopted": null` puts nothing in effect: grants naming the
flow then allow nothing). Writes of roles and role assignments are not
checked against stranded instances: assigning a role naming a flow in a new
context, or naming a flow in a role, can leave instances there in no state
of it (their writes through flow grants are then refused until they are
fixed), and so can a PUT widening a flow's domain or a type added to a
family entry (`docs/follow-ups.md`, `flow-role-write-tooling`). The known
races are the type-bound adoption's (`adoption-create-race`).

**Deleting** a flow that a stored role's grant names is refused (409,
`workflow-policy-in-use`, naming the roles): change those roles first. A
flow with revisions is refused as any revisioned policy is.

**The property warning.** A domain declares the types whose properties the
flow's states and requirements read. `manage.py check --database default` warns
(`scrud_django.W022`) for each state condition and transition requirement of a
flow's adopted revision that reads a top-level property the JSON Schema of a
type in its domain does not define (judged as `W005` judges a settings
default's: `rbac_context` always allowed, nothing said for a schema that may
allow other properties), naming the flow, the state or requirement, the type
and the property;
an adoption, and a PUT changing the domain of a flow adopting a revision, log
the same at WARNING on the `scrud_django.workflow` logger. It is never a
refusal: such content is in none of those states, and meets no such
requirement. `scrud_django.W018` (an action policy that never fires) is not
said for a context where a role assigned there (or in `"*"`), or a settings
default, names a flow covering the type. That is as loose as an adoption's
scope: the role's grant naming the flow may be on another type, so a policy
whose rules no grant there can trigger may go unreported (follow-up
`flow-adoption-scope`).

**Administering a shared flow.** Creating, adopting and deleting a flow
need `http.POST`, `http.PUT` and `http.DELETE` on `WorkflowPolicy`, and
drafting `http.POST` on `WorkflowPolicyRevision`, in the flow's own
`rbac_context`, as for any policy. That PUT changes, at once, what every
grant naming the flow allows, in every context whose roles name it,
whatever organization those contexts belong to: treat those grants on a
shared flow's context as the administrative grants of every organization
using it.

For example, a checklist app keeps its types in the family
`https://checklists.example/types/` and stores two flows in its context
`checklists`: "Simple", for to-do lists,

```json
{
  "rbac_context": "checklists",
  "urn": "urn:scrud:workflow:checklists:simple",
  "name": "Simple",
  "domain": ["https://checklists.example/types/todo"]
}
```

whose revision 1 (its `policy` the flow's key) is

```json
{
  "rbac_context": "checklists",
  "policy": "12",
  "revision": 1,
  "initial_states": {"open": "!done"},
  "states": {"done": "done"},
  "transitions": {
    "finish": {"from": "open", "to": "done"},
    "reopen": {"from": "done", "to": "open"}
  }
}
```

and "Review & approve", for release checklists,

```json
{
  "rbac_context": "checklists",
  "urn": "urn:scrud:workflow:checklists:review-and-approve",
  "name": "Review & approve",
  "domain": ["https://checklists.example/types/release-checklist"]
}
```

whose revision 1 is

```json
{
  "rbac_context": "checklists",
  "policy": "13",
  "revision": 1,
  "initial_states": {"filling": "step == \"filling\""},
  "states": {
    "awaiting_approval": "step == \"awaiting_approval\"",
    "approved": "step == \"approved\""
  },
  "transitions": {
    "submit": {
      "from": "filling",
      "to": "awaiting_approval",
      "requires": [
        {"if": "complete", "message": "Answer every required item before submitting.", "name": "complete"}
      ]
    },
    "send_back": {"from": "awaiting_approval", "to": "filling"},
    "approve": {"from": "awaiting_approval", "to": "approved"}
  }
}
```

each adopted (a PUT of the flow with `"adopted": 1`). The app's role
templates name the flows by URN. Its Checklist admin may make every move of
both flows, on both types:

```json
{
  "http.GET": [
    "https://checklists.example/types/todo",
    "https://checklists.example/types/release-checklist"
  ],
  "http.POST": {
    "https://checklists.example/types/todo": {"condition": {"operator": "scrud_workflow", "policy": "urn:scrud:workflow:checklists:simple", "authorized_transitions": ["*"]}},
    "https://checklists.example/types/release-checklist": {"condition": {"operator": "scrud_workflow", "policy": "urn:scrud:workflow:checklists:review-and-approve", "authorized_transitions": ["*"]}}
  },
  "http.PUT": {
    "https://checklists.example/types/todo": {"condition": {"operator": "scrud_workflow", "policy": "urn:scrud:workflow:checklists:simple", "authorized_transitions": ["*"]}},
    "https://checklists.example/types/release-checklist": {"condition": {"operator": "scrud_workflow", "policy": "urn:scrud:workflow:checklists:review-and-approve", "authorized_transitions": ["*"]}}
  }
}
```

and its Filler may start a release checklist, edit it while filling and
submit it:

```json
{
  "http.GET": ["https://checklists.example/types/release-checklist"],
  "http.POST": {
    "https://checklists.example/types/release-checklist": {"condition": {"operator": "scrud_workflow", "policy": "urn:scrud:workflow:checklists:review-and-approve", "authorized_transitions": ["__INITIALIZE__"]}}
  },
  "http.PUT": {
    "https://checklists.example/types/release-checklist": {"condition": {"operator": "scrud_workflow", "policy": "urn:scrud:workflow:checklists:review-and-approve", "authorized_transitions": ["__SAME_STATE__", "submit"]}}
  }
}
```

Two organizations, `acme` and `globex`, each assign the Checklist admin role to
their administrator and the Filler role to their fillers, in their own context.
Acme's filler creates a release checklist in `acme` (`"step": "filling"`,
`"complete": false`). Submitting it (`"step": "awaiting_approval"`) as it is is
a 400, `workflow-requirement-unmet`, with "Answer every required item before
submitting." (the Filler may not read the flow, so their `unmet` entry has
`requirements` alone); once `complete` is `true` the same submit is made: the
write's decision records `submit` under Review & approve, revision 1, and their
moves offered `submit` (its `Move.policy` the flow's URN). They cannot approve
it (403), nor skip from `filling` to `approved` (400,
`workflow-transition-invalid`: no transition of the flow, and they may act from
`filling`); Acme's admin can approve it. Globex's admin may make every move on
Globex's checklists and to-do lists, and none on Acme's (their role is assigned
in `globex` only). A third organization whose roles name no flow is not
governed by either: its writers' plain grants decide alone. When the app adopts
revision 2 of Review & approve, every release checklist in `acme` and `globex`
must be in exactly one state of it; that one adoption changes the flow for both
organizations. Each flow's domain names only the type it governs: a domain of
the whole family would make Review & approve's adoption check the to-do lists
too (see "Adopting" above).

### Workflow actions

`SCRUD_WORKFLOW_ACTIONS` is a list (or tuple) of dotted paths to mappings of
type URI to `{"on_save": callable, "on_delete": callable, "on_transition":
{transition name: callable}}` (any key may be left out); a later mapping's
entry for a type replaces an earlier one's. An action runs when the write
of a resource of its type commits, never for a write that is rolled back. The
`scrud_post_save` and `scrud_post_delete` signals fire inside the write; a
receiver whose work leaves the database should wrap it in
`transaction.on_commit(..., using=using)`. Their `using` is the database the
write went to (the router's `db_for_write`), even for an instance read from a
replica.

The setting is keyed by type URI, so it cannot name a type created at
runtime (a family's), and its actions run at most once. For those, store an
action policy, whose rules are recorded in the write's transaction and sent
through the outbox at least once (see [Action policies](#action-policies)).

Actions and receivers are called as `action(sender, **kwargs)`, with the
keyword arguments Django gives a receiver: `signal` (the signal sent),
`instance`, `using`, `resource_type_uri` and `action` (`CREATE`, `UPDATE` or
`DELETE`); `scrud_post_save` adds `update_fields`, `decision`, `user`,
`prior_content`, `transition_data`, `transition_error` and `transitions`, and
`scrud_post_delete` adds `pk`, the deleted resource's primary key (the
`instance` is the deleted one, whose `pk` Django has set to `None`), and
`user`. Both add `api_label`, the label of the API version that carried the
write (`None` for an unversioned API or server code), for audit only (see
[Versioned APIs](#versioned-apis)).

`decision` is a `scrud_django.core.decisions.WorkflowDecision`, immutable
data about the write: `type_iri`, `stored_pk` (`None` for a create), `actor`,
`checked`, `prior` and `proposed` (snapshots of the stored and the proposed
content), `contexts_after` (the contexts the proposed content names) and
`contexts`, a tuple of `ContextDecision` (`context`, `policy`, `transition`
or `error`, `entering`, and `flows`, the write's transitions under the
writer's workflow flows there), one per context concerned, and `api_label`
(as the keyword argument). A context where no type-bound policy applies has
an entry only when the writer's flows record a transition there; its
`flows_only` is true and its `policy`, `transition` and `error` are `None`,
so a receiver or `on_save` action reading those of every entry skips it
(see [Workflow flows shared through roles](#workflow-flows-shared-through-roles)). Its views `transitions`,
`transition_data`, `transition_error` and `errors` are what the keyword
arguments of those names carry: they are taken from it. `checked` is `True`
when the decision is the one the workflow check authorized, sent as it was
made; it is `False` when it was computed for the save, because the save
skipped the check (the admin, `ResourceRegistration`, server code) or its
content was not the checked content. A receiver must not mutate the
snapshots in `prior` and `proposed`.

A checked API or UI write does not compute its transitions again: those
reported are the ones the check authorized, even if a policy changed between
the check and the save. A context the write leaves (the stored content is in
it, the new content is not) is reported, on every path (a checked write, a
save that skips the check, an app's own model), as the transition authorized
there under that context's policy: an ordinary transition from the stored
content (such as `submit` or `__SAME_STATE__`), with `TransitionData.leaving`
(and `ContextDecision.leaving`) true. `__LEAVE__` is no longer reported. A save
that skips the check and leaves a context whose stored content is in no state
there reports `None` for it, with the error, logged as for any invalid
unchecked save.

`transition_data` is a `scrud_django.workflow.TransitionData`
(`proposed_state`, `prior_state`, `transition` and the keyword-only
`leaving`; immutable) under the
workflow policy in effect in the first context the content names that has
one, or `None` when no policy applies or the write is invalid there;
`transition_error` is then the workflow error, and `None` otherwise. Its
`transition` is the policy's transition name, `__SAME_STATE__` for an update
that stays in its state, or `__INITIALIZE__` (no `prior_state`) for a create
and for an update that moves the resource into that context. A write is
invalid in a context when no transition leads from the stored state to the
new one (or a `restrict_update` forbids staying), when a create or move in
is in no initial state (`WorkflowInvalidInitialStateError`), or when the new
or stored content meets the conditions of more than one state
(`WorkflowAmbiguousStateError`). `transitions` is a read-only mapping
(`types.MappingProxyType`, shared by every receiver; copy it with `dict()`
to change it) of every context the stored resource or the new content is
in, where a policy applies, to the write's `TransitionData` there (`None`
if invalid there): a transition where the resource stays, `__INITIALIZE__`
where it enters, and where it leaves the transition authorized there from the
stored content, with `leaving` true. `TransitionData` refuses (`ValueError`)
fields that do not fit the kind of transition: `__INITIALIZE__` has no
`prior_state`, has a `proposed_state` and is never `leaving`; `__SAME_STATE__`
has equal `prior_state` and `proposed_state`; a policy's transition has both
states; any other name starting with `__` is reserved and refused. `__LEAVE__`
is retired and never reported, but still constructs with no `proposed_state`.
A save of an instance whose row is not on
the database written to (a copy with `save(using=...)`) is reported as a
create.

`__OVERRIDE__` (`scrud_django.workflow.OVERRIDE`) is a superuser's write in
a context whose policy would refuse it (see "Workflow policies"). Its
`TransitionData` takes any states: `proposed_state` is the one state the new
content is in there and `prior_state` the one state the stored content is in
(`None` for a create or a move in), each `None` when the content is in no
state or in several; it is `leaving` where the write leaves the context.
The `ContextDecision` of such a context has `override` true and holds the
workflow error the policy raised, which the write overrode, in `overridden`
(set exactly when the transition is `__OVERRIDE__`; `None` otherwise);
`WorkflowDecision.overrides` lists the contexts overridden, in the
decision's order. When the save applies a checked decision with overrides
(`Resource.save()`, an app's own model's `ModelWorkflow.save_checked`), each
overridden context is logged as a WARNING on the `scrud_django.workflow`
logger, before `scrud_post_save` is sent: one record per context, naming the
saved resource (its pk), the type URI, the context, the policy, and the
overridden error's message, prior and proposed states and, for content in
several states, the states it meets (`matching_states`).

Only API writes are checked against the workflow, so only a save that skipped
the check (the admin, `ResourceRegistration`, server code) can be invalid: it
is saved anyway, reported as above, and each context where it is invalid is
logged as a WARNING on the `scrud_django.workflow` logger (before
`scrud_post_save` is sent, so a receiver that raises cannot suppress it),
naming the resource's pk, its type URI, the context, the policy and the
error (with the states the content meets, when it meets several). Such a
save still reads the policy of every context it concerns, and fails
(`ImproperlyConfigured`) where one has several stored policies or an invalid
one, as an API write does.

`user` is the user the write was made for: the request's authenticated user
(`None` for an anonymous request), or, for a save or delete that no request
made (the admin, `ResourceRegistration`, server code), the user that
`scrud_django.core.signals.acting_as(user)` names around it, else `None`.
The saves made inside an API or UI write, by its receivers and by the type's
`after_write` and `after_destroy` hooks (or by the receivers of a
`ModelWorkflow` write), are made for the request's user too, and so are
those its workflow actions make on commit: an action runs inside `acting_as`
for the actor named when the write was made, whenever the transaction
commits.
`acting_as` is a context manager that is reset however its block ends and
holds for the thread or task that runs it:

```python
from scrud_django.core.signals import acting_as

with acting_as(request.user):
    resource.save()  # scrud_post_save's `user` is request.user
```

`prior_content` (`scrud_post_save` only) is a snapshot of the content stored
before the write: `None` for a create, and for stored content that is JSON
`null`. A receiver must not mutate it.

`on_transition` maps the name of a transition to an action:
`SCRUD_WORKFLOW_ACTIONS[type_uri]["on_transition"] = {"submit": fn, ...}`.
Each distinct transition name the write's `decision` took, in any context,
runs its action once, when the write commits and after the type's `on_save`,
in the order the names first appear in the decision's contexts. It is called
as `action(sender, **kwargs)` with the signal's keyword arguments and two
more: `transition`, the name, and `contexts`, a tuple of the contexts where
that transition was taken. The reserved names `__INITIALIZE__`,
`__SAME_STATE__` and `__OVERRIDE__` may be keys. A transition a write leaves a
context by fires like any other (`decision.get(context).leaving` is true
there). Actions are keyed by name, looked up in whichever policy decided
the write: when an edit of a legacy policy, or the adoption of a revision
(see "Policy revisions and adoption"), renames or drops a transition, its
action stops firing for it in that context, and one keyed by the new name
fires instead. A `scrud_post_save` sent without a `decision` (third-party code)
runs no `on_transition` action. As for the other actions, one that raises is
logged (as `on_transition[<name>]`) and never fails the write.

Actions are delivered:

- **At most once.** An action waits in the connection's in-memory list of
  `on_commit` callbacks: a crash between the COMMIT and the call loses it,
  and nothing retries it. One that raises is logged (below) and dropped.
- **Synchronously**, in the thread that wrote, after the commit: in a
  request, before the response, so a slow action (SMTP, an HTTP call) adds
  to the request's latency. Outside a transaction an action runs at once.
- **In write order**, per database connection.
- **With the live `instance`**: changes made to it after the write, in the
  same transaction, are visible. Rely on `transition_data`, or snapshot
  what you need in a `scrud_post_save` receiver.

The signals are sent by `Resource.save()` and `delete()` (the API,
`ResourceRegistration`, the admin's change and delete pages) and, for each
resource it deletes, by a `Resource.objects` queryset's `delete()` (bulk
deletes, the admin's "delete selected"). `QuerySet.update()`,
`bulk_create()` and `bulk_update()` send none. Nor does a raw save:
`loaddata` and a django-reversion revert (`Version.revert()`) call
`save_base(raw=True)`, and as in Django, loading data runs no side effects.
To act on a revert, connect a receiver to Django's `post_save` for
`Resource`, which they send with `raw=True` (`loaddata` too).

A setting that is not a list or tuple of paths to mappings stops the process
at startup (`ImproperlyConfigured`). `manage.py check` reports a type's
entry that is not a mapping (`scrud_django.E007`), a key other than
`on_save`, `on_delete` and `on_transition` (`E008`), a value that is neither
callable nor `None` (`E009`) and an `on_transition` entry, other than
`None`, that is not a mapping of transition name (a string; of the names
starting with `__`, only `__INITIALIZE__`, `__SAME_STATE__` and
`__OVERRIDE__`) to a callable or `None` (`E012`); `check --database <alias>`
warns about a type URI that is not a registered resource type (`W006`). At
write time such an entry runs nothing
and never fails the write. Neither does an action that raises: it is logged,
with its traceback, on the `scrud_django.workflow_actions` logger, naming
the action, the type URI, `on_save`, `on_delete` or `on_transition[<name>]`
and the resource's pk.

The signals and the actions' runner live in `scrud_django.core.signals`
(`scrud_django.scrud_signals` remains an alias of it). The actions are run by
a `scrud_django.core.signals.ScrudSignalProcessor`, which reads the setting
again when it changes (`override_settings` in tests). One processor receives the signals at a time (a fixed
`dispatch_uid`, held strongly): building another one, such as an instance
of a subclass in the `ready()` of an app listed after `scrud_django`,
replaces the default one instead of running each action twice.

#### The transactional outbox

An event that must not be lost belongs in a transactional outbox, which is an
opt-in app: it stores each write of the types you list in a table, in the
write's own transaction, so that the event commits or rolls back with the
write, and a worker delivers it later, at least once. Add the app and migrate:

```python
# settings.py
INSTALLED_APPS = [
    ...,
    "scrud_django",
    "scrud_django.outbox",
]

SCRUD_OUTBOX = {
    "TYPES": ["myapp://Article", "https://example.com/types/order"],  # or "__all__"
    "DELIVER": "myapp.outbox.deliver",
}
```

`TYPES` lists the type URIs (own models' IRIs too) whose writes are
recorded, or is `"__all__"`; unset or empty records no events (`W010`;
[action policies](#action-policies) run regardless), and a
malformed value (`SCRUD_OUTBOX` not a mapping, or `TYPES` neither `"__all__"`
nor a list or tuple of strings) is `E013` and records nothing. `DELIVER` is
the dotted path of `deliver(event)`, which `manage.py scrud_outbox_send` calls.

Each `scrud_post_save` and `scrud_post_delete` of a listed type stores one
`scrud_django.outbox.models.OutboxEvent`: `type_uri`, `resource_pk` (text),
`action` (`CREATE`, `UPDATE` or `DELETE`), `checked` (the decision's; `None`
for a delete or a save sent without a decision), `transitions` (a list, in
the decision's order, of `{"context", "transition", "prior_state",
"proposed_state", "leaving", "error"}`, one per context a type-bound policy
decided in), `flow_transitions` (the writer's workflow flow transitions,
`{"context", "workflow", "revision", "transition", "prior_state",
"proposed_state", "leaving"}`; the migration
`scrud_django_outbox.0004_outboxevent_flow_transitions` adds it), `user_id` (the actor's pk as text, or
`None`), `content` (the content written, from the decision's proposed state;
`None` for an own model's delete), `prior_content` (the stored content before
the write; `None` for a create or a delete), `api_label` (the API version
that carried the write, `None` for an unversioned API or server code: the
migration `scrud_django_outbox.0002_outboxevent_api_label` adds it, so run
`migrate` when upgrading), `created_at` and `sent_at`.
`content` and `prior_content` are stored with Django's `DjangoJSONEncoder`, so
dates, times, decimals and UUIDs in an own model's state are recorded as
strings. An own model's `CREATE` event stores the state the workflow check
checked, taken before the save: its primary key is `null` in `content`, so
read the object's pk from `resource_pk`.

Deliver the events with `manage.py scrud_outbox_send [--batch N]` (default
100; run it again, from cron or a loop, to send more; it sends action
policies' runs first, see [Action policies](#action-policies)) or
`scrud_django.outbox.send_events(deliver, batch=100)`, which returns the
number sent:

```python
# myapp/outbox.py
def deliver(event):
    publish(event.type_uri, event.resource_pk, key=f"outbox-{event.pk}", ...)
```

Delivery is at least once. `deliver(event)` must be idempotent (key on the
event's `pk`): a batch is one transaction, and when `deliver` raises, the
exception propagates and the whole batch rolls back, so none of it, those
delivered before the failure included, is marked sent and all are delivered
again. An event `deliver` always refuses therefore stops those after it until
it is fixed or removed. `deliver` runs while the batch's rows are locked
(`select_for_update(skip_locked=True)` where the database supports it; SQLite
locks nothing, so run one sender there), so keep it quick. Sent events are
never pruned: delete old ones yourself, for example
`OutboxEvent.objects.filter(sent_at__lt=cutoff).delete()`.

`send_events` reads only `router.db_for_write(OutboxEvent)`, and each event is
written where its write went: route `OutboxEvent`'s writes to the alias scrud's
models are written to, so that the sender does not read a replica.

The event commits with the write only when the write runs in a transaction,
as those of every scrud front end, of `ResourceRegistration` and of
`ModelWorkflow` do. Server code that saves or deletes in autocommit has
committed by the time the event is stored, so wrap the save or delete in
`transaction.atomic(using=...)` to have them commit or fail together (follow-up
`outbox-autocommit-saves` in `docs/follow-ups.md`).

#### Action policies

`SCRUD_WORKFLOW_ACTIONS` and `SCRUD_OUTBOX["TYPES"]` are settings keyed by
type URI, so they cannot name a type created at runtime (a family's, see
[Types defined through the API](#types-defined-through-the-api)), and a
workflow action runs at most once. An action policy is the stored
alternative: an `ActionPolicy` resource (type
`http://api.openteams.com/json-ld/ActionPolicy`, slug `action-policies`)
for one type in one context, whose rules act (send an email) when a write of
an instance of that type in that context enters a state or takes a
transition. It takes effect with no restart and no settings change, for any
registered type, a family's included. A rule a write triggers is recorded in
the write's transaction and sent later by the outbox's sender, at least once
per recipient. The type exists only where the outbox app is installed (see
[The transactional outbox](#the-transactional-outbox); `TYPES` need not list
anything): every ninja `api()` then serves it, unless
`api(..., action_policies=False)` (which `based_on` carries), and so does
`scrud_django.drf.urls`. `SCRUD_WORKFLOW_ACTIONS`, `TYPES` and `DELIVER`
work as before beside it.

A checklist app that keeps each state's assignee in the instance's content
(`"assignees": {"<state>": "<user IRI>", "*": "<user IRI>"}`) emails the
assignee of each state a checklist enters, unless they made the write:

```json
{
  "rbac_context": "acme",
  "resource_type": "https://checklists.example/types/acme/mr-checklist",
  "name": "notify assignees",
  "rules": [
    {
      "on": {"enter": "*"},
      "to": "[trigger.state in content.assignees ? content.assignees[trigger.state] : content.assignees['*']].filter(r, r != trigger.actor)",
      "only_if_may_act": true,
      "kind": "email",
      "config": {
        "subject": "{{ resource.title }} is waiting for you",
        "body": "It is now in {{ trigger.state }}: {{ href }}"
      }
    }
  ]
}
```

When a filler submits a checklist titled "Q4 release" into `awaiting`, its
assignee there gets "Q4 release is waiting for you", with the body "It is
now in awaiting: https://example.com/api/acme-mr-checklist/41/" (the link
under `SCRUD_OUTBOX["BASE_URL"]`); the filler's own create, entering
`filling`, emails nobody when they are its assignee.

- `rbac_context`: the one context the policy applies in, a string; absent
  is the default context, `""`. A list is refused.
- `resource_type`: the IRI of a registered resource type (declared in code
  or stored), not an app's own model (`govern`). It cannot change once
  stored (a PUT that changes it is refused): runs already recorded name it.
- `name`: optional, a non-empty string, for people.
- `rules`: a non-empty list. Each rule has these keys, and no other (a
  misspelt key, such as `only_if_may_acts`, is refused rather than
  ignored):
  - `on`: exactly one of `{"transition": "<name>"}` (a transition's name;
    of the reserved names, `__INITIALIZE__`, `__SAME_STATE__` and
    `__OVERRIDE__`; not `"*"`), `{"enter": "<state>"}`, or `{"enter": "*"}`
    (any state entered). Names are not checked against the type's workflow policy:
    which flow applies is the context's choice, and changes by adoption. A
    rule naming a state no policy has never fires.
  - `to`: a CEL expression giving the recipients, over two variables:
    `content`, the instance's content when the run is sent, and `trigger`
    (below). It is compiled when the policy is written, without type
    checking, as state conditions are. A string is one user IRI and a list
    of strings several (duplicates collapse); anything else (`null`, a
    number, a list holding a non-string) or an evaluation error (a missing
    key, `in` on a null) gives no recipient and is logged at WARNING, naming
    the run. (CEL reports an evaluation error as its result; an exception
    raised while evaluating is a failed attempt instead.) The example's `filter` leaves out the writer; its fallback to
    `"*"` errors, and so names nobody, where the content has neither key.
  - `only_if_may_act`: optional, default `false`: send only to a recipient
    who may make a move out of the state (sending, step 5).
  - `kind`: the name of an action kind in `SCRUD_OUTBOX["ACTION_KINDS"]`
    (`email` by default).
  - `config`: the kind's configuration, which the kind validates.

A policy that breaks one of these is refused, naming the field, on ninja
and DRF alike:

```json
{
  "type": "https://api.openteams.com/http-problem/action-policy-invalid",
  "title": "Invalid action policy",
  "detail": "rules[0].kind: 'sms' is not a configured action kind.",
  "status": 400
}
```

Several policies may cover one type in one context: their actions add up.
A policy has no revisions and no adoption: an edit, or a delete, takes
effect for writes committed after it, and a run already recorded keeps the
rule as it was (`ActionRun.rule` is a copy). Nothing on a type or an
instance names its action policy.

**Triggers.** A rule is matched against the write's workflow decision (the
`decision` of `scrud_post_save`, see [Workflow actions](#workflow-actions))
in the policy's context, under the policy or revision that decided the
write, so an adoption that renames a transition or a state changes which
rules fire, as it does for `on_transition`:

- `{"transition": name}` fires when the write takes that transition in the
  context, the transition a write leaves the context by included.
- A write **enters** its transition's `proposed_state` in a context when it
  does not leave the context and either enters it (a create, a move in) or
  changes state there (`prior_state != proposed_state`); an `__OVERRIDE__`
  enters its `proposed_state` when it has one. `__SAME_STATE__` and a
  write leaving the context enter nothing, and a context where an unchecked
  save was invalid (no transition) triggers nothing. `{"enter": "*"}` fires once for each state entered and
  `{"enter": "x"}` when `x` is one of them (one state per context today,
  several once states may overlap, #40).
- **No workflow, no triggers.** A decision has an entry only for a context
  where a workflow policy applies, or where the writer's workflow flows
  record a transition, so in a context with neither (no stored policy, no
  settings default, a revisioned policy adopting nothing with no default,
  and no flow of the writer's) an action policy never fires, not even on
  `__INITIALIZE__` (`scrud_django.W018` warns of it). Rules fire for a
  flow's transitions and states as for the type-bound policy's, once per
  source (see
  [Workflow flows shared through roles](#workflow-flows-shared-through-roles)). A save sent without a decision, every
  delete, and an app's own model's write trigger nothing.
- Checked and unchecked saves (the API, the UI, `ResourceRegistration`, the
  admin, server code) trigger alike.

`trigger`, the CEL variable (and the `trigger` a kind receives), is
`{"context", "state", "transition", "prior_state", "leaving", "actor"}`,
and, for a run from a workflow flow, `workflow` (the flow's URN) and
`revision` (test `has(trigger.workflow)` before reading them):
`state` is the state entered (for a transition rule, the one its write
entered there, `null` when none or several), `transition` the transition taken in
that context, `leaving` whether the write left the context, and `actor` the
IRI of the user who made the write (scoped-rbac's `USER_IRI` hook, asked in
the write; `null` for none, or when the hook fails, logged at WARNING).
scrud never leaves the actor out by itself: a policy that should not email
the writer says so in `to` (`... != trigger.actor`, or a list `filter` as
above).

**Recording.** A receiver of `scrud_post_save`, connected by the outbox
app, looks up the stored action policies of the written type in the
decision's contexts and stores one `scrud_django.outbox.models.ActionRun`
per rule and trigger, on the write's database, in the write's transaction:
a write rolled back records nothing, and one committed has its runs (the
caveat of a bare save in autocommit is the outbox's, above). It reads
nothing for an own model's write, a save without a decision, or a write
whose decision has no context (a type no workflow policy applies to, where
no rule can fire); for a `Resource` write decided in a context (a type
under a workflow) it queries the policies, whether or not any exist
(`docs/follow-ups.md`, `action-policy-lookup-cost`). A stored rule that is
malformed (stored past the API) is skipped, logged at WARNING, and never
fails the write; a key a rule does not have (stored before it was refused)
is copied with the rule and ignored, the rule recorded. A database error
reading the policies or writing a run propagates, so the write rolls back.
A run holds `type_uri`, `resource_pk`, `context`,
`policy_pk`, `rule`, `trigger`, `user_id` (the actor's pk as text),
`api_label` (for audit only, as an event's), `status` (`pending`,
`sending`, `done`, `skipped` or `failed`), `attempts`, `last_error`,
`reason`, `created_at` and `finished_at`. `TYPES` is not consulted: runs are
recorded for any type with an action policy. Run `migrate` for the outbox
app's migration `0003_actionrun_actiondelivery`.

**Sending.** `manage.py scrud_outbox_send` sends due action runs, then
events, or `scrud_django.outbox.send_actions(batch=100)` sends runs alone
and returns how many it finished (done, skipped or failed). It reads and
writes `router.db_for_write(ActionRun)`, oldest run first. A short
transaction claims up to `batch` runs, those `pending` and those `sending`
whose lease expired (a crashed sender's), locked with `select_for_update`
(`skip_locked` where the database supports it; SQLite locks nothing, so run
one sender there), sets each `sending` with a lease of
`SCRUD_OUTBOX["ACTION_LEASE"]` seconds (each update asks again that the run
may be claimed), and commits. A run whose lease expired with its `attempts`
already at `SCRUD_OUTBOX["ACTION_MAX_ATTEMPTS"]` (its sender crashed or
hung on its last attempt) is `failed` there instead, logged at ERROR, and
not sent. Each claimed run is then worked on its own, outside that
transaction, as the run's actor (`acting_as`). Its work starts by renewing
its lease and counting the attempt (`attempts` one more), so a run claimed
by a sender that stopped before reaching it keeps its attempts; every
change of its status checks that the lease is still this sender's, and a
finished run keeps no claim:

1. The instance is read again: gone, the run is `skipped` (`reason`
   `"deleted"`).
2. For a state rule, the instance must still be in the run's context
   (`"context left"`) and still in the state entered there, under the
   workflow policy in effect there now, adopted revision included (`"state
   left"`; content in several states counts when the state is one of
   them); no policy in effect there now is `"no workflow"`. A transition
   rule is not checked: the transition happened.
3. `to` is evaluated over the content now and the run's `trigger`. Each
   IRI becomes a user through scoped-rbac's `USER_FROM_IRI` hook; an IRI
   naming no user, and an inactive user, is dropped. Each recipient is
   decided on its own (this step to step 5): one whose deciding raises (the
   hook failing for their IRI) is logged at WARNING and is that recipient's
   failure (step 7), the others still decided and delivered; a
   configuration error (`ImproperlyConfigured`) fails the whole attempt.
4. A recipient who may not GET the instance (its detail route's
   requirement, the grants and the type's hooks, in the API version below;
   a type whose `methods` leave out GET serves nobody) is dropped. A kept
   one is given the instance as their GET returns it: the type's
   `read_view` for them, else the content stored. **An email shows the
   instance only to someone who may read it, and only as they read it.**
5. With `only_if_may_act`, a recipient is kept only when, on their own
   grants (`may_act_on(..., grants_only=True)`, as `my-work` asks, so a
   superuser is notified exactly when `my-work` lists the item for them),
   a move out of the state entered (for a transition rule, out of a state
   the instance is in there now) is answered yes or depends, under the
   policy the run came from (a flow's run counts only that flow's exits,
   `Move.policy`; a type-bound run only type-bound ones). A move names
   no context, so an exit from a state of the same name under another
   context's policy counts too (`docs/follow-ups.md`,
   `action-shared-state-names`).
6. Each remaining recipient is delivered in a transaction of its own: an
   `ActionDelivery` row (unique per run and user) is inserted, the kind is
   called, and the row commits. A recipient whose row exists already is not
   sent to again (an insert refused when no row is there is that
   recipient's failure); a kind that raises rolls back that recipient's row
   only.
7. Every recipient delivered or dropped: `done` (when nobody was sent to,
   one WARNING names the run). A kind that raised, a recipient whose
   deciding raised, a kind name `ACTION_KINDS` lacks, or a lookup that
   failed (two policies for a
   type in a context, a hook failing for want of `BASE_URL`) is a failed
   attempt: the run is `pending` again with `last_error` (its work
   counted the attempt), and `failed` once `attempts` reaches
   `SCRUD_OUTBOX["ACTION_MAX_ATTEMPTS"]`. A failing run never holds up the
   others.

Recipients are decided again on every attempt, from the instance as it is
then: a reassignment between the write and the send emails the new
assignee, and a state entered and left before the send emails nobody. Each
run is sent on its own, so a write whose runs name one user several times
(two policies, two matching rules) emails them several times
(`docs/follow-ups.md`, `action-notification-digest`).
Delivery is **at least once per recipient**: a crash after the kind sent
and before its delivery row committed sends to that recipient again, and
nothing else does. Dropped recipients and recipients without an address are
logged at INFO, failed attempts and a run done having sent to nobody at
WARNING, and a run that failed for good at ERROR, all on the `scrud_django.workflow_actions` logger. Runs are never
pruned: delete old ones yourself (their deliveries go with them).

The sender serves one API version, `SCRUD_OUTBOX["API_VERSION"]` (unset:
the unversioned API), as the UI binds to `SCRUD_UI["API_VERSION"]`: the GET
of step 4 and the link a kind is given are both of that API, so a recipient
is sent a link they may GET by the rules of the API it is on. The version
that carried the write decides nothing (its `api_label` is for audit), and a
label naming no version routed fails every run (`scrud_django.E023`) rather
than falling back to another API. No live request exists when the sender
runs, so it builds one from `SCRUD_OUTBOX["BASE_URL"]` (an absolute http(s)
URL, such as `"https://example.com"`), its scheme and host taken as they
are, without consulting `ALLOWED_HOSTS`; the `USER_IRI` and `USER_FROM_IRI`
hooks, `may_act`, and the link read it. Without `BASE_URL`, `href` is
`None` and a hook that needs a host fails the run (`scrud_django.W019`
warns). `href` is also `None` when that API has no detail route for the
type.

**Kinds.** `SCRUD_OUTBOX["ACTION_KINDS"]` maps a kind's name to the dotted
path of a class, instantiated with no arguments; the default is
`{"email": "scrud_django.outbox.kinds.EmailKind"}`, and a setting replaces
it (list `email` too to keep it). A kind has `validate(config)`, returning a
list of the reasons `config` is invalid (empty when valid), called when a
policy is written, and `deliver(action)`, which sends to one recipient and
raises when it fails (raise `scrud_django.outbox.kinds.NoAddress` to drop a
recipient with nothing to send to). `action` (a
`scrud_django.outbox.kinds.Action`) carries `recipient` (the user),
`recipient_iri`, `resource` (the content as the recipient GETs it: the
type's `read_view` for them, else the content now), `href`, `type_uri`,
`resource_pk`, `trigger`, `config` and `run` (the `ActionRun`); `resource`
and `trigger` are copies of the recipient's own.

The **email kind**'s `config` is exactly `subject` and `body`, two Django
templates, compiled when the policy is written (a syntax error is refused,
as is any other key, and `{% debug %}`, `{% include %}` or `{% extends %}`
anywhere in either). Their engine lacks the built-ins whose output an
argument alone makes unbounded, the tag `{% lorem %}` and the filters
`ljust`, `rjust`, `center`, `stringformat` and `floatformat` (refused
likewise), and loads no library (`{% load %}` finds none). They are rendered with an engine that has no loaders
and autoescaping off (plain text), with plain data only: `resource` (the
content as the recipient GETs it), `href`,
`trigger`, `type_uri` and `recipient` (`{"iri", "name"}`, the name the
user's `get_full_name()` where the model has one, else their username); the subject is collapsed to
one line. A policy names neither recipient addresses nor the sender: the
mail goes to the user's address, the field their model's `EMAIL_FIELD`
names (`email` by default; a user without one is dropped) from
`DEFAULT_FROM_EMAIL`, through `django.core.mail.send_mail`, so
`EMAIL_BACKEND` decides how (the console backend in development). Set
Django's `EMAIL_TIMEOUT` (seconds) for the sender, well under
`ACTION_LEASE`: without it an SMTP server that stops answering holds a run
until its lease expires, and that attempt then counts as failed.

**Settings.** `SCRUD_OUTBOX` takes, beside `TYPES` and `DELIVER`:

| Key | Default | Meaning |
|---|---|---|
| `BASE_URL` | unset | The absolute http(s) URL the sender's request (links, hooks) is built from. |
| `API_VERSION` | unset (the unversioned API) | The API version label the sender's GET checks and links use. |
| `ACTION_KINDS` | `{"email": "scrud_django.outbox.kinds.EmailKind"}` | Kind name to the dotted path of its class. |
| `ACTION_MAX_ATTEMPTS` | `5` | Attempts before a run is `failed`. |
| `ACTION_LEASE` | `300` | Seconds a claimed run is held, renewed when its work starts. |

**The command.** `manage.py scrud_outbox_send [--batch N] [--actions-only |
--events-only]` sends up to `N` action runs and then up to `N` events (so a
failing event never holds up an email), printing how many of each it sent;
`--actions-only` (for a project with its own `send_events` worker) and
`--events-only` send one of them. Events are sent whenever `DELIVER` is
set, as before action policies (events stored while `TYPES` named
something still drain once it names nothing), and whenever `TYPES` records
something or `--events-only` is given: a missing or unimportable `DELIVER`
then stops the command before anything is sent. With no `TYPES`, no
`DELIVER` and no `--events-only` it sends action runs alone.

**Checks.** `scrud_django.E022`, an Error: `ACTION_KINDS` (not a mapping of
names to dotted paths), `ACTION_MAX_ATTEMPTS` or `ACTION_LEASE` (not a
positive integer) or `BASE_URL` (not an absolute http(s) URL) is malformed,
one Error each. `scrud_django.E023`, an Error (tagged `urls`):
`API_VERSION` is not a string, or names no API version routed. Database
checks (`manage.py check --database <alias>`), Warnings, each naming the
policy by pk: `scrud_django.W016`, a rule names a kind `ACTION_KINDS` lacks
(its runs fail); `W017`, the policy's `resource_type` is not registered on
that database (it never applies); `W018`, no workflow policy is in effect
for the type in the policy's context and no role assigned there (or in
`"*"`), nor a settings default, names a workflow flow covering it (its
rules never fire; asked of the database writes go to, `router.db_for_write(Resource)`, only, and not said
where the workflow policy lookup is broken, which `E005` and `E021`
report); and `W019`, action policies are stored and `BASE_URL` is not set
(one per database). A database error is `W007`. `W010` says that no write
*events* are recorded while `TYPES` is unset or empty: action policies run
regardless.

Writing an `ActionPolicy` is authorized by grants on the `ActionPolicy`
type in the policy's `rbac_context` alone, as for any resource: no right on
the governed type is needed. Whoever may POST or PUT one in a context makes
the server send email, with a subject and body of their choosing, to any
user its `to` names who may GET the instance, and whoever may DELETE one
silences it.
Treat `http.POST`, `http.PUT` and `http.DELETE` on
`http://api.openteams.com/json-ld/ActionPolicy` as administrative grants. A
`WorkflowPolicy` over `ActionPolicy` works as for any type. The writer of a
`to` expression need not be able to read what it reads: the email goes only
to recipients who may GET the instance, so it reveals nothing to anyone
else.

### Migrating to 0.17.0: the switch to django-ninja

`include("scrud_django.urls")` serves the ninja API from 0.17.0 (see
[The API (django-ninja)](#the-api-django-ninja)): the same routes, answering
as the DRF ones did, from `scrud_django.ninja.api(types=[])` in the URL
namespace `scrud`, and scoped-rbac's semantic documents at `semantic/`.
What to do:

* **To stay on DRF,** install `scrud-django[drf]` and include
  `scrud_django.drf.urls` where you included `scrud_django.urls` (with
  `hsr_urls()`, as before; see [Staying on DRF](#staying-on-drf)). Nothing
  else changes for your DRF routes. A project that registers its own types
  with `registration.resource_types(...)` beside `include("scrud_django.urls")`
  is on DRF: switch that include, or move the types to
  `api(types=[registration.json_resource_type_spec(...)])`. Left as it was,
  every request of those types fails (500: their links reverse the DRF
  routes of the built-in types, `json-schema-detail` and `json-ld-detail`,
  which only `scrud_django.drf.urls` has), and `manage.py check` reports it
  (`scrud_django.E011`).
* **Old import paths** of the DRF adapter (`scrud_django.views`,
  `scrud_django.exceptions.scrud_exception_handler`, ...) keep working for
  this release with a `DeprecationWarning`: see
  [Migrating to 0.17.0: the DRF adapter](#migrating-to-0170-the-drf-adapter).
* **Leaving DRF without the `drf` extra,** remove what needs it, or a clean
  install fails at startup (`ModuleNotFoundError`): `rest_framework`,
  `rest_framework.authtoken` and `django_filters` from `INSTALLED_APPS`, the
  `REST_FRAMEWORK` setting, and the `include(hsr_urls())` of
  `scrudful.rest_framework` (the ninja API serves its own HTTP Schema
  Resources). Keep `SCRUDFUL["BASE_URL"]`: the ninja API's HTTP Schema
  Resources need it (`scrud_django.W009`).
* **`REST_FRAMEWORK` settings no longer apply to `/api/`.** Of them, the
  ninja API reads `URL_FORMAT_OVERRIDE` (the `?format=` parameter) and,
  with DRF installed, `NON_FIELD_ERRORS_KEY` (the key of the 400 a body
  that is not a JSON object gets with `UNIFORM_ERRORS` off, as DRF's
  serializer answers it). `DEFAULT_VERSIONING_CLASS` stops applying: links
  built through `scrud_django.reverse` follow `request.versioning_scheme`,
  which only DRF's views set. Those that change what scrud's DRF routes
  did:
  * `DEFAULT_AUTHENTICATION_CLASSES`: on ninja the session's user is the
    user, and a Basic or token client is anonymous; a token-only API now
    accepts a session cookie. To keep those clients as they are, set
    `SCOPED_RBAC = {..., "NINJA_USER": "scrud_django.drf.auth.drf_user"}`
    (DRF installed), which runs your DRF authenticators on each ninja
    request. While a scrud ninja API is routed, `manage.py check` warns
    (`scrud_django.W008`) about authentication classes other than DRF's
    default pair (session, Basic) unless `NINJA_USER` is set.
  * `DEFAULT_THROTTLE_CLASSES` and `DEFAULT_THROTTLE_RATES`: the ninja API is
    **not rate limited** unless you say so; `manage.py check` warns
    (`scrud_django.W008`) while a scrud ninja API is routed and
    `DEFAULT_THROTTLE_CLASSES` is set. Stay on DRF,
    or build your own `api()` (in place of `scrud_django.urls`) with
    ninja's throttles, which `api()` passes to `NinjaAPI`:
    `api(types=[...], throttle=[UserRateThrottle("100/min")])`
    (`ninja.throttling`; a 429 once the rate is spent), then silence
    `scrud_django.W008` (`SILENCED_SYSTEM_CHECKS`) if you keep the setting
    for DRF routes of your own. `UserRateThrottle`
    keys a request by Django's `request.user` (else the client's
    address); ninja's `AnonRateThrottle` and `AuthRateThrottle` key by
    `request.auth`, which scrud's routes never set, so they treat every
    request as anonymous.
  * `DEFAULT_RENDERER_CLASSES`: ninja negotiates among DRF's default
    renderers' media types whatever the setting says (follow-up
    `ninja-renderer-settings`), and never answers `text/html`: DRF's
    browsable API is gone from `/api/`, which answers JSON whatever `Accept`
    asks. A project that changed the renderers stays on DRF.
  * `EXCEPTION_HANDLER`: the ninja API answers errors as scrud's handler
    does (problem details); a handler of your own wrapping it is not run.
    Stay on DRF to keep it.

  * `DEFAULT_PERMISSION_CLASSES`: scrud's DRF routes set `IsAuthorized`
    themselves, and scoped-rbac's DRF role routes took the setting (the
    `IsAuthorized` above); on ninja every route asks the grants itself, as
    `IsAuthorized` does. A stricter permission of your own on the role
    routes is not run on ninja: stay on DRF to keep it.

  `DEFAULT_PARSER_CLASSES`, `DEFAULT_PAGINATION_CLASS` and `PAGE_SIZE`
  change nothing: scrud's and scoped-rbac's DRF routes set their own JSON
  parser and paginators (100 a page by default, `?page_size=` up to 1000),
  which the ninja API follows.
* **One API per namespace.** An app that builds its own `api()` includes it
  **instead of** `scrud_django.urls`, not beside it: Django reverses the
  namespace `scrud` within its first include only, so the other API's
  requests fail (500), and `manage.py check` reports it
  (`scrud_django.E010`). Give a second API its own `urls_namespace`.
  Code that reverses scrud's route names on ninja qualifies them with the
  namespace (`reverse("scrud:services")`, `"scrud:<slug>-list"`); on DRF
  they are unqualified, as before.
* **A branch's JSON,** which a published branch's prefix answered before
  0.17.0, is the studio's `/api/ui-branch-items/<branch>/` (with
  `scrud_django.ui.studio` installed); the prefix serves the UI's pages only.

### Migrating to 0.17.0: the UI app

The UI is now its own Django app, served at the site root, and `/api/` serves
JSON only. If you use `scrud_django.ui`:

```python
# urls.py (the root URLconf)
urlpatterns = [
    path("api/", include("scrud_django.urls")),
    ...,  # your own URLs
    path("", include("scrud_django.ui.urls")),  # last, no namespace argument
]
```

Add that last line, **last** (it claims only the slugs of the types it serves,
so it does not swallow your other URLs), and delete your own
`path("studio/", include("scrud_django.ui.studio.urls"))`: the UI's URLconf
includes the studio at `studio/` (namespace `scrud-studio`) itself. The pages'
route names are `scrud_ui:list` (`slug`) and `scrud_ui:detail` (`slug`, `pk`).
What changes:

* **HTML is no longer served under `/api/`.** `/api/<slug>/` answers JSON for
  every `Accept` (DRF's browsable API still answers a browser's `Accept` on a
  DRF route; ninja answers JSON). A resource's page is at `/<slug>/<pk>/`.
  Links, bookmarks and `hx-get`s that expected HTML at `/api/...` need the UI
  path (`/todo-lists/7/`).
* **htmx writes go to the UI's URLs** and answer HTML (the re-rendered frame,
  the refused-PUT form, the 412 and 409 reload).
* **Prefixes are UI only.** A published branch's prefix serves the UI's pages;
  there is no JSON under it. JSON is at `/api/`, where `Scrud-UI-Branch` or
  `ui-branch` selects a branch within `main`'s tree only; every item a branch
  shows is the studio's `/api/ui-branch-items/<branch>/`.
* **A branch cannot be published at the UI's base `/`** (a 400; the system check
  `scrud_django_ui.W001` warns about a stored one). `/` is always `main`'s UI,
  so a site that used a restricted branch at `/` as a gate for the whole site
  loses that gate.
* **Pages and the studio authenticate with Django's session user only.** DRF's
  Basic and Token authentication no longer apply to them (they still apply to
  `/api/`). CSRF is enforced on their writes even without `CsrfViewMiddleware`,
  an anonymous tokenless POST gets Django's CSRF 403, and `OPTIONS` on a page or
  a studio endpoint is a 405 with `Allow`. A page sends no `Link` header, and
  the JSON body of a page's write is subject to `DATA_UPLOAD_MAX_MEMORY_SIZE`.
* **Types the UI cannot serve.** A computed type registered only with a DRF
  `viewset_class` (no `compute=`) has no UI page and cannot be embedded. The
  pages read through the core, which asks a type's grants and its neutral
  `checks=` and `object_checks=` hooks, not the permission classes of a custom
  `viewset_class` or `IsAuthorized` subclasses (DRF-only authorization). So
  the UI refuses a type registered with a custom `viewset_class`: its pages,
  embeds, prefixes and studio previews answer 404, and the system check
  `scrud_django_ui.W003` names it. So does a type whose API routes you built
  by hand rather than through registration. To serve it again, declare its
  rules as both `checks=` and `object_checks=`, or, when the viewset adds no
  authorization of its own, register it with `ui_authorization="core"` (see
  "Hooks on `json_resource_type`").
* **Stored component templates.** `in_mount(...)`, `embed(...)` and `api_url(...)`
  with `/api/` paths keep working (they are mapped to the UI), but a raw
  `hx-get="/api/..."` that expects HTML now gets JSON: use `in_mount`, `embed`
  or the UI path.
* **Tests of UI pages** sign in with a session (`client.force_login(user)`), not
  DRF's `force_authenticate`, which pages do not read.

### Migrating to 0.17.0: the DRF adapter

scrud's DRF views, serializers, filters, permissions and exception handler
moved to the `scrud_django.drf` package. The old import paths keep working
for this release: each is the moved module (or object) itself, so
`isinstance` checks and your subclasses are unaffected, and importing it
raises a `DeprecationWarning` naming the new path. Change your imports:

| Old path | New path |
| --- | --- |
| `scrud_django.views` | `scrud_django.drf.views` |
| `scrud_django.computed.ComputedResourceViewSet` | `scrud_django.drf.computed` |
| `scrud_django.computed.computed_etag` (and `computed_answer`, `computed_link`, `not_modified`) | `scrud_django.core.computed` |
| `scrud_django.filters` | `scrud_django.drf.filters` |
| `scrud_django.paginations` | `scrud_django.drf.paginations` |
| `scrud_django.permissions` | `scrud_django.drf.permissions` |
| `scrud_django.renderers` | `scrud_django.drf.renderers` |
| `scrud_django.serializers` | `scrud_django.drf.serializers` |
| `scrud_django.mixins.serializer_mixins` | `scrud_django.drf.serializers` |
| `scrud_django.mixins.view_mixins` | `scrud_django.drf.mixins` |
| `scrud_django.drf_requirements` | `scrud_django.drf.requirements` |
| `scrud_django.ui.views`, `scrud_django.ui.branches.views` | `scrud_django.drf.ui` |
| `scrud_django.validators.WorkflowValidator` (and `narrow_of`, `view_of`, `rbac_permissions_of`) | `scrud_django.drf.validators` |
| `scrud_django.exceptions.scrud_exception_handler`, `as_drf`, `drf_errors` | `scrud_django.drf.exceptions` |

`scrud_django.validators` and `scrud_django.exceptions` stay: their neutral
names (the JSON Schema validator, the errors) import from there without a
warning; only the DRF names in the table warn. `scrud_django.computed` names
its moved objects one by one too: its neutral helpers resolve to
`scrud_django.core.computed`'s, with the warning, even without DRF. The logger names
(`scrud_django.permissions`, `scrud_django.validators`) are unchanged. Set
the exception handler to its new path (the old value still resolves, with
the warning):

```python
REST_FRAMEWORK = {
    ...,
    "EXCEPTION_HANDLER": "scrud_django.drf.exceptions.scrud_exception_handler",
}
```

The DRF routes are `scrud_django.drf.urls`; `include("scrud_django.urls")`
serves the ninja API from this release (see
[Migrating to 0.17.0: the switch to django-ninja](#migrating-to-0170-the-switch-to-django-ninja)).
Importing `scrud_django.drf` without DRF
installed raises an `ImportError` naming `scrud-django[drf]`. To find the old
paths in your code, run your tests with
`-W "error:scrud_django:DeprecationWarning"`. To serve DRF's Basic and token
clients on ninja too, see `scrud_django.drf.auth.drf_user` in
[The API (django-ninja)](#the-api-django-ninja).

### Upgrading

Version 0.15.0 refuses workflow writes whose content (new or stored) meets
more than one state; policies with two transitions for one pair of states or a
state in both `initial_states` and `states`; an update in place of a
`restrict_update` state through a transition whose `from` or `to` lists other
states too (only a transition from that state to itself alone allows it); and
POST or PUT `@action`s of your viewsets (and views that are not viewsets) for a
role whose only grant there is conditioned on `scrud_workflow` (403: give it a
grant that is not). It adds keyword arguments to `scrud_post_save`, makes
`TransitionData` immutable, runs `on_delete` actions for bulk deletes, fails a
server-side save closed on duplicate policies, or an invalid one, in any
context it concerns, and logs failed actions on
`scrud_django.workflow_actions` and invalid server-side saves on
`scrud_django.workflow`. Run `manage.py check --database <alias>` for
each database and work through the Upgrading list of the
[0.15.0 release notes](https://gitlab.com/dcharbon/scrud-django/-/blob/develop/docs/release-notes.md)
before upgrading.

Version 0.14.0 adopts django-scoped-rbac 0.12 and scrudful 0.10, which change
OPTIONS (a 204 linking an HTTP Schema Resource) and need the `hsr_urls()`
include, `SCRUDFUL["BASE_URL"]` and a scoped-rbac migration. Work through the
Upgrading list of the
[0.14.0 release notes](https://gitlab.com/dcharbon/scrud-django/-/blob/develop/docs/release-notes.md)
before upgrading.

Version 0.12.0 has breaking changes (Django 5.2, uv, scrudful 0.8, scoped-rbac
0.11, JSON-only bodies, object-level RBAC on detail routes, RBAC-filtered
lists with new migrations to run, workflow policies in every context, 428
for a missing precondition and new ETags, problem details for errors, a
superuser-only admin). Stop every 0.11 process before you migrate. Work
through the Upgrading list of the
[0.12.0 release notes](https://gitlab.com/dcharbon/scrud-django/-/blob/develop/docs/release-notes.md) before upgrading.

## Development Get Started

Development uses [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pre-commit install
```

### Confirm setup

```bash
make test
make lint
make migrations-check
```

Build the documentation with `make docs`.

### Start the demo application

```bash
cd demo
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

The demo serves ninja alone (no DRF) at http://127.0.0.1:8000/api/, which has
no root page: try `/api/services/`. Resource routes need a login (anonymous
requests get 401): sign in at http://127.0.0.1:8000/accounts/login/ (Django's
own login view, a session that the API, the UI and the studio read) with the
superuser. The API takes no Basic auth.
The superuser may do everything; other users need scoped-rbac roles
(`api/roles/`, `api/role-assignments/`). The Django admin is at
http://127.0.0.1:8000/admin/. The demo reads
`DJANGO_SECRET_KEY`, `DJANGO_DEBUG` and `DJANGO_ALLOWED_HOSTS` from the
environment; its defaults (a public development key, DEBUG on, localhost
only) are for running it locally, and with DEBUG off it needs a key of its
own.

The `manage.py` at the repository root runs on the in-memory test settings
(nothing persists): use it for `check` and the migrations check only. With
`SCRUD_TEST_PG_HOST` set (see `tests/settings.py`) it uses that PostgreSQL
server's `SCRUD_TEST_PG_NAME` database (default `scrud`) instead, where
writes persist; likewise `SCRUD_TEST_MYSQL_HOST` for a MySQL or MariaDB
server.

To run the suite on MySQL or MariaDB, add the driver, which builds against
the MySQL client library (not a dev dependency):

```bash
SCRUD_TEST_MYSQL_HOST=127.0.0.1 SCRUD_TEST_MYSQL_PASSWORD=... \
  uv run --with mysqlclient==2.3.0 pytest
```
