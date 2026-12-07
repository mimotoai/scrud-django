# Types defined through the resource API, served by family — design

Status: draft for the owner's approval, 2026-12-04. Issue: #59 (S1 of the
checklist-app epic #64). Driven by the scrud-checklists app
(`dcharbon/scrud-checklists`, `docs/superpowers/specs/2026-12-04-checklist-app-design.md`).

## Intent

scrud-django stores resource types as data, but a type can only come into
existence from code: `ResourceTypeRegistration` rows are written when the
URLconf is imported (`json_resource_type`, `json_resource_type_spec`,
built-ins), and `api(types=[...])` builds each type's routes then. Nothing
creates a type at runtime, and a type stored later would have no route, no
links and no UI.

The owner wants types themselves to be data all the way through **(owner)**:
created, revised and served through the resource API, as first class as
configuring scrud in code. The checklist app needs it first (each published
checklist is a type), but the feature is general.

## Owner decisions

- **(a) A built-in resource type for type definitions.** A type is created by
  POSTing a resource whose content defines it. Saving it writes the engine's
  `ResourceType` row and its schema and context documents. It is an ordinary
  resource: `rbac_context`, grants, conditional requests, search, the studio,
  workflow and the outbox all apply. (Not chosen: serving `ResourceType` rows
  directly, or types only as a family's sub-resource.)
- **Families by IRI prefix.** A family is a set of stored types whose IRIs share
  a prefix, served by one router. Families exist **only for types defined
  through the resource API**. Code-declared types and apps' own models (ninja
  routers with `workflow_check`) never belong to a family, and nothing about
  them changes.
- **(1) Every scrud API serves families by default.** A family may list the
  API version labels it is limited to; an API opts out in code with
  `api(..., families=False)`.
- **(c) Revisions now, compatible evolution next, mappings later.** Type
  definitions have revisions, and an API version may serve a pinned revision
  while another serves a later one, over the same stored rows. S1 builds
  revisions and records which version serves which; S9 (a new issue) builds
  projection and the compatibility check that make pinning an older revision
  safe; breaking changes with mappings are a later, separate design.
- **DRF parity**, as for every API feature: DRF gets family routes with answers
  identical to ninja's, in a separate merge request into `develop` before the
  next release.

## Goals

1. A type defined by POSTing a `TypeDefinition` resource is served (list,
   detail, create, replace, delete) by every API that serves its family, at
   once, with no restart.
