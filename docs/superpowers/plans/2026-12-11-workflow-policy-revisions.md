# Workflow policy revisions and explicit adoption — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `WorkflowPolicy` gains a name and immutable revisions (a new
built-in `WorkflowPolicyRevision` type); a revision takes effect only when a
PUT of the policy adopts it, refused (409) if any governed instance would be
in no state or several under it.

**Architecture:** Revisions are a plain built-in type like `WorkflowPolicy`
(no endpoint or hooks of their own); their rules live in the core beside
`WorkflowPolicy`'s, and they are immutable. A policy in the new
"revisioned form" carries `name`, `adopted` and a server-owned
`last_revision` instead of state fields. `workflow_policies_for` — the one
lookup the write check, `core.decisions`, `core.moves` and `core.my_work`
share — compiles the adopted revision, so every answer follows it. The
stranded-instance check runs inside the policy save, under the
`WorkflowPolicy` type lock, scanning resources and an app's own governed
models.

**Tech Stack:** Python 3.13, Django, django-ninja (default front end), DRF
(the `drf` extra), django-scoped-rbac, CEL via `scoped_rbac.cel`, pytest with
safetydance.

**Spec:** `docs/superpowers/specs/2026-12-11-workflow-policy-revisions-design.md`
(approved 2026-12-11). Read it, and `CLAUDE.md`, before any task.

## Global Constraints

- Branch `feature/family-workflow-policies`, worktree `~/dev/scrud-django-62`.
  Every commit subject ends with `(#62)`; every message ends with
  `Claude-Session: https://claude.ai/code/session_01SAZeWtHQURSMBSQ2JoHj9e`.
  No push, MR, merge or release without asking the owner.
- Domain logic goes in `scrud_django/core/` (framework neutral; no
  `rest_framework` imports there: `tests/test_core_imports.py`).
- Every behaviour answers identically on ninja and DRF; add parity cases to
  `tests/test_front_end_parity.py` where a task adds an answer.
- IRIs: `http://api.openteams.com/json-ld/WorkflowPolicyRevision` (type),
  `http://api.openteams.com/json-schema/WorkflowPolicyRevision` (schema
  `$id`); slug `workflow-policy-revisions`. Do not alter existing
  `api.openteams.com` IRIs.
- Problem types (exact): `https://api.openteams.com/http-problem/workflow-policy-revision-stranded`
  (title "Workflow revision would strand resources"),
  `.../workflow-policy-in-use` ("Workflow policy in use"),
  `.../workflow-policy-revision-in-use` ("Workflow policy revision in use"),
  all 409; 400s reuse `workflow-policy-invalid`.
- `STRANDED_CAP = 100` entries in a refusal's `stranded`.
- Legacy-form policies behave exactly as today; no existing test assertion
  is edited.
- No model change or migration is expected; if one becomes necessary, stop
  and tell the owner.
- Before each commit: `uv run ruff check .`, `uv run ruff format --check .`,
  and the task's tests; before the last task's commit, `uv run pytest -q`
  and `SCRUD_TEST_NO_DRF=1 uv run pytest -q`.

## Review Focus

