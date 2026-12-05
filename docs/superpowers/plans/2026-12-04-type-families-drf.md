# DRF Family Router Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** DRF serves types defined through the API (family types) with answers identical to ninja's, closing follow-up `family-drf-router` before the release that ships S1 (#59).

**Architecture:** The ninja family router's fall-through path converter moves into the core, unchanged, and DRF gets `scrud_django.drf.families.family_urls()`: two routes named `family-list` and `family-detail` whose `type_slug` is that converter (label `None`; DRF has no versions), served by a `FamilyResourceViewSet` that takes its type from the path. `scrud_django.drf.urls` includes them last. DRF's two remaining link call sites move onto `core.urls.type_reverse`, and the registries that the shadowing refusal and the fixed-slug rule read learn DRF's un-namespaced API.

**Tech Stack:** Django, Django REST Framework (the `drf` extra), scrudful, django-scoped-rbac, pytest with safetydance.

**Spec:** `docs/superpowers/specs/2026-12-04-type-families-design.md` (sections 3, 4 and 5; "DRF parity" under Decisions). Branch `feature/type-families-drf`, stacked on `feature/type-families` (MR !36).

## Global Constraints

- DRF gets family routes "with answers identical to ninja's" (spec, Decisions): the same methods, conditional requests, content negotiation, errors and answers as a DRF code type's routes, compared by `tests/front_ends.py`'s `parity`.
- Route names exactly `family-list` and `family-detail` (`core.urls.FAMILY_ROUTES`), un-namespaced, path kwargs `type_slug` (`core.urls.FAMILY_TYPE_KWARG`) and, for an item, `slug`.
- "A path that is not a served family type falls through" (spec section 3): `type_slug` is the fall-through converter, never `<str:type_slug>`. Fixed routes always win, inside `scrud_django.drf.urls` and after it.
- Links go through `core.urls.type_reverse`; a family type's link never resolves to a foreign `<slug>-detail` route.
- `scrud_django/core/` imports nothing from `rest_framework`, `django_filters`, `scrudful.rest_framework` or scoped-rbac's DRF modules (`tests/test_core_imports.py`).
- The suite passes without DRF (`SCRUD_TEST_NO_DRF=1`): every new DRF test module is in `tests/conftest.py`'s `DRF_MODULES`, or its tests are marked `@pytest.mark.drf`.
- On SQLite, PostgreSQL 14, MySQL 8.4 and MariaDB 11.4 (spec, Testing expectations: "ninja, and DRF in its merge request").
- Under ASGI, family paths answer as without families (follow-up `family-asgi`), on DRF as on ninja.
- Merge into `develop` with no version bump; the `api.openteams.com` IRIs are unchanged.

## Rulings made writing this plan

- **P1:** section 5's `<str:type_slug>/` sketch is replaced by the fall-through converter. Section 3's rule that family routes never shadow later routes binds, and a `str` pattern would match every first segment. *If wrong:* nothing; a `str` route would only break later routes.
- **P2:** `scrud_django.drf.urls` includes `family_urls()` at its end, so DRF serves families by default, as every ninja `api()` does. An app composing its own DRF URL list adds `family_urls()` last. There is no DRF opt-out flag; an app that wants none composes its own list. *If wrong:* a DRF app pays one family lookup per unmatched path under the include, written up as an upgrade note.
- **P3:** DRF's code-type routes note their slugs as fixed (`note_fixed_slugs(None, ...)`), and `family_urls()` notes the un-namespaced API (`note_family_api(None, None)`), so the fixed-slug rule and the R7 shadowing refusal hold on DRF. *If wrong:* a DRF slug also stops ninja serving a family type with that slug, which the definition's slug-uniqueness check already prevents.

## Review Focus

1. An app's own DRF route or plain view mounted after `scrud_django.drf.urls` under the same prefix still answers, and an unknown path still answers Django's 404.
2. A family type's `href`, `Location` and `Link` on DRF name the `family-detail` route even when some other view in the project is named `<slug>-detail`.
3. A project serving both DRF (un-namespaced) and a ninja API: each front end's family links stay in its own API.
4. scrudful's describe mode (no request: the HSR documents, OpenAPI-like listings) on the DRF family routes doesn't raise.
5. A code family's `TypeOptions` hooks (`prepare_write`, `after_write`, `before_destroy`) run for writes through DRF as through ninja.

