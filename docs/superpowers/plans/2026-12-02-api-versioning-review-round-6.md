# API versioning: round-6 review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-12-02; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Address the round-6 review of `f4a0781`: the exponential cost of comparing nested values, a `partial` subclass's own state, lazy objects and hidden C state reopening the `InitVar` swap, a wrong exception name in the docs, unpinned guards and nits.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead (the reviewer names the mutation for most).

**Tech Stack:** Django 5.2, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Previous round: `docs/superpowers/plans/2026-12-02-api-versioning-review-round-5.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages. No absolute local paths in committed files.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead (say which mutation in the report). Never weaken an existing assertion; if a fail-closed change flips an assertion this MR added, say so in the commit message and report.
- Security over convenience: fail closed. When in doubt between a false refusal (another representation, at the URLconf's import) and a false acceptance (a hook swapped silently), choose the refusal.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`). Every doc claim must be true of the code; the maintainer checks them line by line.
- Tests must not depend on timing: bound work with a call counter or a depth that cannot finish under exponential cost, never a wall-clock threshold.
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`; the two-app migrations check stays clean; Sphinx `-W` stays clean.

## Review Focus

1. Deep or shared values (a nested frozen or slots dataclass chain of depth 30, a binary tree, a tuple DAG `t = (t, t)` of depth 30) compare in time linear in the number of distinct pairs, and a registration holding `_OPTIONS_LOCK` never stalls on them.
2. A URLconf imported again with ordinary values (dataclasses, `partial`s, lazy objects built alike, Enum, Decimal, datetime) still builds.
3. A hook swapped through a wrapper (`SimpleLazyObject`, a `partial` subclass carrying state, a dataclass over a C type) is refused.
4. No comparison path raises an `Exception` out of `api()` or `check_representations`.
5. Every mutant the reviewer listed is killed by a test.

## Rulings

- **Exponential cost (`core/types.py:416`):** memoize per outermost `_same_value` call: a pair `(old, new)` already found the same is not compared again. The memo is keyed by `(id(old), id(new))` and holds references to both objects for the duration of the outermost call (an id is never reused while it is in the memo, so a value built on the fly, e.g. by a descriptor, cannot alias a freed one). Only completed results are memoized (an in-progress pair is not assumed the same: two distinct self-referring values stay not the same, as documented). The memo is per call and per thread or context (a `contextvars.ContextVar`, or an argument threaded through), never module-global state that outlives the call. Keep the field-by-field comparison of a dataclass (it reads past a `__getattribute__` of the value's own); the memo makes the second visit free.
- **`partial` subclass state (`registration.py:1561`):** `_compared_argument` also requires `_same_state(value, other)` for partials, as `_same_factory` does.
- **Lazy objects (`core/types.py:466`):** a `django.utils.functional.LazyObject` (classified by its own type, any subclass) is the same as another of the same exact type when both, evaluated, wrap values that are the same type-strictly (`_same_value` of their wrapped values, read from the instance `__dict__`'s `_wrapped`, not through the proxy). Evaluate an unevaluated one through `LazyObject`'s own `_setup` (its own `==` evaluated both already, so this runs nothing new); an exception while evaluating means not the same. `settings` and other shared lazy objects are the same object and short-circuit on `is`. `core/types.py` may import `django.utils.functional` (Django is a hard dependency).
- **Hidden C state (`core/types.py:371`, first case):** a dataclass or other structurally compared class that is not itself structural no longer skips the members of `_HELD_MEMBERS` classes in its MRO (a dataclass over `functools.partial` compares the partial's function, arguments and keywords). A dataclass whose MRO has a built-in base whose state is not member descriptors (`bytearray`, `array.array`, `datetime.date`) is also compared by that base's own `__eq__` called directly (`base.__eq__(old, new) is True`); if no reliable test for such a base exists, fail closed for it (not the same unless the same object). The implementer picks the detection, tests `bytearray`, `array.array` and `datetime.date` swaps and their equal rebuilt companions, and says which detection in the report.
- **Other hidden state (`core/types.py:371`, other cases)** — state held outside the object, a function's `__globals__`, a classmethod bound to a class whose metaclass `__eq__` lies, a metaclass `__getattribute__` hiding `__dataclass_fields__`: not fixed this round. The docstring says such state "is not compared" (follow-up `same-value-equality-fallback`), and the follow-up lists each.
- **`same-value-equality-fallback` follow-up:** list proxies and wrappers as the way past the instance-state comparison, and the reviewer's proved cases: a pydantic `BaseModel` with an `Any` field or a private attribute (`1` against `True`), a Django model instance with the same pk and another field, datetimes at the same instant in another timezone or `fold`, `memoryview(b"x")` against `memoryview(bytearray(b"x"))`, a callable object compared by its own `==` as an argument (a dataclass factory with `flag=1` against `flag=True`), and the hidden-state cases above.
- **Router case (`README.md:627`, `ninja/workflow.py:786-789`):** the reviewer's wording: a create whose instance a router sends to another alias gets scoped-rbac's `ImproperlyConfigured` (the save cannot be checked or rolled back), a 500, before the workflow's own check; `CheckedBodyMismatch` is for a save that returns a row of `db` it did not insert there. Add the test that keeps both texts honest.

---

### Task 1: `_same_value` compares each pair once

**Finding (`scrud_django/core/types.py:416`, Should fix):** a dataclass is compared field by field, then by `_same_state`, which holds the same field values: each level compares its child twice, O(2^depth) for a chain `N(N(N(...1)))` of a frozen (or slots) dataclass `N(child)` built twice (depth 20 about 13 s), about 4^depth for a binary tree; a tuple DAG of depth 22 already took about 11 s before this round. End to end, `register_type_options(iri, TypeOptions(checks=(tree(21).check,)), slug=..., label=...)` twice held `_OPTIONS_LOCK` for 26 s.

**Requirement:** the memo in the Rulings. Release notes: the "Hooks are compared type-strictly" entry's sentence that a comparison "never ends" only for two distinct self-referring values must be true afterwards (nested and shared values compare in time linear in their distinct pairs).

**Files:** `scrud_django/core/types.py`; tests beside the existing `_same_value` tests in `tests/test_versioned_registries.py`; `docs/release-notes.md`.

- [ ] **Step 1: Failing tests:** a depth-30 chain of a frozen dataclass `N(child)` and of a slots dataclass, built twice, compared `True` and a depth-30 chain differing only at the leaf (`1` against `True`) compared `False`, with the number of `_same` calls bounded linearly (count by wrapping `scrud_django.core.types._same` with `monkeypatch`, e.g. at most `20 * depth`); a binary tree of depth 12 and a tuple DAG `t = (t, t)` of depth 30 likewise bounded; and the end-to-end case: `register_type_options` of a type with `TypeOptions(checks=(tree(14).check,))` under one label twice succeeds with a bounded call count. Each fails (exceeds the bound) before the fix.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement the memo; update the release notes sentence.**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, `tests/test_type_registration.py`, `tests/test_type_specs.py`, then the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: _same_value compares each pair of values once`).

