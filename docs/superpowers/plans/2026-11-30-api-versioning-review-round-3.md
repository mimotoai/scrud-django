# API versioning: review round 3 fixes Implementation Plan

> Historical: this file records the work as planned on 2026-11-30; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close every finding of the maintainer's third review of `feature/api-versioning` (review of `f4de039`): four "should fix" items, three doc corrections and eight nits.

**Architecture:** Targeted fixes in the existing modules; no new subsystems. Every
code fix gets a test that fails before it.

**Tech Stack:** Django, django-ninja 1.7.3, scoped-rbac, pydantic v2, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md`
(approved). Earlier fix rounds: `docs/superpowers/plans/2026-11-25-api-versioning-review-fixes.md`,
`docs/superpowers/plans/2026-11-25-api-versioning-review-round-2.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages.
- Keep the existing commit author identity; never rewrite history, never force-push.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider` (uv cannot open its cache in the sandbox). Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- Each code fix starts with a test that fails before the fix (TDD); no existing assertion is weakened without an explicit replacement and a reason in the commit message.
- Security over convenience: where a hook, a check or an authorization can be missing or swapped, fail closed (refuse or raise).
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`).
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`.
- The new warning id is `scrud_django.W011` (`W010` is the outbox's).

## Review Focus

1. Two declarations of one label whose hooks close over values that are `==` but of different types (`1`/`True`, `0`/`0.0`/`False`, `frozenset`/`set`) — the second must be refused, never swap in.
2. A router factory that builds the label being built again (nested `api(label=L)`), failing or not — the outer build's registrations must survive whole.
3. A pydantic model that refers to itself directly (`child: "Node | None"`) — no false E018.
4. `manage.py check` / a `django_db` test on PostgreSQL inside `atomic` with a document callable that hits a missing table — W011, and the connection still usable.
5. An app upgrading from 0.18.0 reading the release notes — every visible behaviour change appears under Breaking.

---

### Task 1: Hooks and governance compared type-strictly

**Finding (should fix, `core/types.py:536`, comparison at L356):** `_same_hook_values` compares closure cells, `__defaults__`, `__kwdefaults__` and a bound method's `__self__` with `==`. `1 == True`, `0 == 0.0 == False` and `frozenset({"a"}) == {"a"}` pass, so a second build of a label with `make_guard(True)` is accepted after `make_guard(1)` and its options replace the first's for every route of the label (a refused PUT becomes 200). `_same_registration` (`core/transitions.py:402`, governance) and E016 (`registration.py:1323`) use the same comparison through `_same_hook_code`.

**Files:** `scrud_django/core/types.py`; tests in `tests/test_versioned_registries.py` (and `tests/test_versioned_workflow.py` for governance).

**Interfaces:** Produces `core.types._same_value(old, new) -> bool`, used by `_same_hook_values` for cells, defaults, kwdefaults and a bound method's `__self__`.

- [ ] **Step 1: Failing tests.**
  - The reviewer's reproduction: `def make_guard(allowed): return lambda r, t, b, c: r.method == "POST" or allowed`; build `api(label=<fresh>, …)` serving one slug/IRI with `make_guard(1)`, then again with `make_guard(True)` → `ImproperlyConfigured`; the first API's guarded PUT still answers 403.
  - Unit tests of `_same_hook_values` on closures over: `1`/`True`, `0`/`0.0`, `0`/`False`, `frozenset({"a"})`/`{"a"}`, `(1,)`/`(True,)`, `frozenset({1})`/`frozenset({True})`, `-0.0`/`0.0` → not the same; `__defaults__` `(1,)`/`(True,)` → not the same; equal values of the same types (including nested tuples, a `float("nan")` in each) → the same.
  - A bound method on two objects equal by `__eq__` but of different types → not the same.
  - Governance: a version registered again with a `contexts_for` closing over `1`, then `True` → `ImproperlyConfigured`.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement `_same_value(old, new) -> bool`:** `old is new`, else `type(old) is type(new)` and: for `tuple`/`list`, the same length and every pair `_same_value`; for `frozenset`/`set`, the same length and every element of one has a `_same_value` partner in the other; for `dict`, the same keys (type-strict) and `_same_value` values; for `float`, `old.hex() == new.hex()` (tells `-0.0` from `0.0`, equal NaNs equal); otherwise `bool(old == new)`. Use it in `_same_hook_values` for `_cells`, `__defaults__`, `__kwdefaults__` and `__self__` (a `None` defaults pair stays the same). Update its docstring (and `_same_registration`'s) to say values are compared type-strictly.
- [ ] **Step 4: Run the new tests and the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: compare hooks' closed-over values type-strictly`).

