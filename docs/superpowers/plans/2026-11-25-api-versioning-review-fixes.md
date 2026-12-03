# API Versioning: Review Fixes Implementation Plan

> Historical: this file records the work as planned on 2026-11-25; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Address the maintainer review of the API versioning merge request (`eeeac5f`, "changes requested"): two authorization holes, the remaining cross-version fallbacks, robustness gaps, the full `label` rename, and the documentation corrections.

**Architecture:** These are fixes on `feature/api-versioning` only. No new feature. Each task is test-first. The rename (Task 6) is its own commit so the review can read it apart from the behaviour changes.

**Tech Stack:** As the parent plan: Python 3.11-3.13, Django, django-ninja 1.7.3, scrudful 0.10.1, django-scoped-rbac 0.12.1, pytest with safetydance.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). The parent plan is `docs/superpowers/plans/2026-11-24-api-versioning-and-mount.md`.

## Global Constraints

- Every constraint of the parent plan still holds:
  - unversioned `api()` is unchanged except where a task says otherwise;
  - domain logic lives in `core/`, with no DRF imports there;
  - never edit upstream packages; gaps go to `docs/follow-ups.md`;
  - four databases;
  - CLAUDE.md test conventions;
  - never weaken an assertion;
  - generic nouns only, with no product, company or customer names.
- Release notes go under the existing `## Unreleased` in `docs/release-notes.md`.
- New public keyword names use `label` (Task 6). Tasks 1-5 use the names as they stand at their start; Task 6 renames them all.
- Never push. Never git checkout, switch, stash, reset or rebase. Never run two pytest suites at once.

## Review Focus

- **A hand-written route that edits the instance before `write()`,** or passes a stale one, must never act on a row in a context the user cannot write. Task 1.
- **A type registered both unversioned and by a version must not lose a hook** through the version. Task 2.
- **Inside a version, no lookup ever answers from another version's registry,** and no slug lookup ever answers for a different IRI. Task 2.
- **`manage.py check` never crashes on a schema it cannot read.** Task 3.
- **A typo in `SCRUD_UI["API_VERSION"]` serves no API,** never a different one. Task 4.

---

### Task 1: `write` / `delete` authorize against the locked stored row

**Files:**
- Modify: `scrud_django/ninja/workflow.py` (`ModelWorkflow.write` and `.delete`, the `stored()` closures at ~490-504 and ~537-545)
- Test: `tests/test_versioned_v0.py`, or a new `tests/test_model_workflow_write.py` beside it

**Interfaces:**
- No signature change.
- The RBAC object check of an update or delete runs against the row as re-read under `select_for_update` (`_lock_current`), inside the same transaction as the save or delete, never against the caller's `instance`.
- A create has no stored row; its target contexts come from `values`.

- [ ] **Step 1: Write the failing tests** (review "Missing tests" 1-4 and 6):
  - `test_a_route_that_moves_the_instance_before_write_is_refused`: a user with PUT in context `a` only, a row stored in `b`. The route sets `obj.rbac_context = "a"`, then calls `write(values={"title": ...})`. Expect the refusal scoped-rbac raises for the stored row (the same class an own-model route answers with). The row is unchanged, still in `b`.
  - `test_a_stale_instance_cannot_write_or_delete_a_moved_row`: the instance was read while the row was in `a`; the row then moves to `b`. `write()` and `delete()` with the stale instance are refused, and the row is unchanged or still present.
  - `test_write_honours_scrud_workflow_conditioned_grants`: a PUT grant conditioned on `scrud_workflow` allows only its transition through `write()`. A DELETE conditioned on `scrud_workflow` answers 403 through `delete()`.
  - `test_delete_of_an_unreadable_or_reserved_row_is_not_found`: expect `ObjectNotFound` (404), not 403.
  - `test_write_create_without_rbac_context_gets_the_default`: the row is stored with `rbac_context == ""`.
  - `test_write_inherits_the_serving_label`: `write()` without `api_label`, inside a request a version serves, records that version's label on the decision.
- [ ] **Step 2:** Run them. Expect the first two (and any others that expose gaps) to FAIL.
- [ ] **Step 3:** Implement. Update the docstring so it says what is now true.
- [ ] **Step 4:** Covering tests, then the full suite once.
- [ ] **Step 5:** Commit: `fix(workflow): write/delete authorize the locked stored row, not the caller's instance`.

### Task 2: No hook lost, no cross-version lookup, no stale rebuild

