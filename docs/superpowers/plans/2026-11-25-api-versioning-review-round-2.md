# API versioning: review round 2 fixes Implementation Plan

> Historical: this file records the work as planned on 2026-11-25; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close every finding of the maintainer's second review of `feature/api-versioning` (re-review of `35b036d`).

**Architecture:** Targeted fixes in the existing modules; no new subsystems. Every
blocking item gets a test that fails before its fix.

**Tech Stack:** Django, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md`
(approved). The first fix round's plan is
`docs/superpowers/plans/2026-11-25-api-versioning-review-fixes.md`.

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages.
- Keep the existing commit author identity; never rewrite history, never force-push.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider` (uv cannot open its cache in the sandbox). Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- Each fix starts with a test that fails before the fix (TDD); no existing assertion is weakened without an explicit replacement and a reason in the commit message.
- Security over convenience: where a hook, a check or an authorization can be missing, fail closed (refuse or raise), never answer with no hooks.
- Follow the repo's `CLAUDE.md` (upstream-rule follow-ups, docs style, release notes under `## Unreleased`).
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`.

## Review Focus

1. A model whose RBAC contexts come from a relation (`contexts_for` reads a parent), created or moved through `write()` — must be authorized where the row lands.
2. The same label built from two URLconfs (per-request `request.urlconf`) — neither may weaken the other's routes, at any moment.
3. Real pydantic schemas: a recursive model (root `$ref`), a `str` Enum or `Optional[Enum]` `rbac_context` — no false E018 Error.
4. `migrate` on a fresh database with a document callable that queries the DB — must not be blocked by E018.
5. An exception's `.args`/`repr()` reaching a client or an error tracker.

---

### Task 1: `write()` authorizes the contexts the row lands in

**Finding (blocking, `ninja/workflow.py:599`):** for a create, the POST is authorized only in the contexts `default_contexts_from` reads from `values` (default `""`). scoped-rbac's `SaveCheck.create` skips its recheck when the object has neither an `rbac_context` nor an `rbac_contexts` attribute (`has_contexts`, `scoped_rbac/access.py:1113`), even when `contexts_for` is passed. So for a model whose contexts come from a relation, `contexts_for(obj)` is never RBAC-checked on a create. Reproduced with `tests.checklists.ITEM_WORKFLOW`: a user holding GET and POST on items in `""` only (`may_act_in(POST, "b")` is False) calls `write(instance=None, values={"checklist": <Checklist in "b">, "title": "x"}, save=lambda: ChecklistItem.objects.create(**values))`, and the item is created in "b", where the user can't even read it.

**Files:** `scrud_django/ninja/workflow.py`; tests in `tests/test_model_workflow_write.py`; `docs/follow-ups.md`.

- [ ] **Step 1: Failing tests** in `tests/test_model_workflow_write.py`:
  - `test_a_create_is_authorized_in_the_contexts_the_row_lands_in`: the reproduction above → `access.AccessDenied` (or the 403/404 type `write` raises for a create refused in its contexts), no `ChecklistItem` row, no `scrud_post_save`.
  - The same user creating an item under a Checklist in `""` succeeds (control).
  - `test_an_update_moving_a_row_by_its_relation_is_authorized_where_it_lands`: a user with PUT on items in `"a"` only updates an item in `"a"` with `values={"checklist": <Checklist in "b">}` → refused, row unchanged. (Investigate first whether the update path already covers this through the workflow check or scoped-rbac's post-save recheck; if it already refuses, keep the test as a pin and say so in the report.)
- [ ] **Step 2: Fix.** Inside the write's transaction, after `save`, authorize the request's method (POST for a create, PUT for an update) on the saved object in `contexts_for(obj)` — the model workflow's contexts — whenever scoped-rbac's own post-save recheck would skip it (the object has neither `rbac_context` nor `rbac_contexts`). A refusal raises and rolls the transaction back. Reuse scoped-rbac's public helpers (`authorize_write` / `access.authorize_request` as `_authorize_request` does); do not reimplement grant evaluation. Applies to `write()`; decide whether `save_checked` called directly also gets it (the reviewer notes the same gap exists there on `develop`) — ruling: yes when `contexts_for` is defined, since `write` calls `_save_checked`; put the check in `_save_checked` so both get it.
- [ ] **Step 3:** Record the upstream gap in `docs/follow-ups.md` per CLAUDE.md's upstream rule: `scoped-rbac-create-recheck-skips-contexts-for` — `SaveCheck.create` skips the recheck when the object has no `rbac_context`/`rbac_contexts`, even with `contexts_for` passed; scrud works around it in `_save_checked`.
- [ ] **Step 4:** Full suite green; commit `fix(workflow): a write is authorized in the contexts the row lands in`.

### Task 2: `check_stored=` on `save_checked`/`delete_checked`; tidy the race follow-ups

**Finding (should fix, `docs/follow-ups.md:1913`):** `own-model-load-to-lock-race` is honest and needn't block. But `own-model-router-checks-before-transaction` (around L2567) still sits under `# Done` though it describes an open bug ("should get 403 and gets 200"). Merge it into `own-model-load-to-lock-race` or move it up with the open follow-ups. The fix is cheap now: expose `check_stored=` on `save_checked`/`delete_checked`, which `write()` already uses internally, and use it in `tests/own_models.py` and the README's own-model router.