### Task 2: A label's build never wipes itself; no nested build of a label

**Finding (should fix, `ninja/api.py:457`):** `_reset_version` runs in production when a label's first build fails, though five docstrings call it test-only. `building_version` is re-entrant, so a router factory that catches a failing inner `api(label=L)` resets all of `L`, including the outer build's registrations; the outer build then declares `L` and its routes answer 500 (`LookupError`), and could fail open if a weaker unversioned registration came later. Restoring the earlier `ApiVersion` (L458-459) has no test.

**Ruling (recorded for the reviewer):** a build of label `L` started while the same thread is already building `L` is refused with `ImproperlyConfigured` before anything is checked or registered (it names the label; nothing is reset). So only the outermost build of a label ever resets, and a nested build cannot register a served set other than the outer one's. `_reset_version` (the test helper) still takes the lock; the failure path calls an internal forget that does not re-enter `building_version`.

**Files:** `scrud_django/ninja/versions.py` (`building_version`), `scrud_django/ninja/api.py`; docstrings in `scrud_django/__init__.py:112`, `core/documents.py:55`, `core/transitions.py:460`, `core/types.py:710`, `core/versions.py:201`, `ninja/versions.py:533`, `ninja/api.py:609`; tests in `tests/test_versioned_registries.py`; `README.md` and `docs/release-notes.md` where the build/declaration rules are described.

- [ ] **Step 1: Failing tests.**
  - A version whose router factory calls `api(label=<same label>, …)` (inside `pytest.raises` in the factory, so the outer build continues) → the inner call raises `ImproperlyConfigured` naming the label; the outer build completes and its route answers 200 (no `LookupError`), and `type_options(<iri>, label=L)` returns the outer's options.
  - A first build of a label that fails (a router factory raising) after `register_version` was called earlier for that label with another `ApiVersion` → the earlier `ApiVersion` is registered again afterwards (pins L458-459).
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement** the nested-build refusal (per-label owning thread tracked beside the lock) and the non-re-entrant forget on the failure path. Rewrite the docstrings: the reset runs for tests, and when a label's first build fails.
- [ ] **Step 4: Run the new tests, `tests/test_versioned_*.py`, then the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: refuse a nested build of a label; reset only the outermost failed build`).

### Task 3: E018 walker tests and fixes; W011 under a savepoint

**Findings:**
- (should fix, `checks.py:1101`, `:1020`) Neither `$ref` cycle guard has a test: removing `and ref not in seen` in `_subschemas`, or passing `seen` for `refs` at L960, or removing `_json_types`' guard, passes all of `tests/test_versioned_rbac.py`.
- (should fix, `checks.py:1130`) A `DatabaseError` from a document callable inside `atomic` on PostgreSQL leaves the transaction aborted; the next query fails.
- (nit, `checks.py:999`) A `false` schema reads as "admits anything": `rbac_context: false` and `anyOf: [false, false]` read as anything; `allOf: [false, {"type": "string"}]` reads as `string`. It admits nothing.
- (nit) Untested: RFC 6901 `~01` order (`checks.py:1072`, must decode to `~1`, not `/`), `enum: [true, false]` (`:981`, `boolean`), `allOf: 3` (`:1022`, ignored), `#/allOf/00` (`:1061`, a leading-zero index resolves to nothing → E018 "unreadable").
- (nit) `items` and `additionalProperties` are not walked: say so in the E018 docs.

**Files:** `scrud_django/checks.py`; tests in `tests/test_versioned_rbac.py`; `README.md` (E018 section, ~L857-871); `docs/release-notes.md` if it describes E018's reading.

