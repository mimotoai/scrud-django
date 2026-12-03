# API versioning: whole-MR review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-11-30; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the two holes and four test gaps a whole-MR review of `feature/api-versioning` (`19bcbe1..7760fa2`) found, before the maintainer's next look.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it.

**Tech Stack:** Django, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Earlier rounds: `docs/superpowers/plans/2026-11-25-api-versioning-review-fixes.md`, `…-review-round-2.md`, `2026-11-30-api-versioning-review-round-3.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead. Never weaken an existing assertion.
- Security over convenience: fail closed.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`).
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`.

## Review Focus

1. A hand-written route passing a client body (with an `id`) straight into `write(instance=None, values=…)` — must never update an existing row.
2. A model with a natural, client-chosen primary key (a `CharField(primary_key=True)`) created through `write` — a new key must still create.
3. A versioned own-model PUT or DELETE on a row moved to another context between load and lock — refused, as the unversioned README router already is.
4. A superuser writing or deleting a row stored in the reserved context through `write`/`delete`.
5. An app whose `SCRUD_UI` is not a mapping — the UI binds to no API, and `manage.py check` reports E003.

---

### Task 1: A checked create never updates an existing row

**Finding (Important, `scrud_django/ninja/workflow.py` ~L290-351, the create branch of `_save_checked`, reached from `write` and `save_checked` with `instance=None`):** a `values` carrying an existing row's primary key, with the usual `save=lambda: Model(**values).save()`, updates that row: Django's `save()` on an instance whose pk is set updates when the row exists. The PUT object check, the readability check and the transition check from its stored state never run, and `scrud_post_save` reports a CREATE. Reproduced: a user with POST in "a" only overwrote a post stored in "b" through `V0_POST_WORKFLOW.write` (`tests/versioned_fixtures.py`'s `_v0_workflow()`), the row ending `title="pwned"`, `rbac_context="a"`, no new row.

**Requirement:** a checked create (`instance=None`) whose save would touch an existing row is refused, and nothing is written. A create of a model whose primary key the client chooses (a natural key) still creates when the key is new. Decide the refusal both ways: (a) before `save`, when `values` names the primary key (by field name, `attname` or `pk`) and a row with it exists — looked up with `select_for_update` on the write's database, so a concurrent delete or move can't slip past; (b) after `save`, that the saved object was inserted, not updated (e.g. the `created` flag of Django's `post_save` for that object in the write's transaction, or an equivalent that does not depend on how `save` was written) — so a row inserted concurrently between (a) and `save`, or a `save` that ignores `values`, is still refused and rolled back. Choose the error: an existing scrud exception that answers a 4xx a client can act on (look in `scrud_django/exceptions.py` and how `write`'s other refusals answer), not a 500; name the choice and its status code in the report.

**Files:** `scrud_django/ninja/workflow.py`; tests in `tests/test_model_workflow_write.py` (and `tests/test_versioned_workflow.py` if the reproduction's fixtures live there); `README.md` (the `write` / `save_checked` contract), `docs/release-notes.md` (`## Unreleased`, Fixed (Security)).

- [ ] **Step 1: Failing tests:** the reproduction above (refused, the stored row unchanged, no signal, nothing new); the same through `save_checked(instance=None, …)`; a `save` that ignores `values` and updates an existing row by its own means (refused after save, rolled back); a natural-key model created with a new key (succeeds) — use an existing test model with a non-auto primary key if one exists, else say in the report how you covered it.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement (a) and (b).**
- [ ] **Step 4: Run the touched test files, then the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: a checked create never updates an existing row`).

### Task 2: The README's versioned router checks the stored row

**Finding (Important, `tests/versioned.py` ~L343-358 `replace_row`, shown from `README.md` ~L803 "complete, tested"):** the versioned own-model router's PUT calls `workflow.save_checked(…)` without `check_stored=`, so a row moved to another context between its load and the lock is written with the load's object check. Reproduced: a user with PUT in "a" only sent `PUT /v1/posts/<pk>/` after the row moved to "b"; 200, and the row is back in "a". `docs/follow-ups.md` (`own-model-load-to-lock-race`, under Done) says routers that pass `check_stored=` close it; the README's own versioned router doesn't.

**Files:** `tests/versioned.py` (every write route of the versioned own-model router: PUT, and DELETE if it has one; the legacy `/v0` routes use `write`/`delete`, which check the locked row already — confirm), `README.md` (the shown code stays in step; `tests/test_readme_versioned.py` pins it), tests in `tests/test_versioned_workflow.py`.

- [ ] **Step 1: Failing test:** the moved-row PUT above answers the refusal the unversioned README router answers for the same race (find its test in `tests/test_ninja_own_models.py` and match status and body), and the row stays in "b". Same for DELETE if the router has one.
- [ ] **Step 2: Run, verify it fails.**
- [ ] **Step 3: Pass `check_stored=` with the router's stored check** (as `tests/own_models.py`'s `stored_check(request)` does, reading contexts through `contexts_of`), in the router and the README.
- [ ] **Step 4: Run `tests/test_versioned_workflow.py`, `tests/test_readme_versioned.py`, then the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: the versioned README router checks the stored row`).

### Task 3: Tests for four untested guards

**Findings (Important, test gaps; mutation testing showed each guard can be removed with the suite still green):**
1. `ModelWorkflow._stored_check`'s reserved-context branch (`scrud_django/ninja/workflow.py` ~L698, `access.stored_in_reserved_context(stored)` → `ObjectNotFound`) never decides a test: the existing test's user can't read the reserved context anyway. Test a superuser `write` (update) and `delete` of a row stored in the reserved context → not found (404), row unchanged.
2. `ModelWorkflow.delete`'s request-level RBAC check before any lookup (`workflow.py` ~L748) is untested (the same mutant for `write` is killed). Test: a user with no DELETE grant deleting a row that doesn't exist (or is gone) gets the 403 refusal, not 404.
3. The non-mapping `SCRUD_UI` test (`tests/test_versioned_ui.py` ~L409, `scrud_django/ui/conf.py` ~L148) runs on a URLconf that is already ambiguous, so a mutant returning `None` ("undecided") instead of `UNBOUND` survives. Run it on a URLconf with a single unversioned API (where "undecided" would bind) and assert `UNBOUND`.
4. `scrud_django_ui.E003` is only tested by calling `check_ui_api_version` directly; deleting its registration (`scrud_django/ui/apps.py` ~L43) survives. Add a test through `django.core.checks.run_checks()` (with the right tags, as the E014–E019 tests do) that E003 appears.

**Files:** tests only (`tests/test_model_workflow_write.py`, `tests/test_versioned_ui.py`, or where the neighbouring tests live), plus a small URLconf fixture if needed. If a test exposes a real bug, stop and report it (NEEDS_CONTEXT) rather than fixing code.

- [ ] **Step 1: Write the four tests.**
- [ ] **Step 2: Prove each bites:** temporarily remove the guard (or make the mutant) and show the test fails; revert. Record the evidence.
- [ ] **Step 3: Run the touched files, then the full suite; ruff.**
- [ ] **Step 4: Commit** (`test: pin the reserved-context, delete-request, SCRUD_UI and E003 guards`).