**Files:**
- Modify: `scrud_django/core/types.py` (`register_type_options`, `_register_versioned` ~372; `type_options` ~464, `type_options_for_slug` ~484, `slug_for` ~517; the `route_name` docstring ~526), `scrud_django/registration.py` (`get_resource_type_for` ~187-198), `scrud_django/ninja/api.py` (a label's rebuild), `scrud_django/core/transitions.py` (rebuild of `_SERVED_BY` / `_CONFLICTS` for a label)
- Test: `tests/test_versioned_registries.py`

**Interfaces and rules:**
- **(Critical 2)** Registering a stored (`json`) IRI under a version, when the same IRI is also registered unversioned (or the reverse order), requires identical hooks. Otherwise raise `ImproperlyConfigured`, as two unversioned slugs on one IRI already do. Computed types stay per-version by design.
- **(Important 3)** Inside a label:
  - a lookup reads that label's registry, then the unversioned registry, and never another label's;
  - an IRI found in neither gives `TypeOptions()` with a WARNING on `scrud_django.types`, for `type_options`;
  - a slug found in neither gives the existing not-found behaviour;
  - `get_resource_type_for(slug)` never falls back to the `ResourceType.slug` column for a slug the label does not serve, so it answers 404. Built-in types (`json-schema`, `json-ld`, ...) keep resolving: they are unversioned registrations.
- With no label:
  - `type_options(iri)` may fall back to a version's entry **only for a stored IRI**, where versions agree by E016 and Task 2's rule;
  - `type_options_for_slug` and `slug_for` never answer from a version's registry for a slug or IRI the unversioned registry lacks, because a slug can name different IRIs in different versions.
- **(Important 7)** Building a label again first clears that label's entries in `_VERSIONED_OPTIONS`, `_VERSIONED_SLUG_IRIS`, `_VERSIONED_IRI_SLUGS`, the services catalog, `_SERVED_BY` and `_CONFLICTS`, as `documents.clear_documents(label)` already does.

- [ ] **Step 1: Write the failing tests**:
  - `test_a_version_cannot_drop_an_unversioned_registrations_hooks`, in both orders.
  - `test_a_version_never_answers_from_another_versions_registry`: a computed type removed from v2 answers 404 under v2, never v1's `compute`.
  - `test_no_label_slug_lookup_never_answers_another_iri`.
  - `test_a_slug_the_version_does_not_serve_is_not_found`: `GET /x/v2/collections-json-schema/todo-lists/` answers 404, where today it answers 200.
  - `test_rebuilding_a_label_forgets_what_it_no_longer_serves`.
- [ ] **Step 2:** Run them. Expect FAIL.
- [ ] **Step 3:** Implement. Fix the `route_name` docstring (it uses `served_slug`, and `list` is not the detail name).
- [ ] **Step 4:** Covering tests, then the full suite once in each order.
- [ ] **Step 5:** Commit: `fix(core): versions never answer from another version or drop an unversioned hook`.

### Task 3: E018 reports, never crashes

**Files:**
- Modify: `scrud_django/checks.py` (`_property_types`, `_subschemas` ~925-985; the E018 type comparison)
- Test: `tests/test_versioned_rbac.py`

**Rules:**
- Skip non-dict subschemas (a boolean schema is valid JSON Schema).
- A document callable that raises, or a non-callable non-dict such as a model class passed for `input_schema`, becomes an E018 error naming the IRI and the version. It never propagates.
- Sort a list-valued `type` and normalise the pydantic `anyOf` nullable form, so `["string","null"]` and `anyOf: [{type:string},{type:null}]` compare equal.
- An unresolvable `$ref` is reported rather than silently treated as `{}`.

- [ ] **Step 1: Write the failing tests:**
  - a schema containing `"extra": True` with one version: no crash, no error;
  - a raising document callable: an E018 error, not an exception;
  - `input_schema=PostIn` (a class): an E018 error;
  - only the type differs at the same path: E018 (review missing test 8);
  - the two nullable forms are not reported.
- [ ] **Step 2:** Run them. Expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Covering tests.
- [ ] **Step 5:** Commit: `fix(checks): E018 reports unreadable schemas instead of crashing check`.

### Task 4: The UI binds strictly, under any mount

**Files:**
- Modify: `scrud_django/ui/conf.py` (~115-145, `routed_apis` ~67), `scrud_django/core/urls.py` (`api_route_name` / `api_reverse` ~105-115), `scrud_django/ui/checks.py` (E003)
- Test: `tests/test_versioned_ui.py`, `tests/test_core_urls.py`

**Rules:**
- **(Important 5)** When `SCRUD_UI["API_VERSION"]` is set and names no routed version, the UI binds to **no API**: pages 404, embeds refuse. It never falls back to an unversioned API. A `SCRUD_UI` that is not a mapping is an E003 error, never silently ignored.
- `ui_version()` and `ui_namespace()` derive from one `(namespace, ApiVersion) | None`.
- E003 for a version routed under several namespaces gives advice that fits (it points at E014), not "set API_VERSION".
- `routed_apis` follows the URLconf in use (`get_resolver(get_urlconf())`), as `full_namespace` now does.
- **(Important 6)** `api_route_name` and `api_reverse` build names with the version's **full** namespace (`x:scrud-v2:<slug>-<kind>`). A request resolved at `/x/v2/todo-items/` gets its route.

- [ ] **Step 1: Write the failing tests:**
  - a typo'd `API_VERSION` beside an unversioned API: the UI serves nothing from `/plain/`, and E003 fires;
  - a non-mapping `SCRUD_UI` is E003;
  - `api_route_name(..., request=<request at /x/v2/todo-items/>)` returns `x:scrud-v2:todo-items-list`, and `api_reverse` reverses it;
  - UI writes under `API_VERSION` carry the label in the decision and the outbox, and the studio's `namespace=ui_namespace()` reverses resolve in that version (review missing test 5).
- [ ] **Step 2:** Run them. Expect FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Covering tests, then the full suite once.
- [ ] **Step 5:** Commit: `fix(ui): a wrong API_VERSION serves no API; nested versions resolve their routes`.

### Task 5: Labels, headers and errors hardened

**Files:**
- Modify: `scrud_django/core/signals.py` (`WorkflowActionCall` ~107), `scrud_django/core/versions.py`, `scrud_django/ninja/versions.py`, `scrud_django/ninja/workflow.py`, `scrud_django/exceptions.py` (`CheckedBodyMismatch`), `scrud_django/outbox/models.py`, `tests/legacy_events_urls.py`
- Test: `tests/test_versioned_workflow.py`, `tests/test_core_versions.py`, `tests/test_versioned_deprecation.py`, `tests/test_core_errors.py`

**Rules:**
- **(Important 8)** `WorkflowActionCall` captures `serving_label()` along with `acting_user()`, and restores both when the on-commit action runs. Saves inside an action, under `ATOMIC_REQUESTS`, record the label.
- **Audit label kept apart from the lookup key (review suggestion).** `write(api_label=...)` / `delete(api_label=...)` set only the audit label that decisions, signals and the outbox record, through a new ContextVar beside the serving label. They no longer change `serving_label()`, which drives lookups. The recorded label is the explicit audit label if set, else `serving_label()`.
- **(Important 10)** `CheckedBodyMismatch` is built with the generic `default_detail` as its `detail`. The diagnosis lives on a separate attribute (`diagnosis`) and is logged. `str(e)`, `.detail`, DRF's default handler and `as_drf` expose no internals. Fix `tests/legacy_events_urls.py`:
  - map each refusal to its own status, not every `AccessError` to 403;
  - use `model_validate(..., from_attributes=True)` instead of `from_orm`.
- **`ApiVersion` validation:** `urls_namespace` must be non-empty with no `:`. `deprecation_link` and `sunset_link` must contain no CR, LF, `<` or `>`, else `ImproperlyConfigured`.
- **`register_version`** refuses a second label with a `urls_namespace` another label already uses.
- **`ApiContext`** with a label requires a `urls_namespace`.
- **`OutboxEvent.api_label`** uses `max_length=MAX_LABEL_LENGTH`. It must still need no migration, since the value stays 64.
- **Deprecation headers** are asserted on 401, 403, 400 and 415 responses too (review missing test 7). If any lacks them, fix `serve_version` so it adds them.

- [ ] **Step 1: Write the failing tests** for each rule above.
- [ ] **Step 2:** Run them. Expect FAIL where behaviour changes.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Covering tests, the migrations check, then the full suite once.
- [ ] **Step 5:** Commit: `fix: serving label survives on-commit actions; audit label apart; CheckedBodyMismatch hides its diagnosis; label and link validation`.

### Task 6: `label` everywhere

**Files:** every public keyword or attribute that holds a version label.

**Rename, with no aliases (unreleased):**
- `ApiContext.version` → `ApiContext.label`
- `workflow_check(..., version=)` → `label=`
- `govern(..., version=)` → `label=`
- `TypeSpec.register(version=)` → `label=`
- `register_type_options(..., version=)` → `label=`
- `type_options` / `type_options_for_slug` / `slug_for` / `route_name` / `served_slug(..., version=)` → `label=`
- `services.add_service(..., version=)` → `label=`
- `register_role_services(version=)` → `label=`
- `register_or_defer(..., version=)` → `label=`
- the local `version = label` in `ninja/api.py` → use `label`
- every other internal keyword or variable that means the label

**Kept:**
- `ScrudNinjaAPI.scrud_version` (it holds an `ApiVersion`), `ApiVersion` itself, `versions()` and `version_for_namespace()`;
- `api_label` (the audit label);
- `api(version=)`, which is django-ninja's OpenAPI version.

- [ ] **Step 1:** Rename across `scrud_django/`, `tests/`, README, `docs/`, CLAUDE.md, the release notes, the spec's owner note and the parent plan's interface lines.
- [ ] **Step 2:** `git grep -nE "\bversion=" -- scrud_django tests README.md docs CLAUDE.md` shows only:
  - ninja's `api(version=...)` / `NinjaAPI(version=...)`;
  - the `ApiVersion` constructor;
  - unrelated uses (packaging, migrations).

  Fix any other hit.
- [ ] **Step 3:** The full suite in each order, ruff, `manage.py check`, then the Sphinx `-W` build.
- [ ] **Step 4:** Commit: `refactor: label names a version everywhere; version= stays django-ninja's`.

### Task 7: Docs, follow-ups and release notes

**Files:** `README.md`, `CLAUDE.md`, `docs/release-notes.md`, `docs/follow-ups.md`, `tests/versioned.py` (one comment), `scrud_django/ninja/versions.py` (one comment)

- [ ] **Step 1: Make the changes.**
  - **(Important 9)** README: `write()` and `delete()` check no conditional-request preconditions (`If-Match`, 412, 428), so a hand-written route has no lost-update protection unless it checks an ETag itself. Record follow-up `model-workflow-write-if-match`: an optional expected ETag checked under the lock, with the test that would show it.
  - **(Important 11)** Release notes:
    - a Breaking entry: `type-documents` is reserved for every `api()`, unversioned included;
    - Added lines for the `label=` keywords on `TypeSpec.register`, `services.add_service` and `register_role_services`, under their Task 6 names;
    - entries for Tasks 1-5's behaviour changes. Task 1 is a security fix, under Fixed. Task 2's refusal of a version that drops an unversioned registration's hooks is under Breaking. Task 4's strict `API_VERSION` and Task 5's `CheckedBodyMismatch.diagnosis` go under Changed.
  - `based_on` carries over neither `ui_types` nor the ninja keyword arguments (`docs_url`, ...). Add one README sentence.
  - **Follow-ups:**
    - `versioned-e015-own-model-iris`: describe the real gap (a stored type plus a router, or factories that register no documents) and a test that would expose it.
    - Move `scrud-500-detail-message` back among the open entries.
  - **README corrections:**
    - ~952: operation ids are unique within a version except that GET and HEAD share one. Record follow-up `ninja-openapi-head-operation-id`.
    - ~991 and `tests/versioned.py` ~400: "legacy body of each refusal's code" → "legacy status".
    - ~777 (E015): for a version built by `api()`, `_check_specs` raises first, so E015 reports only collisions that involve an own-model router prefix.
    - ~784 (E018): it also walks versioned computed types' documents.
    - README ~828: say routing never reads the `ResourceType.slug` column, which is true after Task 2.
  - **CLAUDE.md:**
    - ~104: add `core.documents` and `core.versions` to what handlers call;
    - ~131: "A version's namespace is `scrud-<label>` unless `urls_namespace` names one".
  - The `ScrudNinjaAPI.urls_namespace` comment (`ninja/versions.py` ~241): it returns `known_full_namespace(short)`.
  - The `core.transitions.govern` lock comment: check it matches the code after Task 5.
- [ ] **Step 2:** `tests/test_readme_versioned.py`, the Sphinx `-W` build, and the proprietary-name count on the diff (must be 0).
- [ ] **Step 3:** Commit: `docs: review fixes, follow-ups and release notes`.
