# Grant conditions that read the requester (#60) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every grant condition scrud evaluates can read the operation's facts:

- `requester` and `action`;
- `stored`, the content before the operation, and `proposed`, what it writes;
- `prior_states` and `transition`, from the workflow.

`scrud_workflow` takes a `when` that reads the same facts, scrud registers the CEL function `changed`, and refusals carry their conditions' messages.

**Architecture:**

- **The hook.** scrud plugs `scrud_django.core.facts.request_fields` into scoped-rbac's `SCOPED_RBAC["REQUEST_FIELDS"]` hook (scoped-rbac #73, 0.13.x). It extends scoped-rbac's default (`requester`) with the operation's facts.
- **Recording the facts.** A write records them on the request before its first check: its body, then the stored content once the row is looked up. Every check of that write, the post-save check included, reads the same facts. A read or delete derives `stored` from the resource being checked.
- **`when`.** The `scrud_workflow` operator evaluates `when` while the workflow check authorizes a transition, with the same fields.
- **Messages.** scoped-rbac's `AccessDenied.reasons` and a new `WorkflowTransitionError.reasons` are rendered as a `reasons` member by every front end, and the UI shows them.

**Tech Stack:** Python 3.13 (CI 3.11–3.13), Django, django-ninja, DRF (optional extra), django-scoped-rbac ≥ 0.13.1, cel-expr-python, pytest with safetydance.

**Spec:** `docs/superpowers/specs/2026-12-06-requester-grant-conditions-design.md`. Upstream plan: `django-scoped-rbac`, `docs/superpowers/plans/2026-12-06-requester-fields.md`, branch `docs/73-requester-fields-design`, which this plan consumes.

## Global Constraints

- **Fact names**, which are reserved, and scrud's values win: `requester`, `action`, `stored`, `proposed`, `prior_states`, `transition`.
- **`requester`** is scoped-rbac's: `{"iri": ...}`, or `null`.
- **`action`** is the permission's action IRI.
- **`stored`** is the content before the operation, as it is in the context being evaluated, or `null`.
- **`proposed`** is what the operation writes, as it is in that context, or `null`.
- **`prior_states`** is a list of state names, `[]` with no `stored` or no policy.
- **`transition`** is set only inside the workflow check, `null` elsewhere.
- **Facts describe the operation, not the check.** In every check of one write, the post-save check included, `stored` is the pre-write content.
- **`when`:** an optional string on the `scrud_workflow` configuration. It is evaluated only in the workflow check.
  - A non-string or uncompilable `when` makes the condition invalid: it denies everywhere and is logged at ERROR once per value, like a malformed `authorized_transitions`.
  - A result that is not `true` refuses.
- **`changed(stored, proposed, keys)`:** true when any key in `keys` differs between the two mappings. A key present on one side only counts as changed. With `stored` `null`, every key present in `proposed` counts.
- **Messages:** a `reasons` member (a list of `str`) on 401, 403 and workflow-refusal problems, present only when non-empty, the same on both front ends.
  - No reasons on a hiding 404 or on `HiddenWorkflowTransitionError`.
  - A refusal with no messages answers exactly as today.
- **Reserved names in types:**
  - A code-declared type whose JSON Schema declares a top-level property with a reserved name gets the Warning `scrud_django.W013`.
  - A `TypeDefinition` whose `schema` does so is refused with a 400 (`TypeDefinitionInvalidError`).
- **`REQUEST_FIELDS` not configured:** a hook other than scrud's gets the Warning `scrud_django.W014`, unless it is marked with `request_fields.extends`.
- **Domain logic in `scrud_django/core/`.** CLAUDE.md test conventions. Every generic suite takes `front_end`, with parity coverage.
- **Commits:** subjects end with `(#60)`. No push, MR, merge or release without the owner's go-ahead.
- **Before the MR:** run the PostgreSQL, MySQL and MariaDB suites with the Docker-network runner script.
- **Ordering:** develop against the local scoped-rbac worktree (Task 1). The MR waits for scoped-rbac's release on PyPI and the lower bound `django-scoped-rbac>=0.13.1` (Task 7).