---

### Task 1: The fall-through converter in the core; registries for DRF's un-namespaced API

**Files:**
- Modify: `scrud_django/core/families.py` (gains `FamilySlug`, `FamilyTypeConverter`, `register_family_converter`)
- Modify: `scrud_django/ninja/families.py` (imports those three from the core and re-exports them; nothing else changes)
- Modify: `scrud_django/core/urls.py` (`_family_apis: dict[str | None, str | None]`, `note_family_api(api_key: str | None, label)`, `family_apis() -> tuple[tuple[str | None, str | None], ...]`)
- Modify: `scrud_django/core/type_definitions.py` (`shadowed_route`: an API key `None` reverses the bare `FAMILY_ROUTES` names)
- Modify: `scrud_django/registration.py` (`resource_type_urls` and the computed-type URL builder call `note_fixed_slugs(None, [slug])`)
- Test: `tests/test_families_core.py`, `tests/test_type_definitions.py`

**Interfaces:**
- Consumes: S1's `served_family_type`, `database_guarded`, `family_routes_ignored`, `note_fixed_slugs`, `FAMILY_ROUTES`.
- Produces: `scrud_django.core.families.FamilySlug(slug, resource_type)`, `FamilyTypeConverter(label: str | None = None)`, `register_family_converter(label: str | None) -> str` (the converter name), with the same behaviour as today's ninja ones. `note_family_api(None, None)` notes an un-namespaced family API, and `shadowed_route` checks it.

- [ ] **Step 1: Write the failing tests**
  - `test_converter_is_importable_from_the_core`: `from scrud_django.core.families import FamilyTypeConverter, FamilySlug, register_family_converter`, and `scrud_django.ninja.families.FamilyTypeConverter is scrud_django.core.families.FamilyTypeConverter`.
  - `test_shadowed_route_checks_an_un_namespaced_family_api` (`tests/test_type_definitions.py`): a URLconf (new `tests/family_bare_urls.py`) with routes named `family-list` / `family-detail` at the root using a registered `FamilyTypeConverter(None)`, followed by a plain view at `x/`; with `note_family_api(None, None)` noted (restored after the test), `shadowed_route("x", family, {"*": "latest"})` names the plain view's route, and `shadowed_route("y", ...)` is `None`.
  - `test_drf_registration_notes_its_slug_as_fixed`: after `resource_type_urls("some-slug", viewset_class=...)`, `"some-slug" in core.urls.fixed_slugs()`.
  - Keep `tests/test_families_core.py` and the new tests out of any DRF import at module level (ruling R6).

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_families_core.py tests/test_type_definitions.py -q`
Expected: the new tests fail (ImportError, `shadowed_route` returning `None`, slug not noted).

- [ ] **Step 3: Implement**
  - Move the three converter names verbatim (docstrings included) and leave ninja's module re-exporting them.
  - In `shadowed_route`, an API key of `None` reverses `FAMILY_ROUTES[kind]` with no namespace. A string key keeps `full_namespace(namespace)`.
  - Clear the noted family API and fixed slugs in any test fixture that already resets them (`tests/fixtures.py`), so the new entries don't leak between tests.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_families_core.py tests/test_type_definitions.py tests/test_family_router.py tests/test_family_ui.py -q`, then `uv run pytest -q`
Expected: all pass, including every ninja family test unchanged.

- [ ] **Step 5: Commit**

`git commit -m "refactor: family converter in the core; un-namespaced family APIs and DRF fixed slugs (#59)"`

---

### Task 2: The DRF family router