**Files:** `scrud_django/ninja/workflow.py`, `tests/own_models.py`, `README.md` (own-model router example), `docs/follow-ups.md`, tests.

- [ ] **Step 1: Failing test:** an own-model route (from `tests/own_models.py`) whose row moves to a context the user may not write between the route's `rbac_load` and the save is refused (the scenario `own-model-router-checks-before-transaction` describes: "should get 403 and gets 200"). Use a deterministic interleaving (e.g. move the row in a patched `rbac_load` return path or a signal), not threads.
- [ ] **Step 2:** Add keyword-only `check_stored: Callable[[Model], None] | None = None` to public `ModelWorkflow.save_checked` and `ModelWorkflow.delete_checked`, passed through to `_save_checked`/`_delete_checked` (run on the fresh locked row, as `write()` does). Document it in their docstrings.
- [ ] **Step 3:** `tests/own_models.py` update and delete routes pass `check_stored=` (the object check `rbac_load` makes, run again on the locked row). Update the README's own-model router example the same way.
- [ ] **Step 4:** Follow-ups: merge `own-model-router-checks-before-transaction` into `own-model-load-to-lock-race`, and since the race is now closed for routes that pass `check_stored=`, move the merged entry under `# Done` with what was done and what remains (a router that doesn't pass it). Release notes: `check_stored=` under Added.
- [ ] **Step 5:** Suite green; commit `feat(workflow): save_checked/delete_checked take check_stored=; own-model routes check the locked row`.

### Task 3: a label built twice can't fail open

**Finding (blocking, `core/types.py:584`):** `forget_versioned_types` (L700, called from `ninja/api.py:434`) drops every `(label, iri)` the new build doesn't serve. For a label with no entry, `type_options` answers `TypeOptions()` — no hooks — and only logs a WARNING. Hooks are read at request time, so if the same label is built from a second URLconf with fewer types, the first URLconf's still-routed types lose their checks. Per-request `request.urlconf` is supported, and the suite already builds `rbac-a` in two URLconfs. Reproduced: URLconf A serves `api(label="sw2", types=[guarded2, folders])`, guarded2's check allows only POST, a PUT is 403; after `api(label="sw2", types=[folders])` is built elsewhere, the PUT is 200 and a DELETE is 204. With `checks=(deny,)`, a POST skips the check and writes, then answers 500 on `route_name`'s `LookupError` (`writes.py:1190`). At `eeeac5f` stale entries kept the hooks (failed closed). Also: registration and the sweep take `_OPTIONS_LOCK` separately, so two concurrent builds of one label can interleave; `clear_documents(label)` and `forget_version(label)` also wipe what the other URLconf still serves. Reviewer's options: fail closed for a label that still has routes; refuse to rebuild a label with a different set of type IRIs; or a per-`ScrudNinjaAPI` snapshot. Add a test with two URLconfs building one label.

**Also (nit, `core/versions.py:164`):** a version can claim the unversioned default namespace: `api(types=[], ui_types=False, label="v9", urls_namespace="scrud")` is accepted, then `version_for_namespace("scrud")` answers that version, and an unversioned `api()` in the default `scrud` namespace is taken for it (`ui/conf.py:94`, `core/urls.py:139,312,423`, `ui/embed.py:357`). Refuse `DEFAULT_NAMESPACE` for a version.

**Also (smaller):** no test now asserts that, outside a version, the unversioned options win over a version's when both are registered (both registrations in the current test use the same object). Add one with distinct-but-equal-hook objects, or whatever makes "unversioned wins" observable.

**Rulings (decided, implement these):**
- A label's declaration is fixed for the process. Building a label again with a **different served set** (the mapping of slug → type IRI, and the set of own-model router prefixes if cheaply comparable) is `ImproperlyConfigured`, naming the label and the added/removed slugs/IRIs, raised **before any registry is touched**. An identical rebuild (URLconf re-import, the same label in a second URLconf) is allowed and changes nothing observable at any moment: no sweep, no `clear_documents`/`forget_version` window — registrations are re-applied in place (the hook rule already refuses different hooks).
- Remove the sweep (`forget_versioned_types`) or reduce it to what the identical-rebuild rule still needs; `_SERVED_BY`/`_CONFLICTS` likewise.
- Fail closed: inside a version, `type_options` for a non-built-in IRI that neither the version nor an unversioned API registered raises `LookupError` (no `TypeOptions()` fallback). Check every caller copes (routing 404s first; a 500 is acceptable for an impossible state, a silent no-hooks write is not).
- One build of one label holds one lock for its whole registration (a re-entrant lock if registration re-enters), so concurrent builds can't interleave.
- Tests that legitimately need to redeclare a label differently get an explicit test-only reset (e.g. a fixture calling a private `_reset_version(label)`), never a silent rebuild. Adjust existing tests that relied on rebuild-with-different-types; each adjustment named in the report.
- `register_version` refuses `urls_namespace == DEFAULT_NAMESPACE` for a version (`ImproperlyConfigured` with a hint).

**Files:** `scrud_django/core/types.py`, `scrud_django/ninja/api.py`, `scrud_django/core/documents.py`, `scrud_django/core/versions.py`, `scrud_django/core/transitions.py` (if `_SERVED_BY` sweep moves), tests (`tests/test_versioned_registries.py` and a new two-URLconf fixture).

- [ ] **Step 1: Failing tests:** the two-URLconf reproduction (label built with `[guarded, folders]`, then with `[folders]` → `ImproperlyConfigured`, and guarded's PUT still 403 afterwards); an identical second build leaves hooks, slugs and documents in place; `type_options` inside a version for an unregistered non-built-in IRI raises `LookupError`; `api(..., label="v9", urls_namespace="scrud")` raises; outside a version unversioned options win over a version's.
- [ ] **Step 2:** Implement the rulings.
- [ ] **Step 3:** Suite green (both orders); commit `fix(core): a label's declaration is fixed; a version never answers with no hooks`.

### Task 4: E018 reads real pydantic schemas

**Findings:**
- **(blocking, `checks.py:937`)** Only the root's `properties` are read. A self-referencing pydantic model's schema is `{"$defs": {"Node": {...}}, "$ref": "#/$defs/Node"}`, so `_property_types` returns `{}`; a plain model gives `{"rbac_context": "string"}`. One version recursive and one plain → false E018 Error (blocks `check`, `runserver`, `migrate`); both recursive → nothing checked. Fix: run the root through `_subschemas` before reading `properties`.
- **(blocking, `checks.py:959`)** `_json_type` doesn't resolve a `$ref` on `rbac_context` itself: `Ctx` (a `str` Enum, `{"$ref": "#/$defs/Ctx"}`) reads `"[]"`; `Optional[Ctx]` reads `"['None', 'null']"`; `str` reads `"string"`. A version narrowing `rbac_context` to an Enum gets a false E018 Error though the body carries the same JSON string; two enums of different JSON types both read `"[]"`, so a real difference is missed. Fix: resolve the property, and its `anyOf` options, through `_pointed`/`_subschemas` before reading `type`. (An enum without `type` should read its JSON type from its `enum` values.)
- **(should fix, `checks.py:1055`)** E018 calls document callables when the checks run. `migrate` runs checks unless `--skip-checks`; on a fresh DB a callable that queries the DB raises `OperationalError`, which becomes an E018 Error, so `migrate` refuses to run. The README (~L729) says document callables are "called when served".
- **(test gap, `tests/test_versioned_rbac.py:298`)** With `_listed`'s list guard removed (`return value or ()`) all 28 tests in the module still pass: iterating `anyOf: True` raises, the backstop turns it into an E018 "reading it raised TypeError", and `all(e.id == "scrud_django.E018")` still holds. Also assert no message says "raised" or "cannot be read". No test has a boolean `rbac_context` itself (`"rbac_context": true`), so `_json_type`'s non-dict guard can be removed unnoticed.
- **(smaller)** E018 reports `$ref`s such as `#/$defs/a%20b` (RFC 6901 §6 URI-fragment percent-encoding) as unresolvable. Percent-decode the fragment before splitting.

**Rulings:** a document callable that raises while the checks run is reported as a **Warning** with a new id (the next free `scrud_django.W0NN`, currently `W011`), naming the IRI, the version and the exception type, with a hint that E018 could not compare that version — never an Error. A malformed schema that *was* produced (non-dict where a dict is required, unresolvable `$ref`) stays E018. Document beside `register_documents` and in the README's E018 text that the checks call document callables.

**Files:** `scrud_django/checks.py`, `tests/test_versioned_rbac.py`, README E018/W011 text, `docs/release-notes.md` (checks entry).

- [ ] **Step 1: Failing tests** with real pydantic models: recursive vs plain (no error; and a recursive model whose `rbac_context` moved is still reported); `str` Enum vs `str` (no error); `Optional[Enum]` vs `Optional[str]` (no error); an int enum vs a str enum (E018); percent-encoded `$ref` resolves; a document callable raising `OperationalError` → W011, no E018; strengthen the guard tests as described and add a boolean `rbac_context` case.
- [ ] **Step 2:** Implement. **Step 3:** Suite green; commit `fix(checks): E018 reads recursive and enum schemas; a raising document callable is a warning`.

### Task 5: small fixes

- **`CheckedBodyMismatch` `.args` (should fix, `exceptions.py:1099`):** `BaseException.__new__` records the positional argument whatever `__init__` does, so `CheckedBodyMismatch("…").args == ("…",)` and `repr(e)` shows the diagnosis. Fix: set `self.args = (self.default_detail,)` after `super().__init__()`; pickling must still restore `.diagnosis` (test a pickle round trip). Tests: `.args`, `repr(e)` and `str(e)` carry no diagnosis text.
- **Studio while unbound (smaller):** when the UI is bound to no API (`UNBOUND`), the studio's type pages still answer 200, for the unversioned API's types too. Make them answer 404 like the UI pages and embeds; test with `tests.version_beside_unversioned_urls` and a mistyped `API_VERSION`.
- **CLAUDE.md:146 (nit):** "`E015` (a slug or IRI served twice in a version)" lacks the qualifier the README and release notes carry: for a version built by `api()`, E015 only sees collisions involving an own-model router's prefix.

**Files:** `scrud_django/exceptions.py`, `scrud_django/ui/studio/*` (whichever view module serves type pages), `CLAUDE.md`, tests.

- [ ] One commit per fix (`fix:`/`docs:`), each test-first.

### Task 6: release notes and docs sweep

- [ ] `docs/release-notes.md` `## Unreleased`: entries for every behaviour change in Tasks 1–5, in the right category (Breaking only for what a 0.18.0 app can hit: Task 1's create check applies to `save_checked`, a 0.18 API — decide Breaking vs Fixed (security) and say why in the report; Task 3's fixed-declaration rule and DEFAULT_NAMESPACE refusal concern new features → Added text; W011 under the checks entry).
- [ ] README: the "Versioned APIs" rebuild text (an identical rebuild only; a different one is refused), the E018/W011 text, `check_stored=` in the own-model router section, the `write()` create authorization sentence.
- [ ] `docs/follow-ups.md`: any new entries from Tasks 1–5 present and in the right section.
- [ ] Sphinx `-W` build clean; commit `docs: review round 2`.