## Review Focus

1. **A write that moves a resource out of a context.** In that context's checks, `stored` is the content as it was there and `proposed` as it is written. Test in Task 2.
2. **A resource stored in several contexts** (a list `rbac_context`). Each context's evaluation reads `stored` and `proposed` with that context as their `rbac_context`. Test in Task 2.
3. **A type with no workflow policy in the context.** `prior_states` is `[]`, a `when` using `prior_states.exists(...)` is `false` and refuses cleanly, and no error is logged. Test in Task 4.
4. **A superuser.** They are unaffected by `when` and by conditions, as today: a write refused for everyone else succeeds. Test in Task 4.
5. **An anonymous requester refused by a condition with a message.** They get 401 with `reasons` on both front ends. Test in Task 5.

---

### Task 1: Develop against scoped-rbac's request fields

**Files:**
- Modify: `pyproject.toml` and `uv.lock`: a temporary `[tool.uv.sources]` entry, `django-scoped-rbac = { path = "../django-scoped-rbac-requester-fields", editable = true }`. It must be its own commit, so Task 7 can replace it.

- [ ] **Step 1:** Add the source entry, then run `uv sync`.
- [ ] **Step 2:** Run `uv run python -c "from scoped_rbac import access; print(access.RequestPolicy, access.default_request_fields)"`. Expected: both names print. If they don't, the upstream plan's Task 1 isn't done yet; stop and report.
- [ ] **Step 3:** Run `uv run pytest -q`. Expected: the same result as on `develop`. A failure here is an upstream regression; report it, don't fix it here.
- [ ] **Step 4: Commit** `build: develop against the local scoped-rbac request-fields branch (temporary) (#60)`.

### Task 2: The operation's facts, through the hook

**Files:**
- Create: `scrud_django/core/facts.py`.
- Modify: `scrud_django/core/writes.py`: record the facts in `check_write_request` (`proposed`) and once the row is looked up in `item_write_answer` (`stored`). Keep them through `validate_write` and `save_checked`, and clear them when the write ends, however it ends.
- Modify: the DRF adapter (`scrud_django/drf/views.py` or `mixins.py`): record the body in `initial()` before the permission checks, and `stored` in `get_object()` before the object checks, for PUT and POST.
- Modify: `scrud_django/ninja/workflow.py` (`ModelWorkflow.write`): record the same.
- Modify: `scrud_django/checks.py` and `apps.py`: the Warning `scrud_django.W014`.
- Modify: `tests/settings.py`: `SCOPED_RBAC["REQUEST_FIELDS"] = "scrud_django.core.facts.request_fields"`.
- Test: `tests/test_request_facts.py` (new).

**Interfaces:**
- Produces, in `scrud_django.core.facts`:
  - `RESERVED_NAMES: frozenset[str]`: `{"requester", "action", "stored", "proposed", "prior_states", "transition"}`.
  - `request_fields(request, *, permission, context, resource) -> dict`, the hook. It is scoped-rbac's `default_request_fields(...)` result plus:
    - `action`: `permission.action`.
    - `stored` and `proposed`:
      - For a recorded write (POST or PUT), from the record.
      - Otherwise, `stored` is the resource's content and `proposed` is `None`. The content is `resource.to_cel()`, the mapping itself, or `None`.
      - Both are presented with `context` as their `rbac_context`, through `core.authz.in_context` or `with_context`, as conditions read content today.
    - `prior_states`: computed only when the requester's policy text mentions `prior_states`, checked once per request over `json.dumps(policy_for(request).to_json())`, and otherwise `[]`.
      - The value is `matching_states` of the policy `workflow.workflow_policy_for(permission.resource_type, context)`, applied to `stored`.
      - It is `[]` with no `stored` or no policy.
    - `transition`: `core.authz.current_transition()`.
  - `request_fields.extends = True`, the attribute W014 looks for. An application's hook that calls `request_fields` sets it too.
  - `record_write(request, *, proposed: Mapping | None = None, stored: Mapping | None = None) -> None`. It can be called again, and each call updates the fields it is given.
  - `recorded_write(request) -> WriteFacts | None`.
  - `clear_write(request) -> None`.
  - `WriteFacts`: a frozen dataclass of `stored` and `proposed`. Each is a snapshot (`core.decisions.snapshot_content`).

