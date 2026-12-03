# API versioning: fourth whole-MR self-review fixes Implementation Plan

> Historical: this file records the work as planned on 2026-12-02; the README, `CLAUDE.md` and `docs/follow-ups.md` describe current behaviour.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix what a fourth whole-MR self-review of `7c62faa` found: a computed type's documents swapped by a label declared again, a version label with a trailing newline, untested guards on hand-written writes, small behaviour gaps, and doc sentences untrue of the code.

**Architecture:** Targeted fixes in existing modules; no new subsystems. Every code fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead.

**Tech Stack:** Django 5.2, django-ninja 1.7.3, scoped-rbac, pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-api-versioning-and-mount-design.md` (approved). Previous round: `docs/superpowers/plans/2026-12-02-api-versioning-review-round-6.md`.

**Review reports** (the detailed findings each task cites, with scenarios and probes; read the section a task names): the six files of the session's review, handed to each implementer with its brief (`code-core.md`, `code-writes.md`, `errors.md`, `docs.md`, `tests.md`, `types.md`).

## Global Constraints

- Public open-source repository: no mention of any company, product or customer that uses it, in code, tests, docs or commit messages. No absolute local paths in committed files.
- Keep the existing commit author identity; never rewrite history, never force-push, never amend.
- Run tests with `.venv/bin/python -m pytest -p no:cacheprovider`. Never run `uv sync`, `git checkout`, `git stash` or `git switch`.
- TDD: each fix starts with a test that fails before it; a test that pins existing behaviour is proven by a temporary mutation instead (say which mutation in the report). Never weaken an existing assertion; if a fail-closed change flips an assertion this MR added, say so in the commit message and report.
- Security over convenience: fail closed.
- Follow the repo's `CLAUDE.md` (docs style, release notes under `## Unreleased`, follow-ups in `docs/follow-ups.md` with anchors, open entries before `# Decided`). Every doc claim must be true of the code; the maintainer checks them line by line.
- `ruff check` and `ruff format --check` stay clean; `manage.py check` stays at the 113 `scrudful.W001` of `develop`; the two-app migrations check stays clean; Sphinx `-W` stays clean.

## Review Focus

1. A label built again with a computed type whose schema or context function differs is refused, and the first build's documents stay served.
2. A label, namespace or audit label with a control character, a trailing newline or a `str` subclass is refused where it enters.
3. A hand-written `ModelWorkflow.write`/`delete` refuses a session user without CSRF, an inactive user, and reads `request.auth` when the route set it, each pinned.
4. Nothing ordinary is newly refused: labels like `v1`, `2024-01`, `beta.2`; deprecation links with query strings.
5. Every doc sentence the reports flagged is true afterwards.

## Rulings

