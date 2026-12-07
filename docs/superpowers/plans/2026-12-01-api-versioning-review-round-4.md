# API versioning: round-4 review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-12-01; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Address the round-4 review of `b4840c6`: the `1`/`True` swap one level down, the `partial` and `register_service` comparisons, claim cleanup, untested guards, and doc corrections.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead.

**Tech Stack:** Django 5.2, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Previous round: `docs/superpowers/plans/2026-12-01-api-versioning-mr-review-3-fixes.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages. No absolute local paths in committed files.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead (say which mutation in the report). Never weaken an existing assertion.
- Security over convenience: fail closed.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md`).
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`; the two-app migrations check stays clean; Sphinx `-W` stays clean.

## Review Focus

1. A hook bound to, or closing over, a frozen dataclass, `MappingProxyType`, `defaultdict`, `deque` or `ChainMap` that differs only by `1`/`True` inside: refused when a label is built again.
2. The same declaration built again (a URLconf imported again): still builds, with dataclasses, mapping proxies and partials of built-in methods in it.
3. A failed unversioned `api()` build: a corrected `api()` with another representation of the same IRI then builds.
4. `register_service=False` beside the default, DRF or a version: builds.
5. A checked update with `{"id": None}`: the documented 400, never an INSERT.

## Rulings (owner-facing, recorded with the reply)

- **Key logic stays in `ninja/workflow.py` for this MR** (comment at `ninja/workflow.py:127`). Moving ~550 lines would double the diff the reviewer has to read again; a follow-up `checked-write-keys-in-core` records the move to a `core` module and `core.transitions.checked_save` reusing it.
- **`force_insert` create save** (comment at `ninja/workflow.py:752`): recorded in follow-up `checked-create-mti-parent-race`, not built here.
- **`{"id": None}` on an update stays a 400** (comment at `ninja/workflow.py:737`): applying `None` to a key would make Django INSERT, and silently dropping a key the client sent is not the library's call. It is documented as Breaking, with `payload.dict(exclude_unset=True)` (or leaving key fields out of an update schema) as the fix for routes sharing one schema.
- **`register_service` leaves the comparison**: it touches no `ResourceType` field; unversioned catalog registration is additive (`services.add_service` when true), so the end state does not depend on order; a version's governs its own catalog.
- **A direct `register_type_options(..., label="b")`** after label `"a"` with other options: follow-up `versioned-options-direct-register`; E016 still reports it.

---

### Task 1: `_same_value` recurses into the containers the review named

**Finding (`scrud_django/core/types.py` ~L310-341):** once the types match, any value that is not a tuple, list, set, frozenset or dict is compared with `==`, so `1`/`True` still swap one level down. Reproduced through a real `api(label=...)` rebuild: `checks=(Guard(1).check,)` then `(Guard(True).check,)` with `Guard` a frozen dataclass; a closure over `MappingProxyType({"allowed": 1})` then `{"allowed": True}`; the same with `deque`, `ChainMap`, `range` and `slice`. `defaultdict(int)` and `defaultdict(list)` with the same contents compare the same (`default_factory` ignored). `Decimal("-0")`/`Decimal("0")` and `complex(0, -0.0)`/`complex(0, 0)` compare the same.

**Requirement:** `_same_value(old, new)` stays type-strict (`type(old) is type(new)` first) and additionally:
- `types.MappingProxyType`: compared as the dict it wraps (same rule as the dict branch: keys and values type-strict).
- `collections.defaultdict`: the dict rule plus `_same_value(old.default_factory, new.default_factory)`.
- `collections.deque`: as a list, plus equal `maxlen`.
- `collections.ChainMap`: its `.maps` compared as a list.
- `range`, `slice`: `(start, stop, step)` compared as a tuple.
- A dataclass instance (`dataclasses.is_dataclass(old) and not isinstance(old, type)`): every field of `dataclasses.fields(old)` compared with `_same_value` (fields with `compare=False` included: fail closed).
- `decimal.Decimal`: by `as_tuple()` (sign, digits, exponent), so `Decimal("-0")` is not `Decimal("0")` and `Decimal("1.0")` is not `Decimal("1")`. NaNs: two NaN Decimals with the same tuple are the same.
- `complex`: real and imaginary parts compared by the float rule (`.hex()`).
- Any other value: `==`, as now.
- **Docstring:** list the new containers; say plainly that `1`/`True` inside any other object compared with `==` (a plain class with its own `__eq__`, for example) is not caught; fix the NaN sentence (a NaN as a dict *value* is refused too, because the dict branch's `old != new` pre-check uses `==`); add one sentence that an `IntEnum` member or a `namedtuple` whose class is defined in a URLconf module executed again is refused, because the class is new (`type(old) is not type(new)`), where `==` used to accept it.
- Mirror the README/release-notes sentence that lists what is compared type-strictly, if one lists the containers (search README "type-strictly" and `docs/release-notes.md`).

**Files:** `scrud_django/core/types.py`; tests where `_same_value`/`_same_hook_values` are tested now (find them: `grep -rn "_same_value\|1 and True\|type-strict" tests/ | head`), plus one end-to-end test through `api(label=...)` built twice in `tests/test_versioned_registries.py` or the module that holds the round-3 hook-swap rebuild test.

- [ ] **Step 1: Failing tests:** for each of frozen dataclass, `MappingProxyType`, `defaultdict` (contents `1` vs `True`, and same contents with `int` vs `list` factory), `deque` (contents, and `maxlen`), `ChainMap`, `range(1)` vs `range(True)` only if `range` keeps the bool (otherwise skip that case and say so), `slice(1)` vs `slice(True)`, `Decimal("-0")` vs `Decimal("0")`, `Decimal("1.0")` vs `Decimal("1")`, `complex(0, -0.0)` vs `complex(0, 0)`: `_same_value` is `False`; equal rebuilt values (a new but equal dataclass, proxy, defaultdict, deque, ChainMap, Decimal, complex) are `True`. End to end: a label built with `checks=(Guard(1).check,)`, then again with `(Guard(True).check,)`, `Guard` a frozen dataclass → `ImproperlyConfigured`; built again with `Guard(1)` (a new, equal instance) → builds.
- [ ] **Step 2: Run, verify they fail.**
- [ ] **Step 3: Implement and update the docstring and docs.**
- [ ] **Step 4: Run the touched test files, then the full suite; ruff.**
- [ ] **Step 5: Commit** (`fix: type-strict hook comparison reaches dataclasses, mapping proxies and other containers`).

### Task 2: Representation claims: `partial`, `register_service`, failed builds, untested guards

**Findings (`scrud_django/registration.py`, `scrud_django/ninja/api.py`):**
1. **`partial` (~L1352-1375 `_same_argument`):** `schema_func=functools.partial(SCHEMA.copy)` built twice is refused, while a bare `SCHEMA.copy` is accepted, because `.func` is compared only with `_same_hook_code`, which has no `==` fallback for a built-in method. Fix: compare `.func` with `_same_argument` (recursively). Wrap the partial branch's `_same_value` calls so a `RecursionError` (a partial whose `args` refer to themselves) is "not the same" rather than escaping `check_representations` and the URLconf import, as `_same_hook_values` already does.
2. **Untested branches in `_same_argument`** (each mutation passes the suite today): comparing `args`/`keywords` with `==` instead of `_same_value` (add `partial(f, 1)` then `partial(f, True)` → refused); dropping `type(value) is type(other)` in the partial branch (a partial against a plain function must be refused, not raise `AttributeError`); dropping the callable-object branch's `type(value) is not type(other)` (equal callable objects of two classes, each `__eq__` saying equal → refused).
3. **`register_service` (~L1474, `_STORAGE_ARGUMENTS` ~L1020):** it is a compared storage argument, so DRF `json_resource_type(..., register_service=False)` beside a ninja spec with the default, and a version's spec with `register_service=False` beside the unversioned one, are refused with a reason ("one ResourceType row ...") that `register_service` does not touch. Ruling: leave `register_service` out of `representation_differences`. Test both cases build.
4. **A failed unversioned `api()` keeps its claim (~L1540-1565 `_claiming_representation`, and `ninja/api.py` `_build`):** when an unversioned build fails after `spec.register` (a router factory raising, say), the claim lives for the rest of the process and a corrected `api()` with another schema is refused. Labelled builds clean up through `_forget_version`; unversioned ones don't. Fix: an unversioned `api()` build that raises withdraws the claims it added (only its own: per-registrant counts, as the `except` branch does; a claim an earlier, successful unversioned build of the same IRI holds stays). Test: an unversioned `api(types=[spec1], routers=<factory that raises>)` (or whatever makes the build fail after registration; find how the round-3 failed-build tests make labelled builds fail) → then `api(types=[spec2])`, `spec2` the same IRI with another schema → builds.
5. **The `except` branch of `_claiming_representation` is untested:** dropping either removal passes the suite. Test: `spec1.register(urls_func=<raises>)` (or the closest public way to make the block raise after the claim), then a different `spec2.register()` must succeed, versioned and unversioned.
6. **`ResourceTypeRegistration(...)` called directly claims nothing:** it rewrote a claimed type's row schema without complaint. Docs only: one sentence in the README one-representation paragraph and the `ResourceTypeRegistration` docstring that a direct `ResourceTypeRegistration` is not checked; register through a spec (or `json_resource_type` / `computed_resource_type`) to have the check.
7. **"Before anything is registered" untested for an unversioned build (`ninja/api.py` ~L436):** with `registration.check_representations(specs)` removed, `api(types=[ok, conflicting])` registers `ok` (its row, options and claim) before `_claiming` refuses `conflicting`. Test: after that refusal, `ok`'s IRI has no type options, no claim and no `ResourceType` row (fresh IRIs).
8. **Forgetting a failed build's documents (`ninja/api.py` ~L656 `documents.clear_documents(label)`):** removing it passes the suite. Test: a factory calls `ctx.register_documents(iri, ...)` then raises; afterwards `label not in documents.versions_documents(iri)`.
9. **Docs:** `CLAUDE.md:158-160` "every json or computed spec … claims its IRI" — add that built-in specs claim nothing (`registration.py` ~L1434). Add follow-up `versioned-options-direct-register` to `docs/follow-ups.md`: a direct `core.types.register_type_options(iri, opts, slug=..., label="b")` after label `"a"` registered other options is not compared at registration (E016 reports it); suggested fix: `_register_versioned` compares against other labels' `_VERSIONED_OPTIONS` for the same stored IRI. Release notes: if the one-representation Breaking entry or README lists `register_service` among compared arguments, correct it; a Fixed/Changed line only if needed.

**Files:** `scrud_django/registration.py`, `scrud_django/ninja/api.py`, `tests/test_versioned_registries.py` (fresh IRIs and labels, reset in `finally`, as the module does), README, `CLAUDE.md`, `docs/follow-ups.md`, `docs/release-notes.md` if needed.

- [ ] **Step 1: Failing tests** for items 1, 3, 4 (each fails today); tests for items 2, 5, 7, 8 pin existing behaviour: prove each with the named mutation (report which).
- [ ] **Step 2: Run, verify they fail (or the mutation makes them fail).**
- [ ] **Step 3: Implement items 1, 3, 4 and the docs (6, 9).**
- [ ] **Step 4: Run `tests/test_versioned_*.py`, then the full suite; ruff; `manage.py check` count.**
- [ ] **Step 5: Commit** (`fix: claims compare partials by their function, ignore register_service, and leave with a failed build`), test-only pins may be a separate `test:` commit.

### Task 3: Checked-write guards and docs

**Findings (`scrud_django/ninja/workflow.py`, docs):**
1. **`select_for_update` in `_refuse_stored_key` (~L740-752) protects nothing:** a found row is refused at once; a missing row locks nothing on PostgreSQL or MySQL under Django's READ COMMITTED, and SQLite ignores it. Removing it passes the suite. Fix: drop `select_for_update()`, and correct the docstring: the lookup only gives the friendlier 400; a row inserted by a concurrent transaction between the lookup and the save is caught after the save by `_check_inserted` (or by the database's unique constraint). Fix any README or follow-up sentence that says the lookup is locked or held ("looked up, locked" appears in README and possibly the MR-facing docs: search `locked` near "natural key").
2. **Test gap `using == db` (~L790):** dropping `and using == db` passes the suite. Test: a create whose `save` inserts a decoy row on the `other` alias (in `tests/settings.py`) with the key of a stored `default` row, then updates that stored row → refused (`CheckedBodyMismatch`, rolled back). Prove with the mutation.
3. **Test gap, nested create of the same model (~L99):** making a nested create reuse the outer create's recording list passes the suite (the nesting test creates a `Tag` inside a `Post`). Test: an outer create whose `save` runs a nested checked create of the same model and returns the row the nested create inserted → refused, as the docs say. Prove with the mutation.
4. **Docs, `{"id": None}` on an update (~L737):** an update's `None` key is refused with "A key cannot be changed." while a create reads it as no key. Ruling: keep the 400. Document it: `docs/release-notes.md` Breaking (a checked update whose `values` give a key `None` is a 400; routes sharing one schema for create and update with `id: int | None = None` send `payload.dict(exclude_unset=True)` or leave the key out of the update schema); README `write`'s errors (~L1443) and the `RequestFieldsInvalidError` docstring in `scrud_django/exceptions.py`: add the update case (a key with another value than the stored row's, `None` included, before the save).
5. **Docs, release-notes Fixed entry (~L545-560) describes states 0.18.0 never had:** `CheckedBodyMismatch` and `_check_saved_body` are new in this release; in 0.18.0 `{"id": None}` on an auto key simply created. Cut the entry to what 0.18.0 did (or drop it if Breaking already covers the change); check the neighbouring echoed-key entry against `save_checked` at `19bcbe1` (`git show 19bcbe1:scrud_django/ninja/workflow.py`) the same way and correct it if it claims 0.18.0 behaviour that wasn't there.
6. **Docs, `{"pk": None, "id": <uuid>}` (README ~L577):** add a follow-up entry `checked-create-contradicting-key-names` to `docs/follow-ups.md`: `_named_keys` puts `pk` in `assigned` and names `id`; Django applies `pk=None` after the fields, so the save fills a new uuid; `_check_saved_body` compares `id` and raises `CheckedBodyMismatch` (logged 500, rolled back, nothing written). Suggested fix: refuse a body naming one key under two names with different values (400). Test sketch: a UUID-pk model (`Ticket` in `tests/models.py`), create with `{"pk": None, "id": str(uuid4())}` → 400. Qualify the README sentence "a body whose optional key is `None` creates a row with a fresh key" to exclude this case.
7. **Docs, `versioned-computed-row-churn` (`docs/follow-ups.md` ~L1749):** the title and text cover unversioned computed registrations too (two unversioned computed registrations with different documents both build; the second one's schema wins); what churns is the schema and JSON-LD *document* Resources (`register_json_file` → `update_locked`), not the `ResourceType` row (its foreign keys don't change); `uses_reversion` there refers to the document types, the computed type itself is always `uses_reversion=False`. Keep the entry's id (it is referenced elsewhere; if you rename the title only, keep the anchor/slug).
8. **Follow-up nits:**
   - `checked-write-key-validators` (~L2209): the `None` refusal is in `_named_keys`, not `_key_value`; the rule is "a key the save does not fill", not "a key the database does not assign" (a `uuid4` default is accepted as `None`). Add: a NUL character in a natural string key on PostgreSQL is a 500 at the lookup (`_refuse_stored_key`); and a case-different echo of a natural key on MySQL (case-insensitive collation) is a 400 though MySQL counts them equal.
   - `checked-create-mti-parent-race`: the example `save=lambda: Story(entry_ptr_id=victim.pk, **values).save()` returns `None` and gets the `TypeError` (~L533-540), not the hole; make it return the object as the pinned test does. Add the reviewer's suggestion: on Django 5.2, `save(force_insert=(Model, *parents))` forces an INSERT on every table of the chain, so a library-owned default create save (`save=None` meaning `model(**values).save(force_insert=...)`, or an exposed helper) would close the race for routes that use it; the pre-checks then only give the friendlier 400s.
   - New `checked-write-keys-in-core`: `_key_chain`, `_key_names`, `_named_keys`, `_pk_parent_keys`, `_refuse_*`, `_check_inserted`, `_record_save`, `_prepared`, `_key_value`, `_in_column_range` use only Django; move them to a `core` module (CLAUDE.md: domain logic in `core`), tested on their own, and have `core.transitions.checked_save` reuse them. Deferred to keep this MR's diff reviewable.
   - README ~L986-988 (W011): "inside an atomic block" means the default connection's (`checks.py` ~L1126); "opens no connection" is true of the wrapper, not of a callable that queries.

**Files:** `scrud_django/ninja/workflow.py`, `scrud_django/exceptions.py`, `tests/test_model_workflow_write.py` (or wherever the nesting and race tests live), README, `docs/release-notes.md`, `docs/follow-ups.md`.

- [ ] **Step 1: Tests for items 2 and 3**, each proven by its mutation (report which). Item 1 has no behaviour test (it removes a no-op); the full suite on SQLite must stay green.
- [ ] **Step 2: Implement item 1; docs items 4-8.**
- [ ] **Step 3: Run the touched test file, then the full suite once with `-q` and once with `--reverse`; ruff; Sphinx `-W` (`.venv/bin/python -m sphinx -W -b html docs <tmpdir>` or the repo's documented docs command).**
- [ ] **Step 4: Commit** (`fix: the stored-key lookup takes no lock; docs and tests from the fourth review`), test-only pins may be a separate `test:` commit.