- [ ] **Step 1: Write the failing tests** in `tests/test_request_facts.py`. Most are parametrized over `front_end`.
  - Use a type served on both front ends (the partner-profiles fixtures of `tests/test_object_checks.py`) with grants built like `client_with`.
  - `test_get_reads_requester_and_stored`: grant `http.GET` with condition `stored.owner == requester.iri && action == "http.GET"`. The detail is 200 for an owned resource, 404 for another, and the list shows only owned ones.
  - `test_put_hands_over_ownership`: grant `http.PUT` with condition `stored.owner == requester.iri`. The owner's PUT setting `owner` to another user's IRI is 200: the post-save check reads the pre-write `stored`.
  - `test_put_reads_proposed`: grant `http.PUT` with condition `proposed.display_name != "forbidden"`. That value is refused, and any other is allowed.
  - `test_delete_reads_stored`: grant `http.DELETE` with condition `stored.owner == requester.iri`. The owner deletes (204); for another resource the answer is 403 when it is readable.
  - `test_a_body_cannot_set_a_fact`: a body carrying `stored`, `proposed`, `requester`, `prior_states` or `transition` does not change any decision above.
  - `test_moving_out_of_a_context_reads_it_there`: a resource in `"a"`, PUT with `rbac_context` `"b"`.
    - The user holds `http.PUT` in `"a"` with condition `stored.rbac_context == "a" && stored.owner == requester.iri`, and an unconditional `http.PUT` in `"b"`.
    - The owner's move succeeds: the object check in `"a"` reads `stored` as it is there.
    - Another user's move is 403.
  - `test_each_context_of_a_multi_context_resource`: a resource with `rbac_context: ["a", "b"]`, with a condition `stored.rbac_context == "b"` granted in `"b"` only. A GET is allowed through `"b"`.
  - `test_facts_are_cleared_after_a_write`: after a PUT, `recorded_write(request) is None`, including after a write refused in its post-save check.
  - `test_unconfigured_hook_warns`: under `override_settings` with no `REQUEST_FIELDS`, `checks.run_checks()` includes `scrud_django.W014`. With `request_fields`, or a hook marked `extends = True`, it does not.
  - `test_own_model_reads_facts` (ninja): through `tests/own_models.py`'s router, a PUT conditioned on `stored.name == requester.iri` is allowed for the named user and refused for another.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_request_facts.py -q`
Expected: FAIL (`ModuleNotFoundError: scrud_django.core.facts`).

- [ ] **Step 3: Implement Task 2's interfaces.** Register W014 in `apps.py` next to the other checks.

- [ ] **Step 4: Run them, the suite and ruff**

Run: `uv run pytest tests/test_request_facts.py -q`, then `uv run pytest -q`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`
Expected: all PASS.

- [ ] **Step 5: Commit** `feat: grant conditions read the operation's facts (requester, stored, proposed, states) (#60)`, with the test file, `core/facts.py`, `core/writes.py`, the DRF adapter, `ninja/workflow.py`, `checks.py`, `apps.py` and `tests/settings.py`.

### Task 3: An item write's request check defers what it cannot decide

**Files:**
- Modify: `scrud_django/core/requirements.py` (`GrantsLeaf.has_permission`) and `core/resources.py` (`check_request`, which knows `list_route`). The PUT request check on an item route calls `access.authorize_request(..., list_request=True)`, so an undetermined decision passes.
- Modify: the DRF adapter. Add `scrud_django.drf.permissions.ItemWriteDefers(IsAuthorized)`, which overrides only `has_permission` and does the same for PUT on a detail action. Make it the scrud views' `permission_classes`. It overrides neither `has_context_permission` nor `reads_each_context`, so the core still trusts it (`ViewLeaf`).
- Test: `tests/test_item_write_request_check.py` (new).