1. `adopted` sent as `true`, `"2"`, `0`, a negative number, or the number of
   another policy's revision: a 400 naming `adopted`, never a 500 or an
   adoption (Python's `bool` is an `int`). Test in Task 3.
2. Governed content that is not a mapping (a list, stored before 0.12.0) or
   lacks the fields a condition reads: stranded with `"states": []`, never a
   500. Test in Task 5.
3. A PUT that re-sends the same `adopted` (a rename only) runs no scan; one
   that changes `adopted` and `name` together is scanned. Test in Task 5.
4. A revision POST whose `policy` is a missing key, a non-digit string, or
   the key of a resource that is not a `WorkflowPolicy`: 400 naming
   `policy`, never 404 or 500. Test in Task 2.
5. A revision DELETE racing a PUT that un-adopts it: both take the
   `WorkflowPolicy` type lock first, so one waits; neither deadlocks and the
   outcome is one of the two serial orders. Test in Task 3 (PostgreSQL/MySQL
   only, skipped on SQLite, following `tests/test_policy_duplicates.py`'s
   lock-wrapping idiom where real concurrency is impractical).

---

### Task 1: Serve `WorkflowPolicyRevision` as a plain built-in type

**Files:**
- Create: `scrud_django/static/WorkflowPolicyRevision-schema.json`,
  `scrud_django/static/WorkflowPolicyRevision-ld.json`
- Modify: `scrud_django/workflow.py` (constants),
  `scrud_django/registration.py:1129-1145` (a `_WORKFLOW_POLICY_REVISION_TYPE`
  beside `_WORKFLOW_POLICY_TYPE`), `:1176-1185` (its
  `workflow_policy_revision_resource_type(force=False)`, as
  `workflow_policy_resource_type`), `:1273-1300` (its `_BuiltIn` in
  `_BUILT_INS`, media type `None`)
- Test: `tests/test_policy_revisions.py`, `tests/test_front_end_parity.py`

**Interfaces:**
- Produces in `scrud_django.workflow`:
  `WORKFLOW_POLICY_REVISION_TYPE_URI = "http://api.openteams.com/json-ld/WorkflowPolicyRevision"`,
  `WORKFLOW_POLICY_REVISION_SLUG = "workflow-policy-revisions"`,
  `STATE_FIELDS = ("initial_states", "states", "transitions", "restrict_update")`.
- Produces `scrud_django.registration.workflow_policy_revision_resource_type(force=False) -> ResourceType`.
- No new endpoint code: `built_in_type_specs()` (ninja's `api()`) and
  `built_in_resource_type_urls()` (DRF) serve it from `_BUILT_INS`.

- [ ] **Step 1: Write the failing tests** in `tests/test_policy_revisions.py`,
  using the `front_end` fixture and a superuser client:
  - `test_revision_routes_are_served`: `GET` the list at
    `workflow-policy-revisions` answers 200 with an empty list on both front
    ends; the services catalog lists the type IRI; its schema `Link` resolves.
  - A parity case in `tests/test_front_end_parity.py` replaying a GET of the
    list and of a revision stored with `ResourceRegistration`.
- [ ] **Step 2: Run them, expect FAIL** —
  `uv run pytest tests/test_policy_revisions.py -q` (no such route).
- [ ] **Step 3: Implement.** The schema: draft-04 like
  `WorkflowPolicy-schema.json`, properties `rbac_context` (string), `policy`
  (string, the policy's key), `revision` (integer), and the four state
  fields reusing that file's definitions (copied; `$ref`s stay inside the
  document); required `initial_states`, `states`, `transitions` only
  (`policy` and `revision` are typed but their presence is checked by the
  core in Task 2, so its refusals name them); `additionalProperties: false`. The ld context mirrors
  `WorkflowPolicy-ld.json`. Check the tests that enumerate built-ins
  (`grep -rn "_BUILT_INS\|built_in_type_specs\|indexing-policies" tests`)
  and add the new slug where they list every built-in.
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_revisions.py tests/test_front_end_parity.py tests/test_type_registration.py tests/test_default_urls.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(workflow): serve the WorkflowPolicyRevision built-in type (#62)`.

### Task 2: Draft a revision — validation, numbering, immutability, the lock

**Files:**
- Create: `scrud_django/core/policy_revisions.py`
- Modify: `scrud_django/core/writes.py:536-537` (`validate_write` calls
  `validate_revision_write` for the revision type),
  `scrud_django/drf/validators.py:117-131,234-240` (DRF's
  `WorkflowValidator` calls it too, as it calls `validate_policy`),
  `scrud_django/core/writes.py:639-671,814` and
  `scrud_django/drf/mixins.py:1495-1520` (revision saves serialized under the
  policy type lock, with the locked re-check), `scrud_django/workflow.py`
  (`takes_policy_lock`), `scrud_django/registration.py:64-130`
  (`lock_if_workflow_policy`, `type_locked`),
  `scrud_django/models/resource.py:90` (delete lock)
- Test: `tests/test_policy_revisions.py`

**Interfaces:**
- Consumes Task 1's constants.
- Produces `scrud_django.workflow.takes_policy_lock(type_uri: str) -> bool`
  (true for `WorkflowPolicy` and `WorkflowPolicyRevision`); every place that
  today compares against `WORKFLOW_POLICY_TYPE_URI` *to decide whether to take
  `lock_workflow_policy_type`* calls it instead.
- Produces in `scrud_django.core.policy_revisions`:
  - `validate_revision_write(body: Mapping, stored: Resource | None, using: str) -> None`:
    refuses (`WorkflowPolicyInvalidError`) any PUT (`stored` given), then a
    POST whose `policy`, `rbac_context`, state fields or `revision` are
    wrong. Pure: it never changes `body`.
  - `policy_of_revision(body: Mapping, using: str) -> Resource` (the stored
    policy the body's `policy` names, else `WorkflowPolicyInvalidError`
    naming `policy`).
  - `next_revision(policy: Resource) -> int` (`last_revision + 1`, absent 0).
  - `revisions_of(policy_pk: int, using: str) -> list[Resource]` (pk order).
  - `record_revision(saved: Resource, using: str) -> None`: in the locked
    save, re-check that `saved.content["revision"] == next_revision(policy)`
    on the policy row locked `select_for_update` (after the type lock), then
    set the policy's `last_revision` to it through `Resource.save()`, so its
    ETag, `modified_at` and reversion history change as for any write.
    Raises `WorkflowPolicyInvalidError` (rolled back) when a concurrent draft
    took the number.

- [ ] **Step 1: Write the failing tests:**
  - `test_draft_numbers_from_one`: POST revision `1` then `2` of one policy →
    201 each; the policy's `last_revision` is `2`.
  - `test_the_number_must_be_the_next`: a first draft with `revision` `2`,
    `0` or absent → 400 `workflow-policy-invalid` whose detail names the
    expected `1`; both front ends.
  - `test_numbers_are_never_reused`: POST 1, 2, DELETE 2; a POST with `2` →
    400 naming `3`; with `3` → 201.
  - `test_a_racing_draft_is_refused_under_the_lock`: as
    `tests/test_policy_duplicates.py::test_a_racing_duplicate_is_refused_under_the_lock`
    does, with validation patched out so two drafts carry `1`: the second
    is 400 and only one revision exists.
  - `test_a_revision_cannot_be_put`: any PUT of a stored revision (changed
    or identical) → 400 `workflow-policy-invalid` with
    "a WorkflowPolicyRevision cannot be changed; draft a new revision";
    both front ends, plus a parity case.
  - `test_policy_must_be_a_stored_policy` (Review Focus 4): `policy` absent,
    `"abc"`, `"999999"`, and the key of a non-policy resource → 400 naming
    `policy` on both front ends.
  - `test_context_must_match_the_policys`: policy in `"acme"`, revision with
    `rbac_context: "other"` or absent → 400 naming `rbac_context`.
  - `test_invalid_states_are_refused_as_a_policy_is`: an undefined state in a
    transition, a reserved transition name, a condition that does not compile
    → 400 with the message `validate_policy_write` gives today.
  - `test_drafting_changes_no_write`: with a legacy policy in effect, a PUT
    of a governed resource is decided the same before and after drafting a
    revision that would refuse it.
  - `test_revision_writes_take_the_policy_type_lock`: wrap
    `lock_workflow_policy_type` and assert a revision POST and DELETE each
    call it once.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** State fields are checked by constructing
  `WorkflowPolicy({f: body[f] for f in STATE_FIELDS if f in body})`, mapping
  `ImproperlyConfigured` to `WorkflowPolicyInvalidError`. A revision's
  `rbac_context` absent means `""`. Server-side `ResourceRegistration`
  writes skip validation, as they do for policies.
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_revisions.py tests/test_policy_duplicates.py tests/test_delete_locking.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(workflow): draft numbered, immutable policy revisions (#62)`.

### Task 3: The revisioned form of `WorkflowPolicy`, and deletes

**Files:**
- Modify: `scrud_django/static/WorkflowPolicy-schema.json` (both forms),
  `scrud_django/core/workflow.py:142-178` (`validate_policy_write` takes the
  stored content), `scrud_django/core/writes.py:537` and the DRF validator's
  call (`scrud_django/drf/validators.py`) to pass it,
  `scrud_django/core/writes.py:1048-1095` (`destroy`: refuse a policy with
  revisions and an adopted revision, as `validate_write` special-cases
  `WorkflowPolicy`), `scrud_django/core/policy_revisions.py`
  (`refuse_delete(instance: Resource, using: str) -> None`, called there for
  both types), `scrud_django/exceptions.py`
- Test: `tests/test_policy_revisions.py`

**Interfaces:**
- Produces `scrud_django.workflow.is_revisioned(content: Mapping) -> bool`:
  true when none of `initial_states`, `states`, `transitions` is present.
- Changes `validate_policy_write(body, stored_pk, stored=None)` where
  `stored` is the stored content (`None` on a create).
- Produces exceptions `WorkflowPolicyInUseError(detail)` and
  `WorkflowPolicyRevisionInUseError(detail)` (409, problem types in Global
  Constraints), beside `TypeFamilyInUseError`.

- [ ] **Step 1: Write the failing tests:**
  - `test_create_a_revisioned_policy`: POST `{rbac_context, resource_type,
    name}` → 201; `adopted` absent.
  - `test_both_forms_at_once_is_refused`: a body with any of
    `initial_states`/`states`/`transitions` **and** `adopted` → 400; a
    legacy body missing one of the three (with no `adopted`) → 400 as today.
  - `test_name_is_required_in_the_revisioned_form`: `{resource_type}` alone
    → 400 naming `name`; `name: ""` → 400.
  - `test_adopted_must_name_one_of_its_revisions` (Review Focus 1):
    `adopted` of `true`, `"2"`, `0`, `-1`, `3` (no such revision), and the
    number of another policy's revision → 400 naming `adopted`; on a POST any
    non-null `adopted` → 400 (no revision can point at it yet).
  - `test_type_and_context_are_fixed`: a PUT of a revisioned policy changing
    `resource_type` or `rbac_context` → 400.
  - `test_no_way_back_to_the_legacy_form`: PUT of a revisioned policy with
    state fields → 400.
  - `test_last_revision_is_server_owned`: a PUT must echo the stored
    `last_revision`: omitting it (when the stored policy has one) or changing
    it → 400 `workflow-policy-invalid` naming it; echoing it → 200. A policy
    with none stored may omit it. (Validation stays pure: no body mutation.)
  - `test_an_adopted_revision_cannot_be_deleted`: 409
    `workflow-policy-revision-in-use`; after the policy un-adopts it, 204.
  - `test_a_policy_with_revisions_cannot_be_deleted`: 409
    `workflow-policy-in-use` naming how many; after deleting them, 204.
  - `test_legacy_policies_are_unchanged`: create, PUT (taking effect at
    once), DELETE a legacy policy, as today, with `name` optional.
  - Review Focus 5: `test_unadopt_and_revision_delete_serialize`
    (PostgreSQL/MySQL; skip on SQLite).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Schema: keep `resource_type` required; drop
  the state fields from top-level `required` and express "legacy needs all
  three, revisioned needs `name`" in `validate_policy_write` (clearer errors
  than a draft-04 `oneOf`); add `name` (string), `adopted` (integer or
  null), `last_revision` (integer). Conversion (a legacy stored policy PUT
  in the revisioned form) is allowed here; its check comes in Task 5.
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_revisions.py tests/test_workflow_policy.py tests/test_policy_duplicates.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(workflow): the revisioned form of WorkflowPolicy, and its deletes (#62)`.

### Task 4: Every answer follows the adopted revision

**Files:**
- Modify: `scrud_django/workflow.py` (`WorkflowPolicy.__init__`,
  `CompiledPolicyCache.get`, `workflow_policies_for`),
  `scrud_django/exceptions.py:958-1005` (`StoredPolicyReference`),
  `scrud_django/core/workflow.py:491-519` (`errors_hidden_unless_readable`)
- Test: `tests/test_policy_adoption.py` (new), `tests/test_policy_cache.py`

**Interfaces:**
- Changes `WorkflowPolicy(policy, resource=None, default_for=None, revision=None)`:
  `revision` is the adopted `WorkflowPolicyRevision` resource; `policy` is
  then the revision's state fields, `resource` the **policy** resource.
- `workflow_policies_for` yields, for a revisioned stored policy, the
  compiled adopted revision; with nothing adopted, the settings default; an
  `adopted` naming no revision of that policy raises `ImproperlyConfigured`
  for that context (as duplicates do). The revisions are read on the write
  database (`router.db_for_write(Resource)`), as policies are.
- `CompiledPolicyCache.get(resource, revision=None)` keys by
  `(resource.pk, resource.etag, resource.modified_at, revision.pk, revision.etag, revision.modified_at)`
  when `revision` is given.
- `StoredPolicyReference(resource, revision=None)`; `.revision_number -> int | None`;
  URL, equality and hash unchanged (the policy's pk and ETag).
  `WorkflowPolicy.reference` passes its `revision`, so
  `ContextDecision.policy` (and through it `scrud_post_save` and actions)
  carries the revision.
- Workflow errors from a revisioned policy include the revision number in
  their message and, where the error body names the policy, a `revision`
  member.

- [ ] **Step 1: Write the failing tests:**
  - `test_four_answers_follow_adoption`: a revisioned policy adopting
    revision 1 (`draft → review` by `submit`); revision 2 renames `submit`
    to `send` and removes `withdraw`. Before adopting 2, a user granted
    `scrud_workflow` `["submit"]`: the PUT is allowed, `may_act` answers yes
    for `submit`, `actionable` includes the resource, `my-work/mine/` lists
    it. After a PUT adopting 2: the PUT is refused, `may_act` lists `send`
    as no, `actionable` excludes it, my-work omits it. Granted `["send"]`
    instead: all four flip the other way.
  - `test_nothing_adopted_falls_back_to_the_default`: with a settings
    default for the type, a revisioned policy with `adopted: null` leaves
    writes decided by the default.
  - `test_errors_name_the_revision`: a refused transition's message names
    revision 2.
  - `test_states_hidden_without_read_on_the_revision`: a writer with
    `http.GET` on `WorkflowPolicy` but not `WorkflowPolicyRevision` gets the
    hidden error (`HiddenWorkflowTransitionError`'s body); with both, the
    full one. Both front ends.
  - In `tests/test_policy_cache.py`: adopting another revision compiles it
    (a cache miss), re-reading an unchanged one does not.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** `errors_hidden_unless_readable` hides when the
  writer may not GET the policy **or** (for a revisioned one) the adopted
  revision, each in its own contexts (`may_read_in_context`).
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_adoption.py tests/test_policy_cache.py tests/test_moves.py tests/test_my_work.py tests/test_core_decisions.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(workflow): writes, may_act and my-work follow the adopted revision (#62)`.

### Task 5: The stranded-instance check (resources)

**Files:**
- Create: `scrud_django/core/adoption.py`
- Modify: `scrud_django/core/writes.py:657-671` (`serialized_policy_save`
  gains `prior`), `scrud_django/drf/mixins.py:1505-1520` (pass it),
  `scrud_django/exceptions.py`, `docs/follow-ups.md`
- Test: `tests/test_policy_adoption.py`

**Interfaces:**
- Produces `scrud_django.core.adoption.STRANDED_CAP = 100`,
  `adopts(prior: Mapping | None, saved: Mapping) -> bool` (true when the
  saved content is revisioned and its `adopted` differs from the prior's,
  a legacy prior counting as different),
  `check_adoption(saved: Resource, prior: Mapping | None, using: str) -> None`
  (raises `WorkflowRevisionStrandsError`), and
  `stranded_resources(type_uri: str, context: str, policy: WorkflowPolicy, using: str) -> Iterator[dict]`
  yielding `{"key": str, "href": str | None, "states": list[str]}`.
- Produces `WorkflowRevisionStrandsError(*, revision: int | None, count: int, stranded: list[dict], detail: str)`
  whose `response_data` adds `revision`, `count`, `stranded`; detail text as
  the spec's example: `Revision 3 of workflow policy 'review-approve' leaves 2 resources of <iri> in context 'acme' in no state or in several: 41, 57.`
  (for un-adopting: `The settings default for <iri> leaves …`).
- `serialized_policy_save(save, using, *, lock=None, prior=None)`: after the
  save and the uniqueness re-check, `check_adoption(saved, prior, using)`.

- [ ] **Step 1: Write the failing tests:**
  - `test_adoption_refused_lists_stranded`: instances in no state and in two
    states under revision 2 → 409 with the exact `type`, `title`,
    `revision: 2`, `count: 2`, `stranded` entries (key, href, states), and
    `adopted` unchanged afterwards. Both front ends.
  - `test_cap_and_count`: 101 stranded → `count: 101`, 100 entries.
  - `test_only_the_policys_context`: a stranded instance in another context
    does not refuse; one in a list of contexts including the policy's does.
  - `test_non_mapping_content_is_stranded` (Review Focus 2).
  - `test_rename_only_is_not_scanned` and
    `test_adopt_and_rename_together_is_scanned` (Review Focus 3; assert the
    scan with a wrapped `stranded_resources`).
  - `test_superusers_are_refused_too`.
  - `test_unadopting_checks_the_default` (default present, stranding → 409)
    and `test_unadopting_without_a_default_is_not_checked`.
  - `test_converting_a_legacy_policy_is_an_adoption`.
  - `test_server_side_saves_are_not_checked`: `ResourceRegistration` writes
    skip it, as they skip policy validation today.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Select candidates by `ResourceContext` rows plus
  the `stored_policies_in`-style content fallbacks, compare contexts again
  with `rbac_contexts_of`, then lock their rows by key in batches
  (`select_for_update` on `Resource._base_manager` filtered by `pk__in`, as
  `models/resource.py` locks for deletes, so MySQL does not lock the joined
  type row) and evaluate `policy.matching_states(content, policy.state_expressions)`
  on the locked content. Links via `core.urls.type_reverse(..., "detail", key=...)`,
  `None` on `NoReverseMatch`. Record follow-up `adoption-create-race` in
  `docs/follow-ups.md` (a create committing between the scan and the
  adoption's commit is not seen; `type_locked`'s `FOR NO KEY UPDATE` does
  not block PostgreSQL's `FOR KEY SHARE`; the test that would expose it: a
  create paused after its insert while an adoption commits).
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_adoption.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(workflow): refuse an adoption that strands resources (#62)`.

### Task 6: The stranded check covers an app's own models

**Files:**
- Modify: `scrud_django/core/transitions.py` (a public lookup of governed
  models), `scrud_django/core/adoption.py`
- Test: `tests/test_policy_adoption_own_models.py` (uses
  `tests/own_models.py` / `tests/own_model_urls.py`)

**Interfaces:**
- Produces `scrud_django.core.transitions.governed_models(iri: str) -> list[tuple[type[Model], Governed]]`:
  each model governed under `iri` with the registration that decides its
  writes (`governing(model, iri, versioned=True)` when versions govern it,
  else its unversioned `Governed`).
- Produces `stranded_rows(type_uri, context, policy, using) -> Iterator[dict]`
  yielding `{"model": "app_label.Model", "key": str, "href": None, "states": list[str]}`
  (plus `"error": "<ExceptionClass>"` when `state_of` or `contexts_for`
  raised); `check_adoption` chains it after `stranded_resources` under one
  `count` and cap.

- [ ] **Step 1: Write the failing tests:** a governed own model with rows in
  the policy's context, one in no state → 409 naming it by model and key with
  `href: null`; a row in another context is ignored; a row whose `state_of`
  raises is stranded with its `error`; a row with no contexts is not checked;
  with every row in one state the adoption succeeds.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** Scan `model._default_manager.using(using)`,
  filter by `contexts_for` in Python, then lock the matches by pk
  (`select_for_update`) and evaluate `state_of` on the locked rows.
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_adoption_own_models.py tests/test_ninja_own_models.py tests/test_core_governed.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(workflow): the adoption check covers governed own models (#62)`.

### Task 7: System checks for revisions

**Files:**
- Modify: `scrud_django/checks.py:225-360` (`check_stored_workflow_policies`)
- Test: `tests/test_policy_revision_checks.py`

**Interfaces:**
- E005 also reports a stored `WorkflowPolicyRevision` whose state fields do
  not pass `WorkflowPolicy`'s checks: `WorkflowPolicyRevision pk <pk> (revision <n> of policy <policy pk>) does not pass WorkflowPolicy's checks: <error>`.
- New `scrud_django.E021`: a revisioned policy whose `adopted` names no
  revision of its own: `WorkflowPolicy pk <pk> for <iri> in context <ctx> adopts revision <n>, which it does not have.`,
  hint: PUT it adopting one of its revisions (or `null`); until then its
  type's writes there fail with ImproperlyConfigured.
- E002, E003 and W001 apply to both policy forms unchanged; E005 does not
  report a revisioned policy for lacking state fields.

- [ ] **Step 1: Write the failing tests** for each message above, via
  `checks.run_checks(databases=["default"])`, with rows stored through
  `ResourceRegistration` past the API.
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `uv run pytest tests/test_policy_revision_checks.py tests/test_policy_duplicates.py -q` — PASS.
- [ ] **Step 5: Commit** — `feat(checks): report invalid revisions and missing adopted ones (#62)`.

### Task 8: Separable grants, a policy over policies, and the docs

**Files:**
- Test: `tests/test_policy_adoption.py`
- Modify: `README.md` ("Workflow policies" ~2672, the administrative warning
  ~2708, "Workflow actions" ~2747 for renamed transitions), `CLAUDE.md`
  (one sentence in the workflow architecture paragraph naming
  `core/policy_revisions.py` and `core/adoption.py`), `docs/follow-ups.md`
  (`adoption-grant-scan`: adoption does not report grants naming dropped
  transitions)

- [ ] **Step 1: Write the failing tests:**
  - `test_drafter_cannot_adopt`: a role with `http.GET`/`http.POST` on
    `WorkflowPolicyRevision` only → its PUT of the policy is 403; its POST
    of a revision 201.
  - `test_adopter_cannot_draft`: `http.PUT` on `WorkflowPolicy` only → a
    revision POST is 403; its adopting PUT 200.
  - `test_a_policy_over_policies_governs_adoption`: a legacy
    `WorkflowPolicy` whose `resource_type` is
    `http://api.openteams.com/json-ld/WorkflowPolicy` with states `idle`
    (`adopted == null`) and `live` (`adopted != null`), transition `go_live`;
    a user granted `scrud_workflow` `["__SAME_STATE__"]` cannot adopt (400
    `workflow-transition-invalid`), one granted `["go_live"]` can.
- [ ] **Step 2: Run, expect FAIL or PASS** — these pin behaviour the earlier
  tasks should already give; a failure is a bug in them, fixed here.
- [ ] **Step 3: Write the docs** per the spec's section 7 and sections 1–6,
  including the grant table (spec §5), the refusal body (spec §3), that the
  refusal names instances whatever the adopter may read, and that adopting
  re-points `scrud_workflow` grants and `on_transition` actions by name.
- [ ] **Step 4: Run** `uv run pytest -q`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`,
  `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run --group docs sphinx-build -W -b html docs docs/_build`,
  `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`
  — all pass, no migration.
- [ ] **Step 5: Commit** — `docs(workflow): policy revisions, adoption and their grants (#62)`.

After Task 8, before any MR: run the PostgreSQL, MySQL and MariaDB suites
with the Docker-network runner (memory "scrud DB suites: isolated copies":
a copy of the tree per container, timeout 7200), and ask the owner before
opening the follow-up issue for "one policy, many types or a family".