- **Computed redeclare (code-core I1 / docs I1):** make the docs' claim true, not narrower. When a label already registered a computed spec for an IRI, a later registration of that IRI under the same label compares the spec's storage arguments (`schema_func`, `context_func`, by `_same_argument`, as `representation_differences` does for stored types) and its slug; a difference is `ImproperlyConfigured` before anything is registered, and the first build's documents stay. Update follow-up `versioned-redeclared-documents` (own-model factories stay open).
- **Labels (types I1, M1):** a label, a version's `urls_namespace` and an audit label must be a plain `str` (`type(x) is str`) fully matching `LABEL_PATTERN` (`fullmatch`, or `\Z`) wherever they enter (`ApiVersion`, `serving_as`, `audit_as`/`check_api_label`). Check `api()`'s slug pattern for the same trailing-newline class.
- **`ApiContext.reverse` (code-core M4):** document both raises (`ImproperlyConfigured` when the version is unrouted or routed under several namespaces, E014) rather than changing behaviour; fix the class docstring's `urls_namespace=None` sentence to what the code does.
- **JSON field comparison (code-writes M2):** narrow the docs ("as each field stores them" holds by `==` of the prepared value; JSON's `1`/`True`/`1.0` compare equal) and record a follow-up; no code change.
- **Remaining minors not fixed** go to `docs/follow-ups.md` (Task 5 lists them).

---

### Task 1: A label declared again with a computed type's other documents is refused

**Findings:** `code-core.md` I1 and `docs.md` I1 (the same hole). `api(label=X, types=[computed_resource_type_spec(iri, slug, schema_a, ctx, compute=c)])` then the same with `schema_b` (or another `context_func`) is accepted, and `documents.register_documents` replaces the label's documents in place (`documents_for(X, iri).schema` goes A→B). Where: `registration.py` `_refuse_other_claim` (returns early for computed kinds), `ninja/api.py` (`check_served`, `check_representations(specs, label=label)`, `register_documents`), `core/documents.py`.

**Requirement:** per the Rulings. Tests: the probe (schema and context variants) refused with `ImproperlyConfigured`, the first build's documents still served; the same computed spec built again alike still builds; a different label serving the same computed IRI with another schema still builds (versions may differ). Release notes (Unreleased, where the label-redeclare rule is stated) and the follow-up updated.

**Files:** `scrud_django/registration.py` (and `ninja/api.py` or `core/documents.py` only if needed); `tests/test_versioned_registries.py`; `docs/release-notes.md`; `docs/follow-ups.md`.

- [ ] Step 1: failing tests. - [ ] Step 2: implement. - [ ] Step 3: focused suites, full suite, ruff. - [ ] Step 4: commit.

### Task 2: Labels, version fields and the audit label are validated where they enter

**Findings:** `types.md` I1, M1, M2, M3, M4 (the `WorkflowDecision.api_label` and `ApiContext` parts), M5.
1. `LABEL_PATTERN.match` accepts `"v1\n"`: `api(label="v1\n")` and `api(label="v1")` build two versions. Fix per the Rulings in `ApiVersion`, `serving_as`, `check_api_label`/`audit_as`; check `api()`'s slug check rejects `"t\n"`.
2. `ApiVersion` accepts `str` subclasses for `label`/`urls_namespace`: refuse (`ImproperlyConfigured`, as its other fields).
3. A `deprecated`/`sunset` that makes `headers()` raise `ValueError` (sunset `datetime(9999,12,31,23, tzinfo=UTC-5)`): `ApiVersion.__post_init__` builds its headers once and re-raises as `ImproperlyConfigured`.
4. A deprecation or sunset link with whitespace, a control character or `"` injects `Link` parameters: refuse them (keep `?`, `&`, `=`, `%`, `#` valid); the docstring's "percent-encoded" claim must be true of what is enforced.
5. `WorkflowDecision.api_label`: run it through `check_api_label` (a hand-built decision with ≥65 chars, or a bad label, is refused before it reaches `OutboxEvent.api_label`).
6. `ApiContext`: refuse a label not matching `LABEL_PATTERN` and a namespace that is not a plain non-empty `str` without `:` (hardening; `api()` and `routers._context` build consistent ones).
7. `ui/conf.py` `UNBOUND`: a singleton under `copy`, `deepcopy` and `pickle`.

**Requirement:** each with a failing test first; ordinary values (`v1`, `2024-01`, `beta.2`, a link with a query string and fragment) still accepted. Release notes (Unreleased, `ApiVersion` / label rules) updated.

**Files:** `scrud_django/core/versions.py`, `scrud_django/ninja/versions.py`, `scrud_django/ninja/api.py` (slug check, if needed), `scrud_django/core/decisions.py`, `scrud_django/ui/conf.py`; tests beside the existing `ApiVersion`/label tests (`tests/test_core_versions.py` or wherever they live); `docs/release-notes.md`.

- [ ] Step 1: failing tests. - [ ] Step 2: implement. - [ ] Step 3: focused suites, full suite, ruff. - [ ] Step 4: commit.

### Task 3: Small behaviour gaps

**Findings and fixes:**
1. `code-core.md` M2: `ui/embed.py` `_in_ui_api` refuses the bound unversioned API's own paths when it sits under an outer namespace. Fix: compare `match.namespace == bound[0]` for a bound tuple whose namespace is set. Test: the probe (`api_url("ui-components")` under `outer:` resolves).
2. `code-core.md` M3: inside a version, a pending built-in type registration is never retried by a slug read. Fix: for a built-in slug inside a version, also `retry_registration_of(<its IRI>)`. Test: a version's built-in registration deferred (database error), then a slug read registers it.
3. `code-writes.md` M1: `_stored_check` (and `delete`'s/`write`'s reserved-context refusal) reads only the row's `rbac_context` column; a row whose contexts come from a relation (`contexts_for`) in a reserved context is deleted (superuser) or written then rolled back with `ReservedContext`. Fix: also refuse when any context `contexts_for(stored)` gives is reserved, with the same `ObjectNotFound` the docstrings promise. Update the copies in `tests/own_models.py`, `README.md` and `demo/articles/api.py` if they carry the same check. Test: the probe (ChecklistItem under a Checklist in a reserved context: delete and write both `ObjectNotFound`, nothing deleted, no signal).
4. `errors.md` M2: `checks.py` `_placement` catches `DatabaseError` but not `InterfaceError`: catch both (W011). Test.
5. `errors.md` M1: W011 on a reachable, migrated database hides a lasting SQL bug in a document callable. Fix: as `register_or_defer` does (`migrated_and_reachable`), give W011 only when the database is unreachable or unmigrated; otherwise E018's error for the callable (or an Error naming the database error). Test both.

**Files:** `scrud_django/ui/embed.py`, `scrud_django/registration.py`, `scrud_django/ninja/workflow.py`, `scrud_django/checks.py` (and the README/demo/test-router copies of the reserved check); tests in the matching modules; release notes where behaviour changes.

- [ ] Step 1: failing tests. - [ ] Step 2: implement. - [ ] Step 3: focused suites, full suite, ruff. - [ ] Step 4: commit (one per item or a few).

### Task 4: Pin the unpinned guards

**Findings:** `tests.md` T1–T7 and its minors (an `ApiVersion` link holding only `>` or empty; `full_namespace` "several matches"; `known_full_namespace` resolver check; the non-str `API_VERSION` guard; the `routed_apis` cache key). Each section names the test, its assertions and the mutant it kills; T1 first (CSRF refusal for a session user, an inactive user, and `request.auth`, on both `ModelWorkflow.write` and `.delete`, through a route that does not disable CSRF enforcement).

**Requirement:** add each test; prove each by its mutant (apply temporarily, see it fail, restore by re-applying the original text, never `git checkout`); list mutant and failing output in the report. If a test exposes a real bug instead, stop and report it (NEEDS_CONTEXT). Shared labels flagged as possible order dependence (`declared`, `rbac-a`): confirm with `--reverse` on the touched modules and fix only if one fails.

**Files:** tests only (`tests/test_model_workflow_write.py`, `tests/test_versioned_*.py`, `tests/test_ui_*.py`, `tests/test_checks*.py` as the report names); test-only URLconf additions if a route without CSRF exemption is needed.

- [ ] Step 1: write the tests. - [ ] Step 2: prove each by its mutant. - [ ] Step 3: full suite, ruff. - [ ] Step 4: commit.

### Task 5: Docs true of the code, and follow-ups

**Findings:** `docs.md` M1–M12; `code-core.md` M1 (extend `unversioned-slug-column-ambiguity` with the same-IRI case and its probe) and M4 (`ApiContext.reverse` docstring, per the Rulings); `code-writes.md` M2 (per the Rulings: narrow the docs, new follow-up `checked-write-json-equality`); new follow-up entries (or extensions of existing ones) for `errors.md` M3, M4, M5, M6, M7, M8 — each with the test that would expose it. For the spec (`docs.md` M11): add an "Implemented differently" note at the end of the spec rather than rewriting it. For the plans (`docs.md` M12): one line at the top of each plan under `docs/superpowers/plans/` dated 2026-11-24 to 2026-12-02 saying it records the work as planned then, and that the README, CLAUDE.md and `docs/follow-ups.md` describe current behaviour.

**Requirement:** every sentence changed is true of the code at HEAD (after Tasks 1–4); re-check the sentences Tasks 1–3 changed behaviour under. No code changes in this task.

**Files:** `README.md`, `docs/release-notes.md`, `docs/ui.md`, `docs/follow-ups.md`, the spec, the plans, docstrings in `scrud_django/registration.py`, `scrud_django/ninja/workflow.py`, `scrud_django/ninja/api.py`, `scrud_django/ninja/versions.py`, `scrud_django/checks.py`, and `scrud_django/ui/checks.py` (the E003 message, M10).

- [ ] Step 1: edit. - [ ] Step 2: Sphinx `-W`, ruff, the full suite (docstrings and a check message changed). - [ ] Step 3: commit.