**Interfaces:**
- Consumes: the facts from Task 2.

- [ ] **Step 1: Write the failing tests.** Each is parametrized over `front_end`.
  - `test_a_stored_condition_decides_a_put`: grant `http.PUT` with condition `stored.owner == requester.iri` only. That condition is undetermined in the request check, because `stored` is `null` before the lookup. The owner's PUT is 200, and another readable resource's PUT is 403.
  - `test_the_post_save_check_is_final`: grant `http.PUT` with condition `name == "ok"`. A PUT whose body omits `name`, of a stored resource named `"ok"`:
    - is undetermined in the request check;
    - passes the object check, which reads the stored `"ok"`;
    - is refused by the post-save check (403), and the row is unchanged.
  - `test_creates_do_not_defer`: grant `http.POST` with condition `name == "ok"`. A POST without `name` is 403, as today.
  - `test_drf_permission_class_is_still_trusted` (DRF): `core.requirements` treats the scrud views' permission as asking the grants (`ViewLeaf`), as `tests/test_authz.py` checks for `IsAuthorized`.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_item_write_request_check.py -q`
Expected: FAIL. The first test is 403 for the owner.

- [ ] **Step 3: Implement** the changes listed above.

- [ ] **Step 4: Run them, the suite and the parity suites**

Run: `uv run pytest -q` and `SCRUD_TEST_NO_DRF=1 uv run pytest -q`
Expected: PASS. Existing tests in `tests/test_object_checks.py` and `tests/test_front_end_parity.py` pass unchanged.

- [ ] **Step 5: Commit** `feat: an item PUT's request check defers an undetermined condition to its object and post-save checks (#60)`.

### Task 4: `changed`, and `when` on `scrud_workflow`

**Files:**
- Create: `scrud_django/core/cel_functions.py`, with `changed`.
- Modify: `scrud_django/apps.py`: in `ready()`, `register_cel_function("changed", changed_decl)` beside `register_operator`.
- Modify: `scrud_django/core/authz.py`:
  - a context variable holding `(request, permission, context)` while `allowed()` asks the policy in the workflow check;
  - `authorized_transitions` evaluates `when`;
  - a malformed `when` is reported like `_report_malformed`.
- Modify: `scrud_django/core/workflow.py`: `allowed()` and `allowed_on()` set the context variable around the policy question.
- Modify: `README.md`, the `scrud_workflow` section (around line 2024): `when`, the facts, `changed`, and the assignee and assigner example from the spec.
- Test: `tests/test_workflow_when.py` (new).

**Interfaces:**
- Produces:
  - `scrud_django.core.cel_functions.changed(stored, proposed, keys) -> bool`, and `changed_decl`, a `cel.FunctionDecl` with overloads for `(map, map, list)` and `(null, map, list)`.
  - In `authorized_transitions(resource, configuration)`: when `configuration` has `"when"` and the current transition is a real one, it returns `False` unless the compiled `when` evaluates to `True`. The activation is `{**plain_body(resource), **facts.request_fields(request, permission=..., context=..., resource=resource)}`.
  - Compiled `when` expressions are cached by text, compiled in `scoped_rbac.conf.cel_environment()`.