- [ ] **Step 1: Failing/pinning tests.**
  - `class Node(BaseModel): rbac_context: str; child: "Node | None" = None` served by two versions alike → no E018 (fails with the `_subschemas` guard removed).
  - An `rbac_context` whose own `$ref` is cyclic (`{"$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}}}`) → no crash, no false E018 from the backstop (fails with `_json_types`' guard removed).
  - `false` schemas: `rbac_context: false`, `anyOf: [false, false]`, `allOf: [false, {"type": "string"}]` each read as admitting nothing (compare as such against a version where it is `string`: an E018).
  - `~01` → `~1`; `enum: [true, false]` → boolean; `allOf: 3` → ignored; `#/allOf/00` → E018 unreadable.
  - W011 inside `atomic`: in a `django_db` test (it runs in a transaction), a document callable running `SELECT * FROM no_such_table` through `connection.cursor()` → W011, and a query after the checks succeeds. (It fails on PostgreSQL before the fix; on SQLite it pins the behaviour.)
- [ ] **Step 2: Run, verify the guard tests fail with the guards removed** (temporarily, not committed) and the `false` tests fail as is.
- [ ] **Step 3: Implement:** a `false` (sub)schema admits nothing in `_json_types`; the document callable is called inside `transaction.atomic()` (default database; say in the W011 docstring and README that a callable querying another database alias is not wrapped). Document in the E018 README text that `items` and `additionalProperties` are not walked.
- [ ] **Step 4: Run `tests/test_versioned_rbac.py`, then the full suite; ruff.** If a PostgreSQL container is available at `127.0.0.1:55432`, run the W011 test there too.
- [ ] **Step 5: Commit** (one or two commits: `test: pin E018's $ref cycle guards and walker edges`, `fix: E018 reads a false schema as admitting nothing; W011 under a savepoint`).

### Task 4: Docs corrections and the stored-check example

**Findings:**
- (`README.md:950`, `docs/release-notes.md:127-128`) `type_options` raises `LookupError` less often than stated: inside a version a miss falls back to the unversioned registration, a built-in type gets `TypeOptions()`, and only a non-built-in IRI neither the version nor any unversioned API registered raises. Align with the docstring (`core/types.py:574-578`) and `README.md:944`.
- (`docs/follow-ups.md:2939`) `e018-cross-reference-walk` is open ("Not fixed") but under `# Done` (L2446): move it before `# Decided` (L2083), drop the double blank line, and say a plain DAG (one submodel used through two fields per level) also doubles per level (width 2, depth 18: 1.2 s), so "ordinary models … unaffected" is wrong.
- (`docs/release-notes.md:295`) Add a one-line Breaking entry pointing at the Fixed (Security) create-recheck entry, naming both effects: own-model creates that succeeded return 403 until a grant exists in the context the row lands in; for a model with no `rbac_context`/`rbac_contexts`, a `contexts_for` giving `[]` lets only a superuser create.
- (nit, `README.md:332`) the non-`str` `contexts_for` `TypeError` "on a delete" holds for `ModelWorkflow.delete` only (not `delete_checked` with the README's `stored_check`, nor a plain `.delete()`).
- (nit) The `stored_check` example hard-codes `access.object_contexts(stored)` (`README.md:424`, `tests/own_models.py:91`, `demo/articles/api.py:89`): use the governing `contexts_for` read through `core.transitions.contexts_of`, as `ModelWorkflow._stored_check` (`ninja/workflow.py:686`) does, in all three; keep `tests/own_models.py` and the demo working (run their tests).
- (nit) The Breaking entry for the plain-`.save()` `TypeError` overstates the change: a bare `None`, an int or a model instance already raised in 0.18.0 (`list(x)`). New: a list holding a non-`str` item (logged before, now raised), bytes (split into ints before), a bare `str` (split into characters before, now one context).
- (nit) `CLAUDE.md`: note the test rule — a test URLconf declaring a label differently needs its own label, or `_reset_version` (as `README.md:732` says).
- (nit) `docs/superpowers/plans/2026-11-25-api-versioning-review-round-2.md:93, 95, 97, 113` say `W010`; the code uses `W011`.

**Files:** `README.md`, `docs/release-notes.md`, `docs/follow-ups.md`, `CLAUDE.md`, `tests/own_models.py`, `demo/articles/api.py`, the round-2 plan.

- [ ] **Step 1:** Make each correction; for the `stored_check` example, run the tests that use `tests/own_models.py` and the demo's tests.
- [ ] **Step 2:** Run the full suite; ruff; the Sphinx `-W` build if the docs build includes the README.
- [ ] **Step 3: Commit** (`docs: round-3 review corrections`; the example change may be its own commit).