### Task 2: `_same_value`: lazy objects, hidden C state, pins and docs

**Findings (`scrud_django/core/types.py`):**
1. **`:466` (Should fix):** `SimpleLazyObject(lambda: RoleGuard("anyone"))` against `SimpleLazyObject(lambda: RoleGuard("admin"))` is the same (its `==` forwards to the dataclass's `__eq__`, `() == ()`); end to end a hook closing over the lazy guard swaps. Fix per the Rulings. The round-5 test that a `SimpleLazyObject` built again is the same must still pass. Release notes (around L466) must stop presenting "compared by its own `==`" for lazy objects.
2. **`:371` (Docs, first case a fix):** per the Rulings: `@dataclass(init=False) class PGuard(functools.partial)`, `PGuard(role_is, "anyone")` against `PGuard(role_is, "admin")`, is the same today; likewise a dataclass over `bytearray`, `array.array` or `datetime.date`. Fix per the Rulings, with equal rebuilt companions that stay the same. Reword the docstring: "state a class hides from those reads is not compared (follow-up `same-value-equality-fallback`)".
3. **Mutant pins (`:585` Tests):** each must be killed by a new test:
   - L585, an unset slot skipped instead of `_EMPTY`: a slots guard with `allow="x"` (`deny` unset) against one with `deny="x"` (`allow` unset) is not the same.
   - L430, a tuple read through its own `__iter__`: `class T(tuple): __iter__ = lambda s: iter(())`, `T((1,))` against `T((True,))` is not the same.
   - L440, a set/frozenset read through its own `__iter__`: the same with a frozenset subclass, `{1}` against `{True}`.
   - L640, `_same_factory` without `_same_state` for partials: a `defaultdict` whose factory is a partial subclass with another `.extra` attribute is not the same.
4. **Nit (`:559`):** the `_slot_values` docstring says `__slots__` must be "a `str`, tuple, list or dict"; `_declared_slots` also accepts a set and a frozenset.
5. **Follow-up `same-value-equality-fallback`** in `docs/follow-ups.md`: extend per the Rulings.

**Files:** `scrud_django/core/types.py`; tests beside the existing `_same_value` tests in `tests/test_versioned_registries.py` (an end-to-end case through `api(label=...)` built twice for item 1 and for the `partial`-dataclass case of item 2, as the round-5 `RoleGuard` test does); `docs/release-notes.md`; `docs/follow-ups.md`.

- [ ] **Step 1: Failing tests** for items 1-2 (each swap fails today; equal-rebuilt companions pass before and after), and the item-3 pins (proven by their mutations).
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement; update the docstrings, release notes and follow-up.**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, `tests/test_type_registration.py`, `tests/test_type_specs.py`, then the full suite; ruff.**
- [ ] **Step 5: Commit** (one or two commits: fix, then docs if separate).

### Task 3: Registration: a `partial` subclass's state, contained comparisons, pending-entry pins

**Findings (`scrud_django/registration.py`):**
1. **`:1561` (Should fix):** `_compared_argument`'s partial branch compares function, arguments and keywords but not the instance's own state. Repro: `class Schema(functools.partial): def __call__(self, *a, **k): return schema_requiring(self.required)`; `a = Schema(f); a.required = "name"`; `b = Schema(f); b.required = "title"`; `_same_argument(a, b)` is True. End to end: `api(types=[json_resource_type_spec(iri, "stateful", schema_func=a)])`, then `api(label="stateful-v", types=[... schema_func=b])` is accepted and rewrites the stored schema from `["name"]` to `["title"]`. Fix per the Rulings; test both the direct and the end-to-end case. The `_same_argument` docstring and the release notes (around L183) say a partial's own state counts.
2. **Nit (`:1503-1505`):** `document_media_type` and `kind` are compared outside any `try`: a `str` subclass whose `__ne__` raises passes the `DOCUMENT_MEDIA_TYPES` check and escapes with `ValueError`, while the docstring says "it raises no `Exception`". Compare them with `_same_argument` (or inside a `try` meaning different). Test it.
3. **Pending-entry pins (Tests):** each mutant below survives the six registration suites today; add a test that kills it:
   - `_drop_deferrals` restoring always `waiting[-1]`, or always `waiting[0]`: three versions pending and the first forgotten, or three registrations on one slug with the last failing; assert which entry is promoted.
   - `_written` without its `type_uri` condition, or without its key condition: an entry under a second slug of the type survives a commit, and another IRI's entry under the same slug survives.
   - `_retry_pending` without `_written`, or its commit step dropping an entry that isn't its own: assert what a committed retry does to sibling entries.
4. **Fixture hygiene:** `forgotten_built_in_types` and `deferred_routes` (tests) pop `_PENDING_REGISTRATIONS` but leave `_DEFERRALS`; clear both.
5. **DRF catalog order:** add the order not yet asserted: unversioned ninja first, then DRF with `register_service=False`; assert the catalog contents.

**Files:** `scrud_django/registration.py`; `tests/test_versioned_registries.py`, `tests/test_type_registration.py` (and the fixtures' modules); `docs/release-notes.md`.

- [ ] **Step 1: Failing tests** for items 1-2; pins for item 3 (proven by their mutations); item 5's test.
- [ ] **Step 2: Run, verify they fail (item 3: under the mutation).**
- [ ] **Step 3: Implement; fixture hygiene; docstring and release notes.**
- [ ] **Step 4: Run the registration suites, then the full suite; ruff.**
- [ ] **Step 5: Commit.**

### Task 4: The router case's exception, doc nits and follow-ups

**Findings:**
1. **`README.md:627` and `scrud_django/ninja/workflow.py:786-789` (Docs):** a create whose instance a router sends to another alias never reaches `_check_inserted`: scoped-rbac's `save_checked` → `SaveCheck.create` → `persisted_copy` raises `ImproperlyConfigured: Ticket was saved to database 'other', but its write database is 'default'; the save cannot be checked or rolled back.` Fix both texts per the Rulings. Add a test: a router whose `db_for_write` returns `"other"` for the model when `hints["instance"]` is set; the checked create raises `ImproperlyConfigured` (not `CheckedBodyMismatch`). If the `CheckedBodyMismatch` diagnosis or `_check_inserted`'s docstring also claims the router case, correct it to what the code does. If the test needs a second database alias the test settings lack, report it rather than adding settings that change other tests' behaviour.
2. **`scrud_django/ninja/api.py:687-688`:** `_forget_version`'s docstring says the row "stays", then that a failed first build "leaves nothing of it behind": say "nothing of the label".
3. **Follow-up `unversioned-slug-column-ambiguity`** (`docs/follow-ups.md`): add the reviewer's case: an unversioned registration of slug `a` is deferred, then `spec.with_slug("b").register(label=...)` writes the row as `b`; the unversioned entry stays pending, and every read of `a` raises `ImproperlyConfigured` ("stored with the slug 'b'"); with the database down at startup, which slug wins depends on which route is hit first. Predates this MR.
4. **New follow-up `deferred-routes-urlconf-module`:** `tests/test_type_registration.py` run alone fails `test_a_type_not_registered_at_import_is_served_once_the_database_is_back`, on `develop` too: `deferred_routes` sets `ROOT_URLCONF` to a module object, and `ensure_hooks_loaded` passes it to `import_module`. Not this MR's; record it only.

**Files:** `README.md`; `scrud_django/ninja/workflow.py`; `scrud_django/ninja/api.py`; `docs/follow-ups.md`; tests in `tests/test_model_workflow_write.py`.

- [ ] **Step 1: The router test** (it fails if it asserts `CheckedBodyMismatch`; assert `ImproperlyConfigured` and nothing written on `default`).
- [ ] **Step 2: Fix the texts; the docstring nit; the follow-ups.**
- [ ] **Step 3: Run `tests/test_model_workflow_write.py`, then the full suite; ruff; Sphinx `-W`.**
- [ ] **Step 4: Commit.**
