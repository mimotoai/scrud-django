# API versioning: round-5 review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-12-02; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Address the round-5 review of `6e234ae`: the remaining swaps and escapes in `_same_value` and `_same_argument`, a failed build's pending registration reverting a corrected build's row, unpinned guards and doc corrections.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead (the reviewer names the mutation for most).

**Tech Stack:** Django 5.2, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Previous round: `docs/superpowers/plans/2026-12-01-api-versioning-review-round-4.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages. No absolute local paths in committed files.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead (say which mutation in the report). Never weaken an existing assertion; if a fail-closed change flips an assertion this MR added, say so in the commit message and report.
- Security over convenience: fail closed. When in doubt between a false refusal (another representation, at the URLconf's import) and a false acceptance (a hook swapped silently), choose the refusal.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`). Every doc claim must be true of the code; the maintainer checks them line by line.
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`; the two-app migrations check stays clean; Sphinx `-W` stays clean.

## Review Focus

1. A value whose own `==` is looser than type-strict equality (a `Counter`, a `set` subclass, a `float` subclass with state): never makes two different hooks the same.
2. A URLconf imported again with ordinary values (plain dicts, `OrderedDict`, `defaultdict` with a lambda factory, dataclasses with `InitVar` state built equal): still builds.
3. No comparison path raises out of `api()` or `check_representations`; `_same_value` itself returns `False` rather than raising.
4. A failed build, any kind, leaves nothing that later rewrites a corrected build's row.
5. Every guard the reviewer found unpinned has a test that a plausible regression fails.

## Rulings

- **`_same_value` raises nothing:** it catches `Exception` (including `RecursionError`) itself and answers `False`, so the docstring's "an `==` that raises means not the same" is true of the function, not only of its callers.
- **Mapping proxy (`core/types.py:411`):** the reviewer's fail-closed rule: compared through the copies only when both copies have the same exact type and it is `dict`, `OrderedDict`, `defaultdict` or `ChainMap`; anything else is another representation. This reverses last round's fallback to `dict(proxy)` (a proxy over a custom `Mapping` built again is now refused) — the reviewer chose the refusal; say so in the release notes.
- **Subclasses of a structurally compared type** (`dict`, `set`, `float`, `complex`, `Decimal`, containers): also compared by their own `==` (as now for containers) **and** by their instance state (`vars()` when they have a `__dict__`, plus `__slots__` values), each with `_same_value`.
- **Dataclasses:** also compare instance state (`vars()` and `__slots__` values) with `_same_value`, which catches `InitVar`-derived attributes; a `types.SimpleNamespace` is compared by its `__dict__` the same way.
- **`defaultdict`'s factory:** compared like a hook (`_same_hook_values` semantics: a lambda or `partial` built again is the same), not by `_same_value`'s identity for functions.
- **Plain `dict` order:** not compared (a docstring sentence says so); `OrderedDict` order still counts.
- **Pending registrations (`registration.py:600`):** fixed, not only documented: a failed registration's pending entries are dropped when its claim is withdrawn (`_claiming`'s `except`, `_withdraw_claims`) or its label forgotten (`_forget_version`), only while the entry is still that registration's; and a registration that writes its row drops a stale pending entry for the same slug and IRI.

---

### Task 1: `_same_value` closes the remaining swaps and never raises

**Findings (`scrud_django/core/types.py`):**
1. **`:447` (Should fix):** `_same_dict` uses `old != new` to imply equal key sets, then loops over `old.items()` only; `Counter`'s `==` ignores zero counts, so `_same_value(Counter(admin=1), Counter(admin=1, **{"/public/": 0}))` is True (reverse False), also through `MappingProxyType(Counter(...))`; end to end a check closing over the counter (`context in grants`) swaps. The set branch (~L391-395) has the same shape. Fix: require `len(old) == len(new)` and that every key of `new` has a type-strict partner in `old` (loop both sides), in both branches.
2. **`:411` (Should fix):** the mapping-proxy items fallback is fail-open: a proxy over a `UserDict` with `__missing__` returning True against one over a plain dict with the same items; a proxy over a custom `Mapping` whose `copy()` returns `{}`; a dict subclass with `__missing__`. Fix per the Rulings (exact copy types `dict`, `OrderedDict`, `defaultdict`, `ChainMap`; else not the same). Test a proxy over a `ChainMap` too (`ChainMap(defaultdict(lambda: True))` against `ChainMap({})` must differ; today the `dict | ChainMap` → `dict` mutation survives).
3. **`:372` (Should fix):** a default `eq=True` frozen dataclass whose state is derived from an `InitVar` into a private attribute (`RoleGuard("anyone")` vs `RoleGuard("admin")`, no fields, so `==` is `() == ()`) is the same and swaps end to end. Also `SimpleNamespace(a=1)` vs `SimpleNamespace(a=True)`. Fix per the Rulings (instance state, slots; `SimpleNamespace` by `__dict__`). Equal rebuilt instances stay the same.
4. **`:350` docstring (Docs):** "An `==` that raises means not the same" is false of `_same_value` itself (the fallback ~L427, `_same_dict`'s `!=` ~L446, the set's `!=` ~L392 raise; `RecursionError` on a self-referencing deque/ChainMap or a proxy over a dict holding that proxy). Fix per the Rulings: `_same_value` catches and returns False. "Any other value … is compared with `==`" (~L359-360) is false for subclasses of `float`, `complex`, `Decimal` (compared by `hex()`/`as_tuple()` alone; a `float` subclass with `.mode = 1` vs `.mode = True` is the same). Fix per the Rulings (subclass: also `==` and instance state).
5. **Nits:** `defaultdict(lambda: False, ...)` and `defaultdict(partial(dict, x=1))` built twice are refused (factory via `_same_value` identity) — compare the factory like a hook (Rulings); say in the docstring that a plain `dict`'s order is not compared while an `OrderedDict`'s is; NaN sign: `float("nan")` and `-float("nan")` are the same because `hex()` is `'nan'` for both — compare floats by their IEEE bytes (`struct.pack("<d", x)`) so sign (and `-0.0`) count, and complex parts likewise.
6. **Pins (`:512` Tests):** the `except` in `_same_hook_values` that makes "raises" mean "different" (mutated to `return True`, all tests pass): a hook closing over a value whose `==` raises, built twice under one label → refused. The set branch's `if old != new` (drop it: `frozenset({1})` vs `frozenset({1, 2})` would be True) → pin. The `dict | ChainMap` proxy copy-type check → pinned by item 2's ChainMap test.

**Requirement:** fix items 1-5 as stated and in the Rulings; add the item-6 pins; update the `_same_value` docstring so every sentence is true; release notes: extend the "Hooks are compared type-strictly" entry (Unreleased) with what changed (a proxy over a mapping other than `dict`/`OrderedDict`/`defaultdict`/`ChainMap` is another representation; dataclass and subclass instance state; `Counter`-style loose `==` no longer accepted; NaN sign).

**Files:** `scrud_django/core/types.py`; tests beside the existing `_same_value` tests in `tests/test_versioned_registries.py` (end-to-end cases through `api(label=...)` built twice for items 1, 3 and the item-6 `except` pin, as the round-4 `Guard` test does); `docs/release-notes.md`.

- [ ] **Step 1: Failing tests** for items 1-5 (each fails today; equal-rebuilt companions for 2, 3 and the factory nit pass before and after) and the item-6 pins (proven by their mutations).
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement; update the docstring and release notes.**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, `tests/test_type_registration.py`, `tests/test_type_specs.py`, then the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: _same_value compares both sides, instance state and exact proxy copies, and never raises`).