- [ ] **Step 1: Write the failing tests.**
  - `changed`, unit tests, parametrized:
    - `changed({"a": 1}, {"a": 1}, ["a"]) is False`
    - `changed({"a": 1}, {"a": 2}, ["a"]) is True`
    - `changed({"a": 1}, {}, ["a"]) is True`
    - `changed({}, {}, ["a"]) is False`
    - `changed(None, {"a": 1}, ["a"]) is True`
    - `changed(None, {}, ["a"]) is False`
    - and, through a CEL grant, `!changed(stored, proposed, ['a'])` allows an update leaving `a` alone.
  - `test_when_narrows_listed_transitions` (`front_end`): a policy whose state `filling` holds `assignees`. A Participant grant has `authorized_transitions: ["__SAME_STATE__", "submit"]` and `when: "prior_states.exists(s, s in stored.assignees && stored.assignees[s] == requester.iri)"`.
    - The assignee's in-place update and submit succeed.
    - A non-assignee's are refused with `WorkflowTransitionError` (400).
  - `test_assigner_reassigns_but_cannot_answer` (`front_end`): the Assigner holds `__SAME_STATE__` with `when: "!changed(stored, proposed, ['answers', 'submitted', 'review'])"`.
    - Changing `assignees` succeeds.
    - Changing `answers` is refused.
  - `test_no_policy_prior_states_is_empty`: on a type without a policy, a CEL grant `prior_states == []` allows, and no ERROR or WARNING is logged.
  - `test_without_when_grants_are_unchanged`: the existing `scrud_workflow` tests pass unchanged. They are run here, not edited.
  - `test_malformed_when_denies_and_logs_once`: with `when` `5` or `"not ("`, the write is refused, and two requests log one ERROR (`caplog`).
  - `test_when_is_not_asked_in_covered_checks`: a `when` that would be false on the body alone (it reads `stored`), with an allowed transition, passes the request and object checks. The workflow check decides.
  - `test_superuser_bypasses_when`: a superuser's write that every `when` would refuse succeeds.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_workflow_when.py -q`
Expected: FAIL.

- [ ] **Step 3: Implement** the changes listed above, and the README section.

- [ ] **Step 4: Run them, the suite, and both README test modules**

Run: `uv run pytest -q` and `SCRUD_TEST_NO_DRF=1 uv run pytest -q`
Expected: PASS. `tests/test_readme_*` pass.

- [ ] **Step 5: Commit** `feat: scrud_workflow's when, and the changed CEL function (#60)`.

### Task 5: Refusals carry their messages, on every front end and in the UI

**Files:**
- Modify: `scrud_django/core/errors.py`. `access_error_answer` adds `reasons` to the 401 and 403 problems, and to the native body when it is a `dict` with uniform errors off. They come from `exc.reasons`, else `access.recorded_reasons(request)`.
- Modify: `scrud_django/exceptions.py`. `WorkflowTransitionError.__init__` gains `reasons: Sequence[str] = ()`, which its problem renders as `reasons` when non-empty. `HiddenWorkflowTransitionError` always has `()`.
- Modify: `scrud_django/core/workflow.py` (`authorize`). On refusal it passes `access.refusal_reasons(request, permission, [rbac_context], resource)`, computed inside the same transition and condition scope as the refused question.
- Modify: `scrud_django/drf/exceptions.py`: the same `reasons` on DRF's answers, for parity.
- Modify: `scrud_django/ui/html.py` and `pages.py`: the refusal the UI renders lists the reasons, escaped, under the error's title.
- Test: `tests/test_refusal_reasons.py` (new).

**Interfaces:**
- Consumes: `access.AccessDenied.reasons`, `access.refusal_reasons`, `access.recorded_reasons` (upstream Tasks 3 and 4), and `when` (Task 4).

