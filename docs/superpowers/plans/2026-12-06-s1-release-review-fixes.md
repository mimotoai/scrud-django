# S1 release-review fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix what the release-level review of the S1 stack (!35-!39) found before the stack merges: an API without a family router really serves no family type, a UI list of a stored family's type makes a constant number of queries, the UI page's 405s agree with each other, and the release notes and docs say what the code does.

**Architecture:** One core predicate decides whether the API serving a request (or a version label) mounts a family router, and every family fallback (services catalog, UI, collection documents, `route_name`'s slug) asks it before reading anything. `core.urls._family_type`'s database answer is memoized for the length of a list body. The UI page computes its 405 `Allow` from the methods the page answers, never the API's.

**Tech Stack:** Django, django-ninja, DRF (`drf` extra), the htmx UI, safetydance tests.

**Spec:** the review's findings, restated here (the review report is a scratch file): I1, I2, M1-M5 and test gaps T1-T4 below. The type-families spec `docs/superpowers/specs/2026-12-04-type-families-design.md` and the create-only list spec `docs/superpowers/specs/2026-12-05-ui-create-only-list-design.md` remain the authority on behaviour.

Findings:
- **I1:** `api(families=False)` (or a version whose API mounts no family router) still looks family types up: `ScrudServices._add_family_types` (`scrud_django/__init__.py`) logs an ERROR on `scrud_django.urls` per family type per catalog request; `ui.conf.ui_family_type` does the lookups and logs, then 404s; collection documents answer 200 for family types that API does not serve. `core.families.served_family_type` decides by label only; `core.urls.family_apis()` records which APIs mount a family router. The release notes say `api(families=False)` "turns them all off".
- **I2:** `core.lists.resource_envelope` → `core.urls.type_reverse` → `_family_type` reads the family tables once per row on a UI list page or embed of a type under a family stored as a `TypeFamily` resource (55 queries with 2 rows, 95 with 12; the API list is a flat 21 because its `resolver_match` carries `type_slug`).
- **M1:** since 1e6e0cd a UI page's 405 keeps the core's `Allow` (from `route_allow`, which always names OPTIONS); the page answers OPTIONS itself with 405 and `Allow: GET, HEAD`. For a family with `methods={"PUT","DELETE","OPTIONS"}`: page GET → `Allow: OPTIONS`, page OPTIONS → `Allow: GET, HEAD`, page PUT → `Allow: GET, HEAD`.
- **M2:** `docs/release-notes.md`: the UI list-page change is stated twice (Breaking, and inside the Added "Types defined through the API" bullet); the intro paragraph omits type families and the UI change; the Changed bullet says only ninja's catalog lists family types (DRF's does too); missing: core list functions (`core.lists.readable_queryset`, `listed_rows`, `list_queryset`, `core.resources.readable_queryset`) of a GET or HEAD now raise `MethodNotAllowedError` (405 with the list's `Allow`) for any type, code types included, whose `TypeOptions.methods` leave out GET; missing: the core's 405s now carry `Allow` (`MethodNotAllowedError(method, allow=...)`, sent by `load_for_read`, `destroy`, `validate_write`); `route_allow`, `shown_rows`, `prepared_copy`, `type_reverse` are not listed in Added.
- **M3:** follow-up `core-unserved-order` (`docs/follow-ups.md`) says "The UI's pages refuse it first too (`pages._allowed`)", false for GET since !39.
- **M4:** a `TypeDefinition` writer learns the count, up to 5 keys and (by probing with schemas) the content of stored resources of the type they may not read (`core/type_definitions.py` `_check_stored_resources`). By design (definition writes are administrative), undocumented.
- **M5:** collection documents (`collections-json-schema/<slug>/`, `collections-json-ld/<slug>/`, ninja `scrud_django/ninja/routers.py` `_resource_type_of_slug`, DRF `scrud_django/drf/views.py` around lines 175 and 188) answer for a family type the serving API does not serve, because `get_resource_type_for(slug)` reads any row by slug in an unversioned API.

## Global Constraints

- No status code changes except those this plan names: 405 `Allow` values on UI pages (Task 3), 404 for collection documents of family types the serving API does not serve (Task 1).
- Code types and own models answer exactly as before; an API that mounts a family router answers exactly as before (catalog, UI, collection documents, links).
- A check that decides "no family router here" reads no database and logs nothing.
- Domain decisions go in `scrud_django/core/` with a core test; ninja, DRF and the UI call them (CLAUDE.md "Architecture"). ninja and DRF stay at parity (`tests/test_front_end_parity.py` unchanged unless a parity case is added).
- Tests pass on SQLite, PostgreSQL, MySQL and MariaDB; query-count assertions compare counts between two row counts on the same database, never a hard-coded total.
- CLAUDE.md test conventions: never weaken an assertion; a changed assertion gets explicit new assertions and the commit message says why. Commit subjects end with `(#59)`.
- Run tests in the foreground; start no background processes.

## Review Focus

1. A project with two unversioned APIs, one `families=True` (`tests.family_urls`) and one `families=False` (`tests.family_off_urls`): the first still lists and serves family types (catalog, collection documents), the second neither lists, serves nor logs. (Task 1)
2. Versioned: `api(label=..., families=False)` beside a version with families, a stored family naming no `versions`: the families-off version's catalog lists none and logs nothing; the other lists them. (Task 1)
3. A UI page of a family type when the UI binds to an API that mounts a family router: unchanged (200, rows). (Task 1)
4. A UI list page of a code-family type (no stored `TypeFamily`): its query count does not grow with rows either. (Task 2)
5. A UI item page of a type whose item serves no GET: page GET, OPTIONS and an unserved method all answer 405 with the same `Allow`. (Task 3)

---

### Task 1: An API without a family router serves, lists and looks up no family type

**Files:**
- Modify: `scrud_django/core/urls.py` (new predicate), `scrud_django/core/families.py` (`serving_family_type`; a collection-document lookup), `scrud_django/__init__.py` (`_add_family_types`), `scrud_django/ui/conf.py` (`ui_family_type`), `scrud_django/core/types.py` (`_family_slug`), `scrud_django/ninja/routers.py` (`_resource_type_of_slug`), `scrud_django/drf/views.py` (the two collection-document views)
- Modify: `docs/release-notes.md` (the Breaking bullet's "`api(families=False)` turns them all off" becomes true; say collection documents 404 for family types the API does not serve), README's "Types defined through the API" if it describes `families=False` or collection documents
- Test: `tests/test_family_router.py` (catalog, collection documents on `tests.family_off_urls` beside `tests.family_urls`), `tests/test_family_versions.py` or wherever versioned family tests live (`grep -rln "families=False" tests`), `tests/test_families_core.py` (the predicate), `tests/test_family_ui.py` (the UI)

**Interfaces:**
- Produces: `core.urls.mounts_family_router(request=None, *, label) -> bool`. With a `request` resolved in a noted API (`serving_api_namespace(request)` is not `_NO_API`): whether that API key is among `family_apis()`'s namespaces. Otherwise: whether any API noted in `family_apis()` serves `label` (`label` is the version label, `None` unversioned). Reads no database.
- Produces: `core.families.serving_family_type(slug, *, request=None)`: `None` (no database read) when `mounts_family_router(request, label=serving_label())` is false; else as today.
- Produces: `core.families.collection_type_for_slug(slug, *, request) -> ResourceType | None`: the type a collection document of `slug` describes in the API serving `request`: the row `get_resource_type_for` finds when it is code-declared (`core.urls._code_declared`) or falls under no family (`family_for` is `None`); a row under a family only when `serving_family_type(slug, request=request)` returns it; else `None`. Both front ends' collection documents answer 404 for `None`.
- Produces (UI): `ui_family_type(slug, using=None)` returns `None` without a database read when the API the UI binds to mounts no family router: `ui_api()` decided (a tuple) → its namespace's last segment (or `None` for DRF's) among `family_apis()`'s namespaces; undecided (`None`) → `mounts_family_router(label=ui_label())`; `UNBOUND` → `None`.
- `_add_family_types` and `_family_slug` ask `mounts_family_router` first (`_family_slug` has no request: `mounts_family_router(label=label)`).

- [ ] **Step 1: Write the failing tests**

| Test | Setup | Assertion |
|---|---|---|
| `test_mounts_family_router_by_request_and_label` (core) | `tests.family_urls` and `tests.family_off_urls` imported | a request resolved at `/off/...` → `False`; at the family API → `True`; no request, `label=None` → `True` (some unversioned API mounts one); a label no family API notes → `False`; no queries (`django_assert_num_queries(0)`) |
| `test_the_catalog_of_an_api_without_families_lists_none_and_logs_nothing` | a family type defined through `tests.family_urls`; `GET /off/services/` with `caplog` at ERROR on `scrud_django.urls` and `CaptureQueriesContext` | 200; the type's IRI absent; no ERROR record; no query names the `TypeFamily` or `TypeDefinition` type IRI (compare the query count with and without the stored family type: equal) |
| `test_collection_documents_of_an_api_without_families_404_a_family_type` | same | `GET /off/collections-json-schema/<slug>/` and `/off/collections-json-ld/<slug>/` → 404; the same paths on the family API → 200 |
| DRF parity of the above | DRF's collection documents of a family type the DRF API serves | 200 as before (add to the parity cases only if a family case already exists there; else a DRF-marked test) |
| `test_a_versions_catalog_without_families_lists_none` | a version built with `families=False` beside one with families (reuse an existing versioned family fixture; new labels per CLAUDE.md), a stored family with no `versions` | families-off version's catalog: type absent, no ERROR; the other's: type present |
| `test_the_ui_bound_to_an_api_without_families_reads_no_family` (UI) | the UI bound (`SCRUD_UI["API_VERSION"]`) to a version built with `families=False`, beside a version with families, in a test URLconf of its own that includes the UI (follow how existing versioned UI tests build one) | the family type's page 404; no ERROR logged; no family query |

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest -q tests/test_families_core.py tests/test_family_router.py tests/test_family_ui.py -k "mounts_family_router or without_families"`
Expected: FAIL (`mounts_family_router` undefined; ERROR logged; 200 for collection documents).

- [ ] **Step 3: Implement** the interfaces above. `served_family_type` and `served_family_types` stay label-only (pure); the gate is at each caller, before any read.

- [ ] **Step 4: Run the full suite and lint**

Run: `uv run pytest -q`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`
Expected: all pass, clean.

- [ ] **Step 5: Commit**

`git commit -m "fix: an API without a family router serves, lists and looks up no family type (#59)"`; the body names the collection documents' 200 → 404 for family types the API does not serve.

---

### Task 2: A UI list of a family type makes a constant number of queries

**Files:**
- Modify: `scrud_django/core/urls.py` (`_family_type`; a memo scope), `scrud_django/core/lists.py` (`list_body` enters the scope)
- Modify: `docs/follow-ups.md` `family-request-cost` (say the per-row cost is fixed; keep the rest)
- Test: `tests/test_family_ui.py`, `tests/test_families_core.py`

**Interfaces:**
- Produces: `core.urls.family_type_memo()` — a context manager (a `ContextVar` holding a dict keyed by type IRI) inside which `_family_type`'s answer for a type is computed once; nested scopes share the outer one; outside any, `_family_type` is uncached as today. `list_body` runs its envelopes inside it.

- [ ] **Step 1: Write the failing tests**

- `test_a_ui_list_page_of_a_stored_familys_type_costs_the_same_for_2_and_12_rows`: a family stored through `POST /api/type-families/`, a type defined under it, a lister; count queries (`CaptureQueriesContext`) of `GET /<slug>/` with 2 rows and with 12 rows: equal.
- The same for a code family (`public.type_family`): equal (Review Focus 4).
- The same for an embed of that list (`render_list`, as the existing embed tests call it): equal.
- `test_family_type_memo_decides_a_type_once` (core): inside `family_type_memo()`, two `type_reverse(..., "detail", key=...)` calls of a stored family's type make the family lookup's queries once (count with one call vs two: equal); outside, as today.

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest -q tests/test_family_ui.py tests/test_families_core.py -k "costs_the_same or family_type_memo"`
Expected: FAIL (counts differ; `family_type_memo` undefined).

- [ ] **Step 3: Implement** `family_type_memo` and enter it in `list_body`. Memoize only `_family_type`'s answer (a bool per IRI), nothing that depends on the key.

- [ ] **Step 4: Run the full suite and lint** (as Task 1 Step 4).

- [ ] **Step 5: Commit**

`git commit -m "perf: a list decides once whether its type is a family's (#59)"`

---

### Task 3: A UI page's 405s name the methods the page answers

**Files:**
- Modify: `scrud_django/ui/pages.py` (`_refused`; a page-`Allow` helper beside `_allowed`)
- Modify: `docs/ui.md` (where it describes a page's 405 `Allow`)
- Test: `tests/test_family_ui.py`

**Interfaces:**
- Produces: `ui.pages._page_allow(resource_type, kind) -> tuple[str, ...]`: the methods of `PAGE_METHODS[kind]`, in that order, that the page answers otherwise than with 405 for some requester. List page: `GET`, `HEAD` when the type's list serves GET or POST (`resources.served_methods(..., item=False)`; a creator gets the withheld page), `POST` when served. Item page: `GET`, `HEAD` when the item serves GET; `PUT`, `DELETE` when served. Computed page: `GET`, `HEAD`.
- `_refused` sets every 405's `Allow` to `", ".join(_page_allow(...))` (an empty value when the page answers no method), replacing the core's. `_allowed` (the dispatch gate) and every status stay as they are: a requester without grants still gets 403 before 405.

- [ ] **Step 1: Write the failing tests**

- `test_the_405s_of_a_list_page_that_answers_no_method_agree`: family `methods={"PUT","DELETE","OPTIONS"}`; page GET, OPTIONS and PUT → 405 each, `Allow` equal across the three and equal to `""`. Replaces the page assertion of `test_the_405_of_a_list_page_keeps_the_cores_allow` (`page.headers["Allow"] == "OPTIONS"`); its API assertion (`Allow: OPTIONS`) stays. Rename it `test_the_405_of_a_list_page_names_the_pages_methods`.
- `test_the_405s_of_an_item_page_that_serves_no_get_agree` (Review Focus 5): family `methods={"POST","PUT","DELETE","OPTIONS"}`; item page GET, OPTIONS → 405, `Allow == "PUT, DELETE"` for both. Replaces `test_the_405_of_an_item_page_that_serves_no_get_keeps_the_cores_allow`'s `page.headers["Allow"] == api.headers["Allow"]` with this; keep its `"GET" not in api.headers["Allow"]`.
- A list page of a type serving `{"POST","OPTIONS"}`: OPTIONS → 405, `Allow == "GET, HEAD, POST"`.

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest -q tests/test_family_ui.py -k "405"`
Expected: FAIL (`Allow: OPTIONS`, `Allow: GET, HEAD`).

- [ ] **Step 3: Implement** `_page_allow` and use it in `_refused`.

- [ ] **Step 4: Run the full suite and lint** (as Task 1 Step 4).

- [ ] **Step 5: Commit**

`git commit -m "fix(ui): a page's 405s name the methods the page answers (#59)"`; the body says why the two `keeps_the_cores_allow` assertions change (M1: the core's `Allow` names OPTIONS, which the page refuses).

---

### Task 4: Release notes, follow-ups and README say what the stack does; the core's GET refusal is pinned

**Files:**
- Modify: `docs/release-notes.md` (M2), `docs/follow-ups.md` (`core-unserved-order`, M3), `README.md` (M4: the paragraph calling `TypeDefinition` writes administrative)
- Test: `tests/test_core_lists.py` (T3)

- [ ] **Step 1: Write the failing-or-pinning core test** (T3)

`test_readable_queryset_refuses_a_get_of_a_code_type_that_serves_none`: a code type whose `TypeOptions.methods` is `{"POST", "OPTIONS"}` (follow how `tests/test_core_lists.py` builds types and users, `user_with`):
- a lister's GET: `core.lists.readable_queryset` raises `MethodNotAllowedError` whose `answer_headers["Allow"]` equals `core.resources.route_allow(rt, item=False)` joined with `", "`; same for HEAD, and for `list_queryset` and `listed_rows`;
- a requester without the list grant: `AccessDenied` (the request check comes first);
- a POST's list validators (the `as_get` branch, as the create path calls it): no refusal.

This pins behaviour from !38; it should pass on first run. If it fails, stop and report.

- [ ] **Step 2: Edit the docs**

- Release notes (M2): the intro paragraph names type families and the UI list page; the Added "Types defined through the API" bullet points to the Breaking bullet instead of restating the list page; the Changed bullet says ninja's and DRF's catalogs list family types; Breaking gains the core list functions' 405 for a type whose `methods` leave out GET (code types included) and the core's 405s carrying `Allow`; Added lists `core.resources.route_allow`, `core.urls.type_reverse` and any other helper of the range meant as public (check `shown_rows`, `prepared_copy` docstrings; list only those documented as public or used by the front ends from outside `core`).
- `core-unserved-order` (M3): only the pages' writes are refused before the request check; describe the list page's GET as !39 left it (request check, then withheld 200 to a creator, the refusal to others, or 405).
- README (M4): one sentence that a `TypeDefinition` writer's schema change is checked against every stored resource of the type, and its refusal names how many fail and up to 5 keys, whatever the writer may read.

- [ ] **Step 3: Run the docs build, lint and the new test**

Run: `uv run --group docs sphinx-build -W -b html docs docs/_build`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q tests/test_core_lists.py`
Expected: clean; pass.

- [ ] **Step 4: Commit**

`git commit -m "docs/test: release notes, follow-ups and README match the S1 stack; pin the core's list GET refusal (#59)"`
