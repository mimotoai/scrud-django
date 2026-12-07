# Types defined through the resource API, served by family — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a client create and revise resource types through the API (`TypeDefinition`), group them by IRI prefix (`TypeFamily`), and serve them from every ninja API through one fall-through family router, with links kept in the serving version.

**Architecture:** Two new built-in json types whose `TypeOptions` write hooks (core) validate definitions and families and write the engine's `ResourceType` row and documents in the write's transaction. A per-API path converter matches only slugs of family types that API serves, so other paths fall through. One core link helper (`type_reverse`) replaces every `f"{slug}-{kind}"` link.

**Tech Stack:** Python 3.13, Django 5.2, django-ninja 1.7.3, scrudful, scoped-rbac, pytest with safetydance; uv.

**Spec:** `docs/superpowers/specs/2026-12-04-type-families-design.md`

## Global Constraints

- Work on a branch `feature/type-families` from `docs/type-families-design`; merge request into `develop`. No version bump.
- ninja only in this merge request. DRF must still serve `TypeDefinition` and `TypeFamily` as ordinary types (so `tests/test_front_end_parity.py` passes), but the family router on DRF is the next merge request.
- Domain logic in `scrud_django/core/` (CLAUDE.md); ninja code only adapts.
- No migration. `ResourceType` is unchanged.
- Code-declared types, own-model routers and versioned APIs behave exactly as before: their suites pass with no assertion edited. Tests that enumerate the built-in types, the services catalog or OpenAPI operations gain the two new types and the family operations; each such change is an added assertion, named in its commit message.
- Every suite passes on SQLite, and on PostgreSQL, MySQL and MariaDB per CLAUDE.md, before the merge request leaves draft.
- IRIs: `TypeDefinition` is `http://api.openteams.com/json-ld/TypeDefinition` (slug `type-definitions`), `TypeFamily` is `http://api.openteams.com/json-ld/TypeFamily` (slug `type-families`).
- Problem types: `https://api.openteams.com/http-problem/type-definition-invalid` (400), `.../type-family-invalid` (400), `.../type-in-use` (409), `.../type-family-in-use` (409).
- Route names `family-list` and `family-detail`; path parameters `type_slug` and `slug` (the item key, as `type_router` names it); OpenAPI operation ids `family_list`, `family_create`, `family_retrieve`, `family_replace`, `family_destroy`.
- Until S9 (#65), `served` accepts only `"latest"` values.

## Review Focus

- An unversioned API and a family that lists `versions`: the family's types are not served there (404, falls through). Pinned in Task 6.
- Deleting a family with a definition under it: 409 `type-family-in-use`, nothing deleted. Pinned in Task 4.
- A `type_uri` longer than 200 characters: 400 `type-definition-invalid`, not a database error. Pinned in Task 5.
- A definition PUT that echoes an older `revision`: accepted, and the server's number is stored. Pinned in Task 5.
- A definition whose slug a fixed route serves in another API version only: refused at write (400), since that version would never reach it. Pinned in Task 5.

---

### Task 1: Store a type from documents, and say what code has claimed

**Files:**
- Modify: `scrud_django/registration.py` (extract from `ResourceTypeRegistration`, :263-412; claims near `_REPRESENTATIONS`, :1636)
- Modify: `scrud_django/core/urls.py` (fixed-slug registry beside `note_api_routes`)
- Modify: `scrud_django/ninja/api.py` (`_build` notes its fixed slugs)
- Test: `tests/test_store_type.py`

**Interfaces:**
- Produces:
  - `registration.store_type(type_uri: str, slug: str, revision: int, schema: dict, context: dict, *, using: str) -> ResourceType`: creates the row and schema/context `Resource`s, or updates the existing row for `type_uri` in place (revision, etag, `modified_at`, documents via `register_json_file`), whatever `DEBUG` is. Registers no service, builds no URLs, notes no slug.
  - `registration.delete_stored_type(resource_type: ResourceType, *, using: str) -> None`: deletes the row, then its schema and context resources (FKs are `PROTECT`).
  - `registration.code_claimed(type_iri: str) -> bool`: true when `_REPRESENTATIONS` holds it, `built_in_slug(type_iri)` is set, or any `(label, type_iri)` is in `_ROUTER_DOCUMENTS`. Read under `_REPRESENTATIONS_LOCK`.
  - `core.urls.note_fixed_slugs(api_key: str | None, slugs: Iterable[str]) -> None` and `core.urls.fixed_slugs() -> frozenset[str]` (every API's): first path segments a code-declared route serves, including own-model router prefixes (`versions.router_slug`) and `api.RESERVED_SLUGS`, for unversioned and versioned APIs alike.

- [ ] **Step 1: Write failing tests**
  - `test_store_type_creates_a_row_and_documents`: after `store_type("https://ex.test/t/a", "t-a", 1, SCHEMA, CONTEXT, using="default")`, `get_resource_type_for("t-a")` has `type_uri`, `revision == "1"`, and its schema resource's content equals `SCHEMA`.
  - `test_store_type_updates_in_place_outside_debug`: storing revision 2 with a new schema keeps the same row pk and schema pk, sets `revision == "2"`, changes the etag; `override_settings(DEBUG=False)`.
  - `test_delete_stored_type_removes_row_and_documents`.
  - `test_code_claimed`: true for an `api()` type's IRI and `WORKFLOW_POLICY_TYPE_URI`, false for an unknown IRI (use `isolate_representations`).
  - `test_fixed_slugs_include_own_model_prefixes_of_unversioned_apis`: with `@pytest.mark.urls("tests.own_model_urls")` (the module `tests/test_ninja_own_models.py` uses), the own-model prefix is in `fixed_slugs()`.
- [ ] **Step 2: Run `uv run pytest tests/test_store_type.py -q`.** Expected: FAIL (names missing).
- [ ] **Step 3: Implement** the five functions; make `ResourceTypeRegistration` call `store_type`'s document logic where it overlaps, without changing its DEBUG behaviour. `_build` calls `note_fixed_slugs` with its API's namespace and every first segment it mounts.
- [ ] **Step 4: Run `uv run pytest -q`.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(registration): store_type, code_claimed and the fixed-slug registry (#59)`.

### Task 2: Families in code, and the family lookup

**Files:**
- Create: `scrud_django/families.py` (public API), `scrud_django/core/families.py` (lookups)
- Modify: `scrud_django/core/types.py` (`type_options` :1331, `type_options_for_slug` :1385, `slug_for`/`served_slug`/`route_name` :1420-1467)
- Test: `tests/test_families_core.py`

**Interfaces:**
- Produces:
  - `scrud_django.families.type_family(prefix: str, *, options: TypeOptions = TypeOptions()) -> None` (process-global; `ValueError` for a prefix that is not an absolute IRI ending in `/` or `#`, or that nests or overlaps another code family's).
  - `scrud_django.families.TYPE_DEFINITION_TYPE_URI`, `TYPE_FAMILY_TYPE_URI`, `TYPE_DEFINITION_SLUG = "type-definitions"`, `TYPE_FAMILY_SLUG = "type-families"`.
  - `core.families.Family`: frozen dataclass `prefix: str`, `versions: tuple[str, ...] | None`, `options: TypeOptions`.
  - `core.families.all_families(*, using: str | None = None) -> tuple[Family, ...]`: stored `TypeFamily` resources merged with code families by prefix (code supplies `options`; the stored one supplies `versions`).
  - `core.families.family_for(type_iri: str, *, using=None) -> Family | None`.
  - `core.families.serves(family: Family, label: str | None) -> bool`: `versions is None`, or `label in versions` (an unversioned API, `label=None`, only when `versions is None`).
  - `core.families.served_family_type(slug: str, *, label: str | None, using=None) -> ResourceType | None`: the latest row for `slug`, if its IRI falls under a family that `serves` `label`, the slug is not in `fixed_slugs()` or `ui.reserved_slugs()`, and its definition's `served` names `label` or `"*"`. Uncached.
  - `type_options`, `type_options_for_slug`, `slug_for`, `served_slug`, `route_name`: fall back to the family (options: the family's; slug: the stored row's) before raising `LookupError` or returning the default. Import `core.families` inside the functions (cycle).
- [ ] **Step 1: Write failing tests**: `type_family` refusals (relative IRI, no trailing `/`, nested prefix); `all_families` returns code families (the stored half is tested in Task 4, once the type exists); `serves` truth table including `label=None`; `type_options(iri_under_code_family)` returns that family's options inside `serving_as("v1")` and unversioned, where today it raises `LookupError`.
- [ ] **Step 2: Run `uv run pytest tests/test_families_core.py -q`.** Expected: FAIL.
- [ ] **Step 3: Implement.** Stored families are few: read every `TypeFamily` resource and match prefixes in Python.
- [ ] **Step 4: Run `uv run pytest -q`.** Expected: all pass.
- [ ] **Step 5: Commit** `feat(families): code families and the family lookup in the core (#59)`.

### Task 3: Problem types

**Files:**
- Modify: `scrud_django/exceptions.py` (beside `WorkflowPolicyInvalidError` :266 and `UIBranchInUseError` :545)
- Test: `tests/test_family_errors.py`

**Interfaces:**
- Produces: `TypeDefinitionInvalidError(detail: str)`, `TypeFamilyInvalidError(detail: str)` (400), `TypeInUseError(detail: str)`, `TypeFamilyInUseError(detail: str)` (409), all `ScrudException`s with the problem types in Global Constraints.
- [ ] **Step 1:** Test each answers its status, `type` and detail through a ninja route that raises it (copy the pattern of `tests/test_exceptions.py`).
- [ ] **Step 2:** Run; FAIL. **Step 3:** Implement. **Step 4:** `uv run pytest -q`; pass.
- [ ] **Step 5: Commit** `feat(exceptions): type definition and family problem types (#59)`.

### Task 4: `TypeFamily`, a built-in type

**Files:**
- Create: `scrud_django/static/TypeFamily-schema.json`, `TypeFamily-ld.json` (where the built-ins keep theirs, read with `registration._static_document`), `scrud_django/core/type_families.py` (hooks)
- Modify: `scrud_django/families.py` (`family_type_specs()`), `scrud_django/ninja/api.py` (:445 `specs`), `scrud_django/drf/urls.py`, `tests/conftest.py::_register_types`
- Test: `tests/test_type_families.py`

**Interfaces:**
- Consumes: Task 2 (`all_families`, `code_claimed`), Task 3 errors.
- Produces: `scrud_django.families.family_type_specs() -> list[TypeSpec]` (both types; `TypeDefinition`'s added in Task 5), built with `json_resource_type_spec(..., revision="1", options=TypeOptions(prepare_write=..., before_destroy=...))`, served by every `api()` (and DRF) unless `families=False` (Task 6 adds the argument; until then always).
- Schema: `rbac_context` (string), `prefix` (string, required), `versions` (array of strings, optional, unique items), `additionalProperties: false`.
- [ ] **Step 1: Write failing tests** (ninja, `regular_login` with grants on `TYPE_FAMILY_TYPE_URI` via `user_with`):
  - `test_a_family_is_created_and_read`.
  - `test_a_stored_and_a_code_family_with_one_prefix_are_one` (`all_families` returns one `Family` with the code `options` and the stored `versions`).
  - `test_a_family_prefix_must_be_an_absolute_iri_ending_in_slash_or_hash` (400 `type-family-invalid`).
  - `test_a_family_may_not_nest_or_overlap_another` (stored and code families).
  - `test_a_family_may_not_cover_an_iri_code_claimed`.
  - `test_a_family_with_a_definition_under_it_cannot_be_deleted` (409 `type-family-in-use`; family still readable). Write the definition as a bare `Resource` row here; Task 5's tests repeat it through the API.
  - `test_without_grants_a_family_cannot_be_written` (403).
- [ ] **Step 2:** Run `uv run pytest tests/test_type_families.py -q`; FAIL.
- [ ] **Step 3: Implement** `core.type_families.prepare_family_write(request, resource_type, body, *, instance, using) -> dict` and `before_family_destroy(request, resource_type, instance, *, using) -> None`.
- [ ] **Step 4:** `uv run pytest -q`. Update the tests that enumerate built-in types, the catalog or OpenAPI operations with added assertions for `type-families`.
- [ ] **Step 5: Commit** `feat(families): TypeFamily, a built-in type (#59)`.

### Task 5: `TypeDefinition`, a built-in type

**Files:**
- Create: `scrud_django/static/TypeDefinition-schema.json`, `TypeDefinition-ld.json`, `scrud_django/core/type_definitions.py`
- Modify: `scrud_django/families.py` (`family_type_specs()` adds it)
- Test: `tests/test_type_definitions.py`

**Interfaces:**
- Consumes: Task 1 (`store_type`, `delete_stored_type`, `code_claimed`, `fixed_slugs`), Task 2 (`family_for`), Task 3 errors.
- Produces: hooks `prepare_definition_write`, `after_definition_write(request, resource_type, saved, *, created, using) -> None`, `before_definition_destroy`, `after_definition_destroy`, passing "schema or context changed" from prepare to after through `hook_state(request)`.
- Schema: `rbac_context` (string), `type_uri` (string, `maxLength` 200), `slug` (string), `schema` (object), `context` (object), `revision` (integer), `served` (object of string → `"latest"`, default `{"*": "latest"}`); `type_uri`, `slug`, `schema`, `context` required.
- Rules (each a 400 `type-definition-invalid` naming the field): slug matches `slug_re`, not in `RESERVED_SLUGS`, `ui.reserved_slugs()` or `fixed_slugs()`, not another stored type's; `type_uri` not `code_claimed`, not another definition's, under exactly one family (`family_for`); `schema` a JSON Schema whose `$ref`s stay inside it (reuse registration's check) and placing `rbac_context` as E018's helper in `checks.py` expects; `type_uri` and `slug` unchanged on PUT; `served` values all `"latest"` (message names #65); a changed `schema` must accept every stored resource of the type (refuse naming up to five pks). `revision`: 1 on create, previous + 1 when `schema` or `context` changed, else previous; the client's value is overwritten, never refused.
- [ ] **Step 1: Write failing tests** (ninja):
  - `test_a_definition_creates_a_type_served_at_once`: POST a definition under a family, then POST a resource to `/<slug>/` (Task 6 makes this pass; mark it `xfail(strict=True)` until then, and remove the mark in Task 6).
  - `test_creating_a_definition_writes_the_type_row` (`get_resource_type_for(slug).type_uri`, `revision == "1"`).
  - `test_changing_the_schema_is_a_new_revision_in_place`: same row pk, `revision == "2"`, the definition's reversion history holds both revisions' schemas.
  - `test_changing_only_served_or_context_keeps_or_bumps_as_specified` (`served` only: revision unchanged).
  - `test_an_echoed_old_revision_is_overwritten` (Review Focus).
  - `test_a_type_uri_over_200_characters_is_refused` (Review Focus).
  - `test_slug_refusals`: reserved, UI-reserved, another stored type's, an own-model prefix, and one a fixed route serves only in a version (`@pytest.mark.urls` with a URLconf declaring labels of its own) (Review Focus).
  - `test_type_uri_refusals`: code-claimed, under no family, another definition's.
  - `test_type_uri_and_slug_are_fixed`.
  - `test_served_other_than_latest_is_refused_until_s9`.
  - `test_a_schema_that_rejects_a_stored_resource_is_refused` (the detail names its pk).
  - `test_without_grants_a_definition_cannot_be_written` (403).
  - `test_a_definition_with_resources_cannot_be_deleted` (409 `type-in-use`), and `test_deleting_an_unused_definition_removes_the_type`.
- [ ] **Step 2:** Run `uv run pytest tests/test_type_definitions.py -q`; FAIL.
- [ ] **Step 3: Implement** in `core/type_definitions.py`; `after_definition_write` calls `store_type` on create and when changed; `after_definition_destroy` calls `delete_stored_type`.
- [ ] **Step 4:** `uv run pytest -q`; enumerating tests gain `type-definitions`.
- [ ] **Step 5: Commit** `feat(families): TypeDefinition creates and revises types at runtime (#59)`.

### Task 6: The family router

**Files:**
- Create: `scrud_django/ninja/families.py`
- Modify: `scrud_django/ninja/routers.py` (`type_router` :123-274, `_resource_type` :712, `_served_methods` :280, `_as_document` :825, `mark_core_routes` :786), `scrud_django/ninja/api.py` (`api()` signature, `_build` :524-675), `scrud_django/core/resources.py` (`refuse_unserved`), `scrud_django/core/requirements.py` (`requirement_for` :1753 if it bypasses `type_options`)
- Create: `tests/family_urls.py` (an unversioned scrud API at `api/`, then an own-model ninja API and a plain Django view mounted after it under `api/`, then the UI at `""`), `tests/family_versioned_urls.py` (labels `fa1`, `fa2`)
- Test: `tests/test_family_router.py`

**Interfaces:**
- Consumes: Task 2 (`served_family_type`, family `options`), Task 5 (definitions).
- Produces:
  - `api(..., families: bool = True)`; when true, `_build` mounts `family_router` at `""` after every other router, adds `family-list`/`family-detail` to `type_routes`, `offers` (`negotiation.resource_renderers()`), `described`, `scrud_routes`, and marks them with `mark_core_routes` under a family mark (`slug=None`), and serves `family_type_specs()`.
  - `ninja.families.FamilyTypeConverter(label: str | None)`: `regex = "[-a-zA-Z0-9_]+"`; `to_python(value) -> FamilySlug` (a `str` subclass carrying `.resource_type`) or `ValueError` when `served_family_type(value, label=label)` is `None`; `to_url(value) -> str`. Registered once per built API under a unique name (`register_converter`), so each API's converter knows its label.
  - `ninja.families.family_type(request) -> ResourceType` (from `request.resolver_match.kwargs["type_slug"]`).
  - `ninja.families.family_router(*, converter: str, urls_namespace: str | None) -> ScrudfulRouter`: `type_router`'s operations at `"/{<converter>:type_slug}/"` and `"/{<converter>:type_slug}/{slug}/"`, with the ids in Global Constraints. Refactor `type_router` so both share the handlers through a type source: `read(request, using) -> ResourceType`, `methods`, `document_media_type`. A family's methods are all; its document media type is none.
- [ ] **Step 1: Write failing tests** (`@pytest.mark.urls("tests.family_urls")` unless noted):
  - `test_a_family_type_is_listed_created_read_replaced_and_deleted`, compared field by field with an equivalent `json_resource_type_spec` type's answers (statuses, headers including `ETag`/`Last-Modified`, bodies apart from IRIs).
  - `test_conditional_requests_on_a_family_type` (If-Match 412, If-None-Match 304).
  - `test_paths_that_are_not_family_types_fall_through`: the own-model API and the plain view after the scrud API answer as without families; an unknown slug is Django's 404; the UI's page for a code type still renders.
  - `test_a_type_outside_any_family_is_not_served` (a row stored by `store_type` with no family: 404).
  - `test_families_false_serves_no_family_routes_and_no_family_types`.
  - `test_versions`: with `tests.family_versioned_urls`, a family listing `["fa1"]` is served by `fa1` and not `fa2`; a definition `served: {"fa2": "latest"}` only by `fa2`; and with `tests.family_urls`, a family listing versions is not served by the unversioned API (Review Focus).
  - `test_the_openapi_document_names_the_family_operations_once`.
  - Remove the `xfail` from Task 5's first test.
- [ ] **Step 2:** Run `uv run pytest tests/test_family_router.py -q`; FAIL.
- [ ] **Step 3: Implement.** Check scrudful's HSR routes for the family router (`_hsr/...` at `""`, scrudful/ninja.py:1890-1897): if mounting raises `ConfigError` beside scoped-rbac's, give the family router's HSRs a distinct name, and record in the merge request what describe mode loses for family types (spec "Risks").
- [ ] **Step 4:** `uv run pytest -q` and `uv run pytest -q --reverse`; `tests/test_default_urls.py::test_drf_registrations_beside_the_ninja_urls_are_an_error` passes unchanged.
- [ ] **Step 5: Commit** `feat(ninja): one fall-through router per API serves family types (#59)`.

### Task 7: Links

**Files:**
- Modify: `scrud_django/core/urls.py` (`type_reverse`), `core/lists.py` :569, `core/writes.py` :1191, `headers.py` :15 and :34, `exceptions.py` :914, `scrud_django/__init__.py` :96-153 (catalog and `_list_url`)
- Test: `tests/test_family_links.py`

**Interfaces:**
- Produces: `core.urls.type_reverse(resource_type: ResourceType, kind: Literal["list", "detail"], *, key=None, request=None, namespace=None) -> str` (absolute when given a request): the type's own route name in the serving API if it has one (`core.types.route_name`), else `family-<kind>` with `type_slug=resource_type.slug` (and `slug=key`), always inside the version (`versioned_namespace`, `_reverse_in_version`); `NoReverseMatch` (logged) otherwise, never another API's route.
- The services catalog lists, per request, the family types the serving API serves (`served_family_type` over the stored definitions), beside the registered ones.
- [ ] **Step 1: Write failing tests** for a family type, unversioned and under `tests.family_versioned_urls` (including `fa2` mounted under an outer namespace, as `tests/versioned_urls.py` mounts V2): list item `href`, create `Location`, schema and context `Link` headers, a workflow-policy link in a `workflow-transition-invalid` error (store a `WorkflowPolicy` for the family type), the catalog entry; each points into the serving version. Copy `_assert_in`/`_link_targets` from `tests/test_versioned_links.py`.
- [ ] **Step 2:** Run; FAIL. **Step 3:** Implement and move each call site onto `type_reverse`. **Step 4:** `uv run pytest -q`; pass.
- [ ] **Step 5: Commit** `feat(core): type_reverse links family types within their version (#59)`.

### Task 8: The UI and embeds

**Files:**
- Modify: `scrud_django/ui/pages.py` (`served` :138, `_served`, `route_views` :183-206), `scrud_django/ui/conf.py` (`ui_route_name` :205, `ui_reverse` :216, `_routes_bare` :106), `scrud_django/ui/embed.py` (`_resolved` :324-331, `api_url` :169), `scrud_django/ui/branches/middleware.py` (`is_resource_view` :162)
- Test: `tests/test_family_ui.py`

**Interfaces:**
- Consumes: Task 6 (family mark, `family_type`), Task 7 (`type_reverse`).
- Produces: the UI serves a family type's list and item pages in the version it binds to (`SCRUD_UI["API_VERSION"]`), authorized by the core; an embed whose path is a family route resolves to that type and key.
- [ ] **Step 1: Write failing tests**: a family type's list and item pages render (200, with its items) for a reader with grants; 404 for a family the bound version does not serve; an embed of `/api/<family-slug>/<pk>/` renders its resource.
- [ ] **Step 2:** Run; FAIL. **Step 3:** Implement. **Step 4:** `uv run pytest -q`; the UI suites pass unchanged.
- [ ] **Step 5: Commit** `feat(ui): pages and embeds serve family types (#59)`.

### Task 9: System check and documentation

**Files:**
- Modify: `scrud_django/checks.py` (a Warning, the next free `W` number: a code-claimed IRI under a stored family, naming both), `README.md` (a "Types defined through the API" section: `TypeDefinition`, `TypeFamily`, `type_family`, `api(families=...)`, fall-through, administrative grants, revisions and S9), `docs/release-notes.md` (`## Unreleased`: Added, and the built-in types and catalog changes as notable changes), `CLAUDE.md` (architecture paragraph on families), `docs/follow-ups.md` (HSR describe-mode loss if any; DRF family router pending)
- Test: `tests/test_family_checks.py`
- [ ] **Step 1:** Test the Warning fires for a stored family covering an IRI an `api()` type claims, and not otherwise.
- [ ] **Step 2:** Run; FAIL. **Step 3:** Implement the check and write the docs.
- [ ] **Step 4:** Run every command in CLAUDE.md's pre-approved list (pytest, ruff check, ruff format --check, manage.py check, both migrations checks, the docs build with `-W`); all pass. Then the PostgreSQL and MySQL/MariaDB suites per CLAUDE.md.
- [ ] **Step 5: Commit** `docs: types defined through the API and families (#59)`.