- [ ] **Step 1: Write the failing tests.** Each is parametrized over `front_end`, unless marked.
  - `test_403_carries_the_grant_message`: a PUT grant with condition `stored.owner == requester.iri` and message `"Only the owner can change it."`, plus a GET grant. Another user's PUT is 403 with `body["reasons"] == ["Only the owner can change it."]`.
  - `test_workflow_refusal_carries_when_messages`: the Participant grant from Task 4 with message `"Only the assignee of the checklist's current step can change it."`. A non-assignee's update is 400 with `code == "workflow_transition_invalid"` and that message in `reasons`.
  - `test_hidden_refusals_carry_none`: without a GET grant, the 404 has no `reasons`. A refused write on a resource whose policy the requester cannot read is `HiddenWorkflowTransitionError`, also without `reasons`.
  - `test_anonymous_gets_401_with_reasons`.
  - `test_no_messages_answer_as_before`: the body equals what `develop` answers. Compare against a literal copied from an existing 403 test.
  - `test_front_ends_agree`: the parity harness of `tests/test_front_end_parity.py` replays one 403 and one workflow refusal against both front ends and compares exactly.
  - `test_ui_shows_reasons` (UI, `force_login`): a refused htmx PUT to the item page shows `"Only the owner can change it."` in the response HTML.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_refusal_reasons.py -q`
Expected: FAIL (`KeyError: 'reasons'`).

- [ ] **Step 3: Implement** the changes listed above.

- [ ] **Step 4: Run them, the suite and the no-DRF suite**

Run: `uv run pytest -q` and `SCRUD_TEST_NO_DRF=1 uv run pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit** `feat: refusals carry their conditions' messages, on both front ends and the UI (#60)`.

### Task 6: Reserved names

**Files:**
- Modify: `scrud_django/checks.py` and `apps.py`: the Warning `scrud_django.W013`, registered with `checks.Tags.database`. For each registered JSON type whose schema's `properties` names a member of `facts.RESERVED_NAMES`, it names the type IRI and the property.
- Modify: `scrud_django/core/type_definitions.py` (`prepare_definition_write`): refuse a `schema` whose top-level `properties` names a reserved name, with `TypeDefinitionInvalidError` (400). The message names the property and says the name is reserved for grant conditions.
- Test: `tests/test_reserved_fact_names.py` (new).

- [ ] **Step 1: Write the failing tests.**
  - `test_w013_names_a_code_type_declaring_a_reserved_property`: a test URLconf registering a JSON type whose schema has `properties.requester` gets one W013 naming it. A type without one gets none.
  - `test_type_definition_with_reserved_property_is_refused` (`front_end`): POSTing a `TypeDefinition` whose `schema.properties` has `stored` is 400, and no `ResourceType` row is written.
  - `test_nested_reserved_names_are_fine`: `properties.meta.properties.stored` is accepted. Only top-level properties are reserved.
- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_reserved_fact_names.py -q`
Expected: FAIL.

- [ ] **Step 3: Implement** W013 and the refusal.
- [ ] **Step 4: Run** `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: reserve the fact names: W013 for code types, a 400 for type definitions (#60)`.

### Task 7: Docs, release notes, and the released dependency

**Files:**
- Modify: `README.md`, near "Grant roles" (around line 2017), a section "Conditions that read the requester and the operation":
  - the facts table;
  - the `REQUEST_FIELDS` setting and W014;
  - facts describe the operation;
  - the item-PUT deferral;
  - `reasons`;
  - the reserved names, W013 and the `TypeDefinition` refusal.
- Modify: `CLAUDE.md`: one paragraph in Architecture naming `core/facts.py` and the recording points.
- Modify: `docs/release-notes.md`: the additions, and the shadowing of reserved names as a change.
- Modify: `pyproject.toml` and `uv.lock`: remove the Task 1 source entry, and require `django-scoped-rbac>=0.13.1`. **Only after scoped-rbac 0.13.1 is on PyPI**; until then, stop before Step 3 and report.

- [ ] **Step 1: Write** the README, CLAUDE.md and release-notes changes.
- [ ] **Step 2: Run** `uv run --group docs sphinx-build -W -b html docs docs/_build`. Expected: success.
- [ ] **Step 3:** With 0.13.1 released, replace the source entry with the lower bound and run `uv lock`, then `uv run pytest -q`.
- [ ] **Step 4: Full verification.**
  - `uv run pytest -q`, `uv run pytest -q --reverse`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`
  - `uv run ruff check .`, `uv run ruff format --check .`
  - `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`
  - the PostgreSQL, MySQL and MariaDB suites through the Docker-network runner script

  Expected: all PASS.
- [ ] **Step 5: Commit** `docs: requester and operation facts in grant conditions; require scoped-rbac 0.13.1 (#60)`, **and stop**. Push and MR wait for the owner.