**Files:**
- Modify: `scrud_django/drf/families.py` (gains `FamilyResourceViewSet` and `family_urls()`)
- Modify: `scrud_django/drf/urls.py` (`urlpatterns += family_urls()` last, after every other entry, `register_role_services()` unchanged)
- Modify: `scrud_django/drf/serializers.py` (`link_to_self`: `type_reverse(resource_type, "detail", key=instance.id, request=request)`)
- Modify: `scrud_django/drf/mixins.py` (`create_resource`'s `Location`: `type_reverse(...)`; `ScrudfulMeta.list_schema_link_or_func` / `list_context_link_or_func` answer `None` when the view has no type, as the item callbacks do)
- Create: `tests/family_drf_urls.py`, `tests/test_family_router_drf.py`
- Modify: `tests/conftest.py` (`DRF_MODULES` gains `test_family_router_drf`)

**Interfaces:**
- Consumes: Task 1's `register_family_converter(None)` and `FamilySlug`; S1's `core.urls.type_reverse`, `FAMILY_ROUTES`, `FAMILY_TYPE_KWARG`, `note_family_api`; `ResourceViewSet` (`drf/views.py`), `mark_route` (`core/types.py`).
- Produces: `scrud_django.drf.families.family_urls() -> list[URLPattern]`: `path("<conv:type_slug>/", ..., name="family-list")` and `path("<conv:type_slug>/<str:slug>/", ..., name="family-detail")`, the converter registered once per process under one name, `note_family_api(None, None)` called. `FamilyResourceViewSet(ResourceViewSet)`: sets `self.resource_type_name` from `kwargs["type_slug"]` before `super().initial()`, and its `get_resource_type()` answers the converter's `FamilySlug.resource_type` (no second read). Its route views are `mark_route`d as scrud's own viewsets' are.

- [ ] **Step 1: Write the failing tests** in `tests/test_family_router_drf.py`, using `tests/family_drf_urls.py`: `scrud_django.drf.urls` at `api/`, a DRF code type (`json_resource_type` with the same schema and context as the family type), and after the include a plain view at `api/plain/` and another named `<family slug>-detail` at `api/foreign/<slug>/`. Port the fixtures from `tests/test_family_router.py` (`isolated`, `define`, `store`, `user`, `logged_in`) and reuse its `exchanges()` and `normalized()`; import them rather than copying where the module allows it without importing ninja-only URLconfs.
  - `test_a_defined_type_answers_as_a_code_type_does`: `exchanges()` on the family type and on the code type give equal normalized answers, statuses `[201, 200, 200, 204, 200, 200, 204, 405, 200, 204, 404, 404]` (if DRF answers PATCH otherwise for a code type, the expected list is the code type's, and both must agree).
  - `test_links_name_the_family_route`: `Location`, each list item's `href` and the item's `Link` reverse `family-detail` / `family-list` with `type_slug`, never `/api/foreign/...` (Review Focus 2).
  - `test_conditional_requests`: `If-None-Match` 304, `If-Match` mismatch 412, missing `If-Match` on PUT 428, as for the code type.
  - `test_other_paths_fall_through`: `api/plain/` answers the plain view; `api/nothing-here/` is Django's 404 (Review Focus 1).
  - `test_types_outside_a_family_or_without_a_definition_are_not_served`, `test_a_code_claimed_iri_is_not_served`: 404, as in the ninja module.
  - `test_a_slug_shadowing_a_later_drf_route_is_refused`: defining slug `plain` answers 400 with problem type `type-definition-invalid` naming the shadowed route.
  - `test_code_family_hooks_run`: a code family with `prepare_write`, `after_write` and `before_destroy` recording calls; a create, replace and destroy through DRF record each once (Review Focus 5).
  - `test_describe_mode_does_not_raise`: the family routes' HSR documents (scrudful describe mode, no request) render without error (Review Focus 4).

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_family_router_drf.py -q`
Expected: fail (no `family_urls`).

- [ ] **Step 3: Implement** the viewset, `family_urls()`, the include in `drf/urls.py`, and the link and describe-mode changes. A code family's `prepare_write` reaches DRF as a code type's does: check whether `ResourceViewSet` applies `TypeOptions.prepare_write` and, if only `UIContentValidationMixin` does, apply the type's `write_hooks(resource_type).prepare_write` in `FamilyResourceViewSet` the same way.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/test_family_router_drf.py tests/test_rest.py tests/test_family_router.py -q`, then `uv run pytest -q` and `SCRUD_TEST_NO_DRF=1 uv run pytest -q`
Expected: all pass.

- [ ] **Step 5: Commit**

`git commit -m "feat: DRF family router (#59)"`

---

### Task 3: Parity, catalog, UI and mixed projects

**Files:**
- Modify: `tests/test_front_end_parity.py`, `tests/test_core_parity.py`
- Modify: `tests/front_ends.py` only if `hsr_url` or `api_url` must learn family routes
- Create: `tests/family_drf_and_ninja_urls.py` (DRF at `drf/`, a ninja `api()` with namespace of its own at `ninja/`)
- Test: `tests/test_family_router_drf.py` (more cases), `tests/test_family_ui.py` (DRF case, if the UI serves DRF-routed code types today)

**Interfaces:**
- Consumes: Task 2's routes; `tests/fixtures.py::store_defined_type`.
- Produces: tests only, plus any fix those tests force (in `scrud_django/drf/` or the core, with a core test).

- [ ] **Step 1: Write the failing or pinning tests**
  - `tests/test_front_end_parity.py`: a `FAMILY_CASES` list (list GET/HEAD/OPTIONS, create, item GET/HEAD/OPTIONS, PUT, DELETE, a 404 key, a 406 `Accept`) over a type stored with `store_defined_type`, run by `test_family_routes_answer_alike(case, status)` as `drf, ninja = parity(case); assert drf.status == status; assert drf == ninja`.
  - `tests/test_core_parity.py`: a family `ParityType`, its DRF URL built with `reverse("family-detail", kwargs={"type_slug": slug, "slug": pk})`, run through `check_parity` as the other types are.
  - `test_the_services_catalog_lists_family_types_on_drf`: DRF's `services/` lists the family type with its `family-list` URL.
  - `test_each_front_end_links_within_itself` (`tests/family_drf_and_ninja_urls.py`, Review Focus 3): a family item read through `drf/` links under `drf/`; through `ninja/`, under `ninja/`.
  - `test_under_asgi_drf_paths_answer_as_without_families`: as the ninja ASGI test, on the DRF mount.
  - UI: if `tests/test_family_ui.py`'s cases run against a DRF-routed code type today, add a DRF family case; else state in the commit message that the UI binds to ninja only and add nothing.

- [ ] **Step 2: Run them**

Run: `uv run pytest tests/test_front_end_parity.py tests/test_core_parity.py tests/test_family_router_drf.py -q`
Expected: failures name the differences to fix; fix each in DRF's adapter (or the core with a core test), never by weakening the comparison.

- [ ] **Step 3: Run the suite**

Run: `uv run pytest -q`, `uv run pytest -q --reverse`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`
Expected: all pass.

- [ ] **Step 4: Commit**

`git commit -m "test: DRF family parity with ninja, catalog, mixed front ends (#59)"`

---

### Task 4: Docs and the four databases

**Files:**
- Modify: `README.md` ("Types defined through the API": DRF serves families through `scrud_django.drf.urls`, `family_urls()` for a composed URL list)
- Modify: `docs/release-notes.md` (the families entry: DRF too; an upgrade note that `scrud_django.drf.urls` now ends with the family routes, costing a lookup per unmatched path under it, and that a DRF code type's slug is a fixed slug)
- Modify: `docs/follow-ups.md` (remove `family-drf-router`; `family-asgi`, `family-request-cost` and `family-later-routes-shadowed` name DRF too)
- Modify: `CLAUDE.md` (the families paragraph: DRF's router, not "pending")

- [ ] **Step 1: Write the docs.**
- [ ] **Step 2: Verify**

Run: `uv run ruff check .`, `uv run ruff format --check .`, `uv run python manage.py check`, `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`, `uv run --group docs sphinx-build -W -b html docs docs/_build`, `uv run pytest -q`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, and the suite on PostgreSQL 14, MySQL 8.4 and MariaDB 11.4 (CLAUDE.md's commands; throwaway containers named for this task).
Expected: all clean, all pass.

- [ ] **Step 3: Commit**

`git commit -m "docs: DRF serves type families (#59)"`
