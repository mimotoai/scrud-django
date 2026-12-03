# API versioning: second whole-MR review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-12-01; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the two holes a second whole-MR review of `feature/api-versioning` (`19bcbe1..399ea0a`) found, and its create-path labelling and test findings.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it.

**Tech Stack:** Django, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Previous round: `docs/superpowers/plans/2026-11-30-api-versioning-mr-review-fixes.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead. Never weaken an existing assertion.
- Security over convenience: fail closed.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`).
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`; the two-app migrations check stays clean.

## Review Focus

1. A PUT through `save_checked`/`write` on a multi-table child naming a parent's key that isn't the child's own primary key — must never write another row.
2. An app serving a stored type through an unversioned legacy `api()` and a version with a different schema — refused at startup, in either build order; the same spec in both still builds; a URLconf imported again still builds.
3. A checked create whose save is wrong in ways the client can't cause — labelled the route's fault (500, logged), not the client's (400).
4. Key values a field's `to_python` accepts but the database can't (`inf`) — a 400, not a 500.
5. Nested checked creates (a create inside another create's save) — each records its own saves.

---

### Task 1: A checked update never writes another row through a parent key

**Finding (Important, `scrud_django/ninja/workflow.py` ~L397-407, the update branch of `_save_checked`):** only a create checks the keys in `values`; an update relies on scoped-rbac's `PrimaryKeyChanged`, which compares the model's own primary key only. For a multi-table child whose parent key isn't its own primary key — a child declaring its own primary key (`class Clip(Entry): code = CharField(primary_key=True)`), or the second parent of multiple inheritance — naming that parent's key (`id`, the parent link by name or attname) in `values` makes Django's `_save_parents` save the parent at that key: another row is overwritten and moved into the caller's context, and every check passes. Reproduced: a user with PUT on `Clip` in "a" only overwrote an `Entry` in "b" and moved it to "a"; the same through multiple inheritance with the second parent's key. Probes: an own-primary-key multi-table child updated naming its parent's key, and a multiple-inheritance child naming its second parent's key.

**Requirement:** an update (`instance` given) whose `values` names any key in the model's key names (`_key_names()`: `pk`, the pk's name and attname, every ancestor's pk and every parent link, by name and attname) with a value that differs from the locked row's is refused with a 400 `RequestFieldsInvalidError` keyed by the name used (message e.g. "A key cannot be changed."), before `save`, and nothing is written. A value equal to the stored one (a client echoing the key back) is accepted. Compare values prepared with the key's own field, as the create path does.

**Files:** `scrud_django/ninja/workflow.py`; test models in `tests/models.py` (a child with its own primary key, and a multiple-inheritance child — reuse existing ones if suitable); tests in `tests/test_model_workflow_write.py`; README (the update contract), `docs/release-notes.md` (Fixed (Security); Breaking for `save_checked`, a 0.18.0 API, if an update that used to succeed is now refused).

- [ ] **Step 1: Failing tests:** both probes as tests (refused 400, the other row unchanged, the caller's row unchanged, no signal); an update echoing the stored key back succeeds; an ordinary update of a plain model naming its own `id` with a different value is still refused (today's `PrimaryKeyChanged` or the new 400 — pin whichever applies and say which).
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the touched test files, then the full suite; ruff; migrations check.**
- [ ] **Step 5: Commit** (`fix: a checked update cannot write another row through a parent key`).

### Task 2: One representation per stored type, unversioned and versioned alike

**Finding (Important, `scrud_django/core/types.py` ~L483-555, `scrud_django/registration.py` ~L337-341 and ~L1300-1310, `scrud_django/checks.py` ~L1297 E016):** the comparison between an unversioned registration and a version's registration of one stored type checks hooks only, and E016 compares versions only with each other. An unversioned `api(types=[spec(T, "todos", schema_func=S_name)])` and `api(label="v2", types=[spec(T, "todos", schema_func=S_title)])` with the same hooks both build, `manage.py check` is silent, and the one `ResourceType` row ends up holding whichever schema was registered last (`register_json_schema` rewrites it): the other API then validates writes against the wrong schema (valid bodies get 400), and every worker start rewrites the row twice with a new ETag. Reproduced with a probe building both APIs. A first-pass Minor is the same gap within one label: declaring a label again with another `schema_func` rewrites the row.

**Requirement:** keep the first stored spec registered for each type IRI process-wide, with or without a label, and refuse (`ImproperlyConfigured`, before anything of the later build is registered where the build's existing order allows; name both registrations and the differing fields, as `representation_differences` gives them) a later stored spec of that IRI whose representation differs — in either order (unversioned then version, version then unversioned, and a label declared again). A spec equal in representation (a URLconf imported again, the same spec served by both) still builds. First check what happens today with two unversioned `api()` calls registering one IRI with different schemas: if that already raised before this MR, extend that rule; if it silently overwrote, decide whether to refuse it too (fail closed) and say so in the report and the release notes (Breaking, if an app that built under 0.18.0 is now refused). E016 may stay for what only the checks can see; make its docs say what the registration now refuses.

**Files:** `scrud_django/core/types.py` and/or `scrud_django/registration.py` (where the stored spec is registered — follow where hooks are already compared), `scrud_django/ninja/api.py` if the comparison belongs before registration; tests in `tests/test_versioned_registries.py` (fresh labels, reset in `finally`, as the module does); README "Versioned APIs", `docs/release-notes.md`, `docs/follow-ups.md` (close the matching first-pass item if one is recorded).

- [ ] **Step 1: Failing tests:** the probe, both build orders → `ImproperlyConfigured`, the row's schema unchanged from the first; a label declared again with another `schema_func` → refused; the same spec served unversioned and by a version → builds; a URLconf imported again → builds.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, then the full suite; ruff; `manage.py check` count.**
- [ ] **Step 5: Commit** (`fix: a stored type has one representation, versioned or not`).

### Task 3: Create-path labels and tests

**Findings (Minor, `scrud_django/ninja/workflow.py`):**
1. `_check_inserted` answers the client's "stored key" 400 whenever a named key equals the returned row's key, without checking the race's actual sign (a recorded `post_save` of that key with `created=False`). So a save that inserts a free natural key without the expected signal (`bulk_create`, a subclass instance, another database alias) gets a false 400 blaming the client and no ERROR log, where the README promises a logged `CheckedBodyMismatch` (500). Fix: answer the 400 only when such a `created=False` save was recorded; otherwise the 500. The existing race test must still pass; add tests for the `bulk_create` and subclass cases.
2. A key value `to_python` accepts but the database can't take: `inf` raises an uncaught `OverflowError` (500); `10**30` fails only at the INSERT (500). Turn the conversion's `OverflowError` into the 400; for an integer key out of the backend's range, check it against `connection.ops.integer_field_range(...)` for the field's internal type (if available) and answer the 400. Tests for both.
3. Surviving mutant: replacing `_prepared(pk, saved_pk) == key` with `True` in `_check_inserted` survives. Add the test: a create's save inserts a decoy row of the same model, then updates a stored row and returns it → refused, nothing written.
4. Surviving mutant: removing `_recorded_saves.reset(token)` in `_recording_saves` survives. Add a test that `_recorded_saves.get()` is back to its default after a write (success and refusal), and a nested-create test (a checked create inside another checked create's save) where both succeed and both record correctly.
5. `tests/test_model_workflow_write.py` ~L1860 and ~L1899: the strict xfails pinning `checked-create-mti-parent-race` have no `raises=`; add `raises=pytest.fail.Exception` (or the precise exception the assertion raises) so a setup error isn't an expected failure.

**Docs (Minor):** README, the `save_checked` docstring, release notes and follow-up `checked-create-db-filled-keys` overstate the composite-key gap: `values={"pk": (1, 2)}` is named and looked up; only naming the member fields (`a`, `b`) escapes — say exactly that. The `CheckedBodyMismatch` docstring (`scrud_django/exceptions.py` ~L1071) lists only "updated a stored row": add the no-`post_save` and other-model causes the README lists. Add one README sentence: a model whose own `save()` derives its natural key should have the route put that key in `values`, so a clash is the client's 400 rather than a 500.

**Files:** `scrud_django/ninja/workflow.py`, `scrud_django/exceptions.py`, `tests/test_model_workflow_write.py`, README, `docs/release-notes.md`, `docs/follow-ups.md`.

- [ ] **Step 1: Failing tests** for items 1-4 (items 3-4 are proven by their mutants instead, reverted); item 5's edit.
- [ ] **Step 2: Run, verify they fail (or bite under the mutant).**
- [ ] **Step 3: Implement items 1-2 and the docs.**
- [ ] **Step 4: Run the touched test file, then the full suite once with `-q` and once with `--reverse`; ruff; docs build.**
- [ ] **Step 5: Commit** (one or two commits: `fix: a create's save fault is the route's 500, a bad key value the client's 400`, `test: …`).
