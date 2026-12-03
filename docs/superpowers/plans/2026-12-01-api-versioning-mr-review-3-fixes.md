# API versioning: third review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-12-01; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the gap a third, adversarial review of `399ea0a..ea05a45` found in the one-representation check, and its minor findings in the checked-write key handling.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it.

**Tech Stack:** Django, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Previous round: `docs/superpowers/plans/2026-12-01-api-versioning-mr-review-2-fixes.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages. No absolute local paths in committed files.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead. Never weaken an existing assertion.
- Security over convenience: fail closed.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`).
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`; the two-app migrations check stays clean.

## Review Focus

1. One type IRI registered as a stored type by one API and as a computed type by another (unversioned and versioned, in either order, DRF included): refused at registration, the stored type's row and hooks unchanged.
2. A correct app built twice (a URLconf imported again, a factory called twice), including a `schema_func` that is a built-in method such as `SCHEMA.copy`: still builds.
3. Two unversioned registrations of one IRI at once, one failing: the other's claim survives.
4. A checked update echoing its own primary key in another Python type (`"7"` for 7, a UUID string): accepted, as the contract says.
5. A checked create naming `None` for a natural key: the client's 400, not a logged 500.

---

### Task 1: Computed specs claim their type IRI; a stored/computed clash is refused

**Finding (Important, `scrud_django/registration.py` ~L1400-1403 `_stored_representation`, ~L1412 `_refuse_other_representation`, ~L1479 `_claiming_representation`; `scrud_django/checks.py` ~L1321 E016):** `_stored_representation` excludes computed specs, so a computed spec under a stored type's IRI is neither checked nor recorded, yet still writes the one `ResourceType` row (`schema_func`, `context_func`, `uses_reversion=False`). Reproduced: an unversioned `api()` serving a stored spec, then `api(label=...)` serving a computed spec of the same IRI, builds without error; the row's schema becomes the computed one, so the stored type's valid bodies get `JsonValidationError` and bodies of the other schema are accepted, and revision history stops. The same with two unversioned `api()`s (stored, then computed, under one slug: the stored type's hooks are replaced by a `compute`), with the reverse order, and with DRF `registration.computed_resource_type(..., viewset_class=...)` over a version's stored type. E016 never sees it when an unversioned API is involved (it reads `built_versions()` only). This is follow-up `versioned-kind-mismatch-with-unversioned`, whose consequence was understated; README ~L1031-1034 and `docs/release-notes.md` ~L116-130 currently claim such an app is refused.

**Requirement:**
- Every json-kind, non-built-in spec records a claim on its IRI, computed as well as stored, with its kind. A later registration of the IRI whose kind differs (stored against computed) is `ImproperlyConfigured`, naming the IRI, both registrants and both kinds, whatever the registrants (two unversioned, unversioned and a version, two versions), in either order, before the later build registers anything where `api()`'s existing pre-check (`check_representations`) allows. The DRF `computed_resource_type` path, which registers without a spec when given `viewset_class`, takes part in the same claim and refusal.
- Two computed registrations of one IRI keep today's behaviour (known follow-up `versioned-computed-row-churn`): don't refuse them for differing documents in this task.
- A stored spec against a stored spec keeps the existing rule unchanged.
- **Also fix in this code (Minor, same functions):**
  - **Concurrent unversioned claims** (`_claiming_representation` ~L1498-1509): all unversioned registrations share registrant key `None`, so when one of two concurrent unversioned claims of an IRI fails, it pops `None` and deletes (or rolls back) the entry the other, successful claim relies on. A failed claim must withdraw only what it added: the entry stays while any successful unversioned claim of it holds.
  - **A built-in bound method built again** (`_same_argument` ~L1352-1375): `schema_func=SCHEMA.copy` (same method of the same object) is refused as another representation, because `_same_hook_code` needs `__code__`. A callable without `__code__` that has a `__self__` (a built-in method) is the same when `==` says so (Python's bound built-in method equality: same function, same `__self__` by identity), as `_same_hook_values` already does. This was accepted in 0.18.0 between unversioned registrations.
- **Docs:** README "Versioned APIs" (the one-representation paragraph and the E016 sentence ~L1031-1034), the `check_representations` / E016 docstrings, `docs/release-notes.md` (extend the one-representation Breaking entry: stored and computed of one IRI are refused, two unversioned `api()`s included, which 0.18.0 built with the stored type's schema and hooks replaced), close `versioned-kind-mismatch-with-unversioned` in `docs/follow-ups.md` the way the file closes entries. Add one sentence where functions are "compared by value": a function's module globals (and anything it reads at call time, such as settings) are not compared, so the same function executed again under other globals counts as the same.

**Files:** `scrud_django/registration.py`, possibly `scrud_django/ninja/api.py` (the pre-check call) and `scrud_django/checks.py` (docstring); tests in `tests/test_versioned_registries.py` (fresh IRIs and labels, reset in `finally`, as the module does); README, `docs/release-notes.md`, `docs/follow-ups.md`, `CLAUDE.md` (its "Architecture" sentence on one representation per stored type and E016).

- [ ] **Step 1: Failing tests:**
  - unversioned stored then version computed, same IRI → `ImproperlyConfigured`; the row's schema, `uses_reversion` and the unversioned hooks unchanged;
  - version computed then unversioned stored → `ImproperlyConfigured`;
  - two unversioned `api()`s, stored then computed, one slug → `ImproperlyConfigured`, hooks not replaced;
  - two versions, stored then computed → `ImproperlyConfigured` at registration;
  - DRF `computed_resource_type(..., viewset_class=...)` over a stored registration → `ImproperlyConfigured`;
  - two computed registrations of one IRI with different documents → still build (pins the deferred rule);
  - concurrent unversioned claims, the first failing after the second claimed (block the first inside its registration, as the review probe did) → the entry survives and a version with a different schema is then refused;
  - `schema_func=SCHEMA.copy` built twice (unversioned twice; unversioned then a version) → builds; a different dict's `.copy` → refused.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, then the full suite; ruff; `manage.py check` count.**
- [ ] **Step 5: Commit** (`fix: one type IRI is stored or computed, not both`).

### Task 2: Checked-write key labels and docs

**Findings (Minor, `scrud_django/ninja/workflow.py`):**
1. **An echoed own primary key in another Python type is refused after the save** (~L618-660 `_refuse_changed_keys`, ~L645): the check compares values prepared by the field and accepts `{"id": "7"}` for a row with id 7 (or a UUID primary key echoed as its string), but the values applied keep the client's form, so scoped-rbac's `PrimaryKeyChanged` (which compares raw Python values after `save()`) refuses it after the UPDATE ran: a valid echo gets a 400 and synchronous `post_save` receivers have already fired. Fix: once `_refuse_changed_keys` accepts, apply each echoed key with the stored row's value (`current`'s attribute), so the save and the post-save check see the stored value.
2. **A `None` natural key on a create is a logged 500** (~L584 `if value is None: continue` in `_named_keys`): `None` is skipped as "the database assigns it" even when nothing does. `{"slug": None}` on a natural-key model, or `{"slug": "x", "pk": None}` (Django applies `pk` after the fields), passes every pre-save check and ends as `CheckedBodyMismatch` (500, ERROR log). Fix: skip a `None` only for a key whose chain root is database-assigned (the `AutoField` family); any other named key with `None` is the 400 with the existing invalid-key message, before any lookup or save.
3. **Docs only** (README "hand-written routes" contract, the `_check_inserted` docstring ~L665-713, `CheckedBodyMismatch` docstring if it repeats the claim):
   - A `save` that inserts the named key by a means that sends no `post_save` (`bulk_create`, raw SQL, a nested checked create of the same model) **and then saves it again** cannot be told apart from the race inside the transaction, and gets the client's "stored key" 400, not the logged 500. Remove or qualify "even at the key `values` names" accordingly. Do not change the code: the race test simulates the race the same way.
   - The README warning "never let a create's `save` set a parent link" applies to updates too: an update's `save` that sets a parent key or link itself writes another row, and no check reads it. Say so, and extend follow-up `checked-create-mti-parent-race`'s text to name the update case.
4. **New follow-up** in `docs/follow-ups.md`, `checked-write-key-validators`: only the integer column range of a key is checked; a natural key longer than its `max_length` (or a decimal key over its precision) is looked up, then fails at the INSERT on PostgreSQL and MySQL strict mode (a 500), and is stored as given on SQLite. Suggested fix: run the target field's validators on the prepared key and answer the invalid-key 400. Test sketch for later: a `CharField(max_length=N, primary_key=True)` model, create with N+1 characters → 400 on every backend.

**Files:** `scrud_django/ninja/workflow.py`, `scrud_django/exceptions.py` (only if its docstring repeats the claim), `tests/test_model_workflow_write.py`, README, `docs/release-notes.md` (Changed or Fixed: the echo is accepted; a `None` natural key is a 400), `docs/follow-ups.md`.

- [ ] **Step 1: Failing tests:**
  - a checked update of a plain auto-pk model echoing `{"id": str(pk)}` → accepted, the other values saved, no `PrimaryKeyChanged`; the same for a UUID-primary-key governed model if the test models have one (add one to `tests/models.py` if none exists and it fits the module's patterns); an echo with a different value is still the 400;
  - a checked create on a natural-key model with `{"<key>": None}` → `RequestFieldsInvalidError` keyed by the key, nothing written, no ERROR log; with `{"<key>": "x", "pk": None}` → the 400; an auto-pk model with `{"id": None}` → still creates.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement items 1-2 and the docs (items 3-4).**
- [ ] **Step 4: Run the touched test file, then the full suite once with `-q` and once with `--reverse`; ruff; docs build.**
- [ ] **Step 5: Commit** (`fix: a checked write accepts an echoed key in any form, refuses a None natural key`).