### Task 2: Registration: no escaping comparison, no reverting pending registration, pins

**Findings (`scrud_django/registration.py`, `scrud_django/ninja/api.py`, docs, tests):**
1. **`registration.py:1383` (Should fix):** `_same_argument`'s non-callable branch `value == other` has no `try`: a callable argument whose `__eq__` raises compared against `_ABSENT` raises out of `api()` (label `L` with `context_func=Raising()`, then label `L` without `context_func` → `ValueError` instead of the refusal). Fix: wrap it (`except Exception: return False`), and check every other `==` in `_same_argument`/`representation_differences` the same way. Test the repro.
2. **`registration.py:600` (Should fix):** a failed build's pending registration later reverts the corrected build's row. Sequence: an unversioned `api()` build's row write hits a database error, so the registration is left pending (`_PENDING_REGISTRATIONS[slug]`, `_PENDING_IRIS.setdefault(iri, ...)`); the build then fails (a router factory); `_withdraw_claims` drops the claim but the pending entry stays; a corrected build with another schema under the same slug stores its row; the next read of the slug runs the failed registration (`force=True`) and writes the failed schema back. Repro: `TypeSpec._register_row` monkeypatched to raise `OperationalError` once; `api(types=[_named_spec(iri, s, "name")], routers={"boom/": _failing_factory})`; `api(types=[_named_spec(iri, s, "title")])`; `_stored_required(iri)` is `["title"]` until `registration.get_resource_type_for(s)` runs, `["name"]` after. The versioned case exists through `_forget_version` and is stickier (`_PENDING_IRIS.setdefault` keeps the failed entry even after the corrected build; `retry_registration_of(iri)` reverts it). A bare `TypeSpec.register` whose row write is deferred and whose `urls_func` raises keeps its pending entry too. Fix per the Rulings: drop the failed registration's pending entries (slug and IRI) when its claim is withdrawn (`_claiming`'s `except`, `_withdraw_claims`) or its label forgotten (`_forget_version`), only while the entry is still that registration's (identity of the pending callable), and have a registration that writes its row drop a stale pending entry for its slug and IRI. Tests: the unversioned repro, the versioned repro (`retry_registration_of(iri)` no longer reverts), and the bare `TypeSpec.register` case; each asserts the corrected schema stays after the read/retry.
3. **Pins (`registration.py:1391` Tests):** partial keywords compared with `==` (kill: `partial(f, x=1)` vs `partial(f, x=True)` → another representation); dropping `type(value) is not type(other)` at ~L1385 (kill: a `partial` subclass against a plain `partial`, same func and args → another representation); `ninja/api.py:459` / `registration.py:1579` `except BaseException` → `except Exception` (kill: a `KeyboardInterrupt` from a router factory; after it propagates, the claim is withdrawn).
4. **Test (`tests/test_versioned_registries.py:3063`):** the DRF `register_service` catalog test asserts only that both builds succeed. Assert the catalog contents (`services.services` / the version's catalog, as the ninja-only tests do) in both orders: DRF first and ninja first.
5. **Docs (`docs/follow-ups.md:2347`, `README.md:1079`):** in `failed-build-leftovers`, a deferred `TypeSpec.register` does not roll its row back — after item 2, say pending registrations are dropped with the claim (and which leftovers remain: hooks, the written row, catalog entries); the parenthetical "a version's failed first `api()` build forgets the label whole" must not read as if the row is forgotten. README:1079: reword per the reviewer ("... `ResourceType` row, which stays even for a version's failed first build (that build forgets the label's hooks, catalog, documents and claims)"), and mention pending registrations as the follow-up/README now describe them. Check `ninja/api.py` and `_withdraw_claims` docstrings say the same.

**Files:** `scrud_django/registration.py`, `scrud_django/ninja/api.py`, `tests/test_versioned_registries.py` (and the DRF test's module if elsewhere; DRF-only tests marked `@pytest.mark.drf`), README, `docs/follow-ups.md`, `docs/release-notes.md` if a Fixed line is warranted.

- [ ] **Step 1: Failing tests** for items 1, 2 (each fails today) and 4 (assert contents; if they pass today, prove with a mutation); the item-3 pins proven by their mutations.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement items 1-2 and the docs.**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, `tests/test_type_registration.py`, then the full suite; the touched file with `SCRUD_TEST_NO_DRF=1`; ruff; `manage.py check`.**
- [ ] **Step 5: Commit** (`fix: a failed registration leaves no pending row write, and no comparison escapes api()`), pins may be a separate `test:` commit.

### Task 3: Checked-write pin and doc nits

**Findings:**
1. **`ninja/workflow.py:744` (Tests):** the own-row stored-key lookup is pinned only through multi-table models: skipping it when `models == [self.model]` passes the suite. Add: a `Ticket` (UUID pk with a default, `tests/models.py`) create naming a stored row's UUID gets the 400 ("A create cannot name the primary key..."; use the module's constant), nothing written, no `post_save`/scrud signal sent. Prove with that mutation (it becomes an `IntegrityError` 500).
2. **Nits (docs):**
   - `README.md` ~L596-600: "or by the database's unique constraint" can be read as covering ancestor rows; point at `checked-create-mti-parent-race` right there.
   - `checked-create-mti-parent-race`: a tuple `force_insert` exists since Django 5.0, not only 5.2 — correct the version.
   - A database router that picks the alias from the instance gets `CheckedBodyMismatch` on every create, because `_check_inserted` compares against `router.db_for_write(model)`: one sentence where the README or the `_check_inserted` docstring describes the database check (fails closed; not a hole).

**Files:** `tests/test_model_workflow_write.py`, README, `docs/follow-ups.md`, possibly the `_check_inserted` docstring in `scrud_django/ninja/workflow.py`.

- [ ] **Step 1: The pin, proven by its mutation.**
- [ ] **Step 2: The doc nits.**
- [ ] **Step 3: Run the touched test file, then the full suite once with `-q` and once with `--reverse`; ruff; Sphinx `-W`.**
- [ ] **Step 4: Commit** (`test: a plain model's create naming a stored key is the 400; docs from the fifth review`).