2. Every link scrud emits for such a type (item `href`, `Location`, schema and
   context `Link` headers, workflow-policy links in errors, the services
   catalog, the UI's pages and embeds) works, within the version that served
   the request.
3. Changing a definition's schema or context creates a new, numbered
   revision, and every earlier revision stays recoverable.
4. A type nobody deliberately defined is never served: only definitions under a
   family are served, and only by APIs that serve that family.
5. Code-declared types, own-model routers and versioned APIs behave exactly as
   before. Their tests keep passing unchanged.

## Non-goals (S1)

- Serving a revision other than the latest (S9: projection and compatibility).
  Until S9, a definition's version pins may only say "latest".
- Breaking changes between revisions, and mappings between them.
- Stored write conditions, action bindings and family workflow policies
  (S2–S4). S1 makes families the place they will attach.
- Per-organization slugs (S7). Slugs stay global.

## Anti-goals

- Interfering with code-declared types or own models: a family route that
  shadows a fixed route, or a stored definition that takes an IRI or slug code
  has claimed.
- A link that leaves the version that served the request (versioning §4).
- Making "every stored type" servable: serving must stay deliberate.

## Design

### 1. `TypeDefinition`, a built-in resource type

Built-in, as `WorkflowPolicy` is, with its own JSON Schema. Content:

```json
{
  "rbac_context": "<owning context>",
  "type_uri": "https://checklists.example/types/acme/mr-checklist",
  "slug": "acme-mr-checklist",
  "schema": {"type": "object", "properties": {"...": {}}},
  "context": {"@context": {"...": "..."}},
  "revision": 3,
  "served": {"*": "latest"}
}
```

- `type_uri` and `slug` are fixed at creation; a PUT that changes either is
  refused (400). Changing them would break every stored link.
- `revision` is assigned by the server: 1 on create, +1 on every write that
  changes `schema` or `context`. A client value is ignored (or refused if it
  disagrees; the builder picks, and documents it).
- `served` maps API version labels (and `"*"` for any other, including an
  unversioned API) to a revision or `"latest"`. Until S9, any value but
  `"latest"` is refused with a message naming S9's issue.
- Authorization is by grants on the `TypeDefinition` type IRI in the
  definition's `rbac_context`, as for any resource. The README treats these
  grants as administrative, as it does `WorkflowPolicy`'s: whoever may write a
  definition decides what a type accepts.

**Saving a definition** (the type's write hooks, in the write's transaction):

- Create: writes a `ResourceType` row (`type_uri`, `slug`, `revision` `"1"`)
  and its schema and context as `Resource` rows, as `ResourceTypeRegistration`
  does for code.
- A write that changes `schema` or `context`: updates the type's one
  `ResourceType` row **in place** (its `revision` becomes the new number) and
  its schema and context documents, as registration already does for a code
  type outside `DEBUG`. The row stays the type's identity: every `Resource`
  points at it by foreign key, and the core's queries, `Last-Modified` stamps
  and write lock are keyed by it, so a row per revision would strand every
  stored resource. A revision's history is the `TypeDefinition` resource's own
  (django-reversion keeps each saved version; each records its `revision`), so
  the schema and context of any earlier revision can be recovered. S9 decides
  whether serving a pinned revision needs a dedicated revisions table and
  whether resources record the revision they were written under. No model
  change or migration in S1.
- Any other write (`served`, `rbac_context`): no new revision.
- Delete: refused (409) while any resource of the type exists. Otherwise it
  removes the type's rows and documents.

**Validation on write** (each a 400 naming what is wrong):

- `slug` matches `slug_re`, is not in ninja's `RESERVED_SLUGS` or
  `ui.reserved_slugs()`, is not a slug any API serves through a code-declared
  route (any version, own-model router prefixes included), and is not another
  stored type's slug.
- `type_uri` is at most 200 characters (the column's length), and is not an
  IRI code has claimed (the claims
  `registration.check_representations` records) or another definition's, and
  falls under exactly one family (section 2).
- `schema` is a JSON Schema whose `$ref`s point inside it (as registration
  requires), and places `rbac_context` as E018 expects.
- A new revision leaves every stored resource of the type valid against it;
  otherwise refused, naming up to a few of them. (This is the checklist app's
  "republishing must not break instances". It is cheap to state and costly at
  scale; v1 scans, and S8's generated tables will make it a query.)

### 2. Type families

A family is defined either as a built-in `TypeFamily` resource or in Django
code; both are first class.

```json
{"rbac_context": "<owning context>", "prefix": "https://checklists.example/types/",
 "versions": ["v1", "v2"]}
```

```python
from scrud_django.families import type_family

type_family(
    "https://checklists.example/types/",
    options=TypeOptions(checks=[...]),  # hooks for every type in the family
)
```

- `prefix` is an absolute IRI ending in `/` or `#`. Families' prefixes may not
  nest or overlap each other, and a prefix may not cover an IRI code has
  claimed. Both are refused on write; a system check warns when a later code
  change makes an existing family cover a claimed IRI (the code-declared type
  wins, and the stored definition is not served).
- `versions` (optional) limits the family to those API version labels; absent
  means every API that serves families. An unversioned API serves a family
  only when it names no `versions`.
- Deleting a family is refused (409) while any definition falls under it.
- A code family and a stored family with the same prefix are one family: code
  supplies hooks, and either one's existence makes it a family. Code may attach
  hooks by prefix without a stored family, and a stored family needs no code.
- Writing a `TypeFamily` is administrative (README), as `WorkflowPolicy` is.

### 3. The family router

`api()` mounts one family router per API, **last**, unless built with
`families=False`:

- Routes `{type_slug}/` (named `family-list`) and `{type_slug}/{key}/`
  (`family-detail`), with the same methods, conditional requests, content
  negotiation, errors and answers as `type_router`'s.
- **A path that is not a served family type falls through.** In Django, a
  pattern that matches never falls through to later patterns, even when its
  view answers 404, so a catch-all would shadow every route an app mounts
  after the API under the same prefix (an own-model API, DRF registrations,
  the UI's pages at `""`). That would break the owner's condition that
  families never interfere with code-declared APIs. So `type_slug` is a path
  converter that matches only the slug of a stored type whose IRI falls under
  a family this API serves (the family's `versions` include the API's label),
  that is not a computed type, and whose slug no fixed route of this API
  serves. Any other path does not match and resolution continues. Fixed
  routes always win, inside the API and after it.
- The converter reads the type (one query by slug, uncached, as type lookups
  are today; `ResourceType.slug` has no index, and the table holds one row per
  type, so none is added) and the view reuses what it read for the request, so a
  family request queries the type once. Only paths no earlier pattern
  matched reach it.
- A family type's `TypeOptions` are the family's (code hooks by prefix), else
  the default. `core.types`' per-version lookups (`type_options`,
  `type_options_for_slug`) fall back to the family when a type is in no
  registry. Family types are authorized by the core in the UI.
- OpenAPI shows one generic operation set per API (`family_list`,
  `family_create`, `family_retrieve`, `family_replace`, `family_destroy`) with
  a `type_slug` path parameter. Each type's real schema is its stored JSON
  Schema, linked as today.
- The services catalog lists, per request, the family types the API serves,
  beside the registered ones.

### 4. Links

One core helper replaces every place that builds `f"{slug}-{kind}"`:

```python
core.urls.type_reverse(resource_type, kind, *, key=None, request=None,
                       namespace=None) -> str
```

It reverses the type's own route if the serving API has one, else the family
route with `type_slug`, always within the version (`versioned_namespace`,
`_reverse_in_version`), never falling back to another API. Call sites to move
onto it: `core/lists.py` (item `href`), `core/writes.py` (`Location`),
`headers.py` (schema and context `Link`), `exceptions.py` (policy links),
`registration.py:2409`, `ui/conf.py`, `checks.py`'s route check, DRF's
serializers and mixins. The UI's `served()`/`route_views()` and its embeds'
`_resolve` and `is_resource_view` accept family routes (a family route's mark
carries the type from the request, not a fixed slug). `ResourceType.route_name_*`
stays for compatibility but no link code uses it.

### 5. DRF

A `scrud_django.drf.family_urls()` included last: `<str:type_slug>/` and
`<str:type_slug>/<str:slug>/`, a viewset that takes the type from the path
in `initial()`, with the same refusals and answers. `tests/test_front_end_parity.py`
and `tests/test_core_parity.py` gain family cases. Separate merge request,
before the release that ships S1.

As built, the function is `scrud_django.drf.families.family_urls()` (no
`scrud_django.drf.family_urls` re-export), served by
`scrud_django.drf.families.FamilyResourceViewSet`, and `scrud_django.drf.urls`
includes it last; its `type_slug` is the family converter, not `<str:...>`.

### 6. Versions

Family types are stored JSON types, so versioning's rule holds: one
representation, one slug, in every version that serves them. A version serves
a family type when it serves families, the family's `versions` allow its label,
and (S9) the definition's `served` names the revision it serves. Links stay in
the serving version (section 4).

## Testing expectations

- On SQLite, PostgreSQL, MySQL and MariaDB; ninja, and DRF in its merge request.
- A definition POSTed in a test is served on the next request, through every
  API that serves its family and only those; listing, creating, reading,
  replacing and deleting its resources answer as a code-declared type's do
  (a parity test against an equivalent `json_resource_type_spec`).
- Every link in section 4 points into the serving version, for a family type,
  with a versioned API mounted under an outer namespace.
- Refusals: each validation in section 1 and 2, a slug or prefix that would
  shadow a fixed or own-model route, `served` other than `"latest"`, a delete
  with resources, a family that nests another.
- A new revision updates the type's row and documents in place, every stored
  resource stays readable and listable, and the earlier revision's schema is
  recoverable from the definition's history; a revision that would invalidate
  a stored resource is refused.
- Fall-through: with families on, a route an app mounts after the API under
  the same prefix (an own-model API, a DRF registration, the UI at `""`) is
  still reached for every path that is not a served family type;
  `tests/test_default_urls.py`'s DRF-beside-ninja case passes unchanged.
- Unchanged: the existing suites for code-declared types, own models
  (`tests/own_models.py`), versions (`tests/versioned.py`) and the UI, with no
  edits to their assertions.

## Risks

- **Link call sites are many and scattered**; missing one leaves a `NoReverseMatch`
  for family types only. Mitigation: a test that walks every link-emitting
  answer for a family type.
- **HSR documents**: scrudful caches HSRs per router; a family router's HSR
  cannot name a type without a request. Family types may describe themselves
  less fully in describe mode; the builder records what is lost.
- **The invalidation scan** on a new revision is O(resources of the type).
- **A query during URL resolution** for every path that reaches the family
  converter (family requests, and paths that would otherwise 404 or reach a
  later route under the same prefix). Measured in the checklist app; a
  per-process cache of family slugs with invalidation on definition writes is
  the fallback if it matters.
- **Slug squatting** across organizations (global slugs) until S7.

## Left to the builder

- The JSON Schemas of `TypeDefinition` and `TypeFamily`, and their IRIs under
  `api.openteams.com` (consistent with the built-ins).
- Where the save logic lives (`core`, per CLAUDE.md), and whether a
  management command checks `ResourceType` rows against definitions (as
  `scrud_sync_contexts --check` does for contexts).
- Whether revision rows' schema and context resources are new resources or
  revisions of one (django-reversion).
- The order of tasks, provided links (section 4) land with the router, not
  after.

## Follow-on issues

- **S9**: serve pinned revisions: read projection to the pinned schema, writes
  that keep fields the pinned revision does not know, and the compatibility
  check on publishing a revision (only compatible changes allowed).
- **Later**: breaking changes between revisions with declared mappings.
