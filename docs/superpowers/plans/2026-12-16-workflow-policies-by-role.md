# Workflow policies associated with types by roles — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One stored, revisioned `WorkflowPolicy` in a new *domain form*, identified by a URN, governs writes on any type in its domain in any context whose role grants name it (#70).

**Architecture:** A URN mirrored from policy content into a unique `Resource.urn` column; a domain form of `WorkflowPolicy` validated beside #62's forms; one gathering step (`core/flows.py`) that reads a requester's role assignments and settings defaults directly (not scoped-rbac's merged policy) to find the flows their `scrud_workflow` grants name; the operator looks up its grant's flow transition from a context variable the workflow check sets; decisions, moves, events and action runs gain additive per-flow fields; adoption of a domain-form policy scans roles in reverse to find the contexts it reaches.

**Tech Stack:** Django 5.x, django-ninja and DRF, django-scoped-rbac 0.14, CEL (`cel_expr_python`), safetydance tests, PostgreSQL / MySQL / MariaDB / SQLite.

**Spec:** `docs/superpowers/specs/2026-12-16-workflow-policies-by-role-design.md` (approved 2026-12-16; read its "As planned" notes: the URN is content mirrored to a column; the property warning is a system check plus a log line).

## Global Constraints

- Every stored policy, settings default, grant without `policy`, test and README example that works today works unchanged (spec Goal 5). No existing assertion is weakened.
- Types and resources never name their workflow; nothing is added to `TypeDefinition` or instance content.
- URN form: `urn:scrud:workflow:<authority>:<name>`; prefix compared exactly, lowercase; `<authority>` has no `:`; generated form `urn:scrud:workflow:uuid:<uuid4>`.
- A write's flows are **the writer's** (their roles); superusers are outside every flow (no flow gathered, no flow transition recorded).
- A grant whose `policy` does not resolve, resolves to a type-bound policy, does not cover the grant's type, or names a policy with nothing adopted allows nothing.
- `"authorized_transitions": ["*"]` means every transition only together with `policy`; without `policy` it keeps today's meaning (a transition literally named `*`).
- Additive output only: `Move.policy`, my-work exits' `policy`, `ContextDecision.flows`, the event key `flow_transitions`, the trigger keys `workflow` and `revision`. Existing keys keep their values.
- New system checks: `scrud_django.W022` (domain type lacks a property a flow reads), `scrud_django.W023` (a role grant's `policy` is malformed, resolves to nothing, to a type-bound policy, or to a policy whose domain does not cover the type).
- `core/` imports nothing from DRF (`tests/test_core_imports.py`).
- Commands: `uv run pytest -q`, `uv run pytest -q --reverse`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check <files>`, `uv run ruff format <files>`, `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`, `uv run --group docs sphinx-build -W -b html docs docs/_build`.
- Commit messages end with `(#70)`.

## Review Focus

1. A grant naming a policy by a relative URI of another API version or mount (`/v1/workflow-policies/3/`) resolves to the same policy as its URN (Task 3 test `test_relative_uri_of_a_version_resolves`).
2. A role whose definition fails scoped-rbac's `checked_policy` contributes no flow, as it grants nothing (Task 4 test `test_invalid_role_definition_contributes_no_flow`).
3. One policy named by URN in one role and by relative URI in another is one flow, not two (Task 4 test `test_same_policy_two_references_is_one_flow`).
4. Content in two contexts where the writer's roles name different flows is decided per context (Task 5 test `test_flows_differ_per_context`).
5. A grant naming a policy with nothing adopted, then adopted: the next write uses the adopted revision with no stale compiled policy (Task 5 test `test_flow_adopted_after_grant_written`).

---

### Task 1: The URN on `Resource`

**Files:**
- Create: `scrud_django/core/urns.py`
- Modify: `scrud_django/models/resource.py` (field `urn`, mirror in `save()`), `scrud_django/core/workflow.py` (`validate_policy_write` calls the URN rules), `scrud_django/core/writes.py` (generate on create before save), `scrud_django/exceptions.py` (`ResourceUrnTakenError`)
- Create: `scrud_django/migrations/0011_resource_urn.py` (schema + data migration)
- Modify: `scrud_django/static/WorkflowPolicy-schema.json` (optional `urn` string)
- Test: `tests/test_policy_urns.py`

**Interfaces:**
- Produces:
  - `WORKFLOW_URN_PREFIX = "urn:scrud:workflow:"`
  - `is_workflow_urn(value: object) -> bool` (syntax only)
  - `generated_workflow_urn() -> str`
  - `check_policy_urn(body: Mapping, stored: Mapping | None) -> None`: raises `WorkflowPolicyInvalidError` (400) for a malformed URN or one changed or dropped on PUT.
  - `Resource.urn`: `CharField(max_length=255, null=True, unique=True, editable=False)`.
  - `ResourceUrnTakenError(ScrudException)`: 409, `type` `https://api.openteams.com/http-problem/resource-urn-taken`, title "Resource URN taken".

- [ ] **Step 1: Write the failing tests** in `tests/test_policy_urns.py`, both front ends (`front_end` fixture):
  - `test_post_without_urn_generates_one`: the POSTed legacy policy's response content has `urn` matching `^urn:scrud:workflow:uuid:[0-9a-f-]{36}$`, and `Resource.objects.get(pk=...).urn` equals it.
  - `test_post_with_urn_keeps_it`: `urn:scrud:workflow:checklists:review-and-approve` round-trips.
  - `test_duplicate_urn_is_409`: second POST with the same URN → 409, problem `type` as above.
  - `test_malformed_urn_is_400`: each of `"urn:scrud:action:a:b"`, `"urn:scrud:workflow::b"`, `"urn:scrud:workflow:a:"`, `"URN:scrud:workflow:a:b"`, `7` → 400 `workflow-policy-invalid`.
  - `test_put_changing_or_dropping_urn_is_400`.
  - `test_other_type_urn_is_ordinary_content`: a resource of a test type whose content has `urn` saves with `Resource.urn is None`.
  - `test_migration_fills_existing_policies`: use `django.db.migrations.executor.MigrationExecutor` to migrate to `0010`, create a policy row, migrate to `0011`; its content and column hold the same generated URN.

- [ ] **Step 2: Run** `uv run pytest tests/test_policy_urns.py -q`. Expected: FAIL (no field, no generation).

- [ ] **Step 3: Implement.** `Resource.save()` sets `self.urn = content["urn"]` when the type is `WORKFLOW_POLICY_TYPE_URI` and content is a mapping with a string `urn`, else `None`; a unique violation (`IntegrityError` on the `urn` index) is turned into `ResourceUrnTakenError` where the write path saves (`core/writes.py`), never by pre-checking alone (pre-check plus catch: a race must still answer 409). `validate_policy_write` calls `check_policy_urn` first. The create path inserts a generated URN into the body before validation when absent (the body the client sent is not mutated in place: copy). Migration: `AddField`, then `RunPython` over `WorkflowPolicy` resources writing content and column, reversible by clearing the column.

- [ ] **Step 4: Run** the file, then `uv run python manage.py makemigrations scrud_django scrud_django_outbox --check --dry-run`. Expected: PASS; "No changes detected".

- [ ] **Step 5: Commit** `feat: a URN for workflow policies, mirrored to a unique column (#70)`.

### Task 2: The domain form of `WorkflowPolicy`

**Files:**
- Modify: `scrud_django/workflow.py` (`is_domain_form(content) -> bool`), `scrud_django/core/workflow.py` (`validate_policy_write` dispatch; `check_policy_is_unique` skips the domain form), `scrud_django/core/policy_revisions.py` (`validate_domain_policy`; `check_type_and_context_kept` keeps `rbac_context` for the domain form), `scrud_django/static/WorkflowPolicy-schema.json` (third form: `domain` array, no `resource_type`)
- Test: `tests/test_policy_domain_form.py`

**Interfaces:**
- Consumes: Task 1's `check_policy_urn`.
- Produces:
  - `is_domain_form(content) -> bool`: a mapping with a `domain` key.
  - `domain_entries(content) -> tuple[str, ...]`.
  - `validate_domain_policy(body: Mapping, stored_pk: int | None, stored: Mapping | None, using: str) -> None`.

- [ ] **Step 1: Write the failing tests:**
  - `test_domain_policy_created`: POST `{"rbac_context": "checklists", "urn": "urn:scrud:workflow:checklists:simple", "name": "Simple", "domain": [<family prefix>, <a type IRI>]}` → 201; revisions POST and adoption PUT work as #62's revisioned form (reuse `tests/test_policy_revisions.py` helpers).
  - `test_domain_and_resource_type_is_400`; `test_domain_with_inline_states_is_400`; `test_empty_domain_is_400`; `test_unknown_domain_entry_is_400` (neither a registered type IRI nor a family prefix); `test_domain_policy_needs_name_is_400`.
  - `test_two_domain_policies_share_type_and_context`: both 201 (no uniqueness by type and context).
  - `test_domain_policy_not_found_by_type_lookup`: `workflow_policies_for(<domain type>, [ctx])` yields the settings default, not the domain policy.
  - `test_domain_policy_rbac_context_fixed`: PUT changing `rbac_context` → 400.

- [ ] **Step 2: Run** `uv run pytest tests/test_policy_domain_form.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** In `validate_policy_write`, after `check_policy_urn`: domain form → `validate_domain_policy` (entries checked with `registration`'s type lookup and `core.type_families`' prefix lookup on `using`; then `validate_revisioned_policy`'s name/adopted/revision rules, which must not require `resource_type` — factor out what does); legacy and revisioned forms unchanged. `stored_policies_in` already filters on `content__resource_type`, so no lookup change: the test pins it.

- [ ] **Step 4: Run** the file and `tests/test_policy_revisions.py tests/test_policy_adoption.py tests/test_workflow_policy.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `feat: the domain form of WorkflowPolicy (#70)`.

### Task 3: Resolving a grant's policy reference

**Files:**
- Create: `scrud_django/core/flows.py`
- Modify: `scrud_django/workflow.py` (`WorkflowPolicy.reference` / `StoredPolicyReference` carry `urn`)
- Test: `tests/test_flow_references.py`

**Interfaces:**
- Produces, in `core/flows.py`:
  - `@dataclass(frozen=True) class Flow`: `pk: int`, `urn: str`, `policy: WorkflowPolicy` (the adopted revision compiled through `STORED_POLICY_CACHE`), `revision: int`.
  - `resolve_reference(reference: object, using: str) -> Resource | None`: a URN by `Resource.urn`; a string starting `/` by `django.urls.resolve` of its path (any API version's namespace) to a `WorkflowPolicy` detail route's key; else `None`.
  - `flow_of(policy: Resource) -> Flow | None`: `None` unless domain form with an adopted revision.
  - `covers(policy_content: Mapping, type_iri: str) -> bool`: exact type IRI entry, or a family prefix the IRI starts with.
  - `StoredPolicyReference.urn: str | None`.

- [ ] **Step 1: Write the failing tests:** `test_urn_resolves`; `test_relative_uri_resolves`; `test_relative_uri_of_a_version_resolves` (Review Focus 1: `tests/versioned_urls.py`); `test_unknown_reference_is_none` (unknown URN, `/not/a/route/`, a relative URI of another type's detail, `None`, `3`); `test_flow_of_type_bound_policy_is_none`; `test_flow_of_unadopted_is_none`; `test_covers_type_and_family_prefix` (true for listed IRI and for a type under a listed prefix; false otherwise).

- [ ] **Step 2: Run** `uv run pytest tests/test_flow_references.py -q`. Expected: FAIL (no module).

- [ ] **Step 3: Implement** as the interfaces say.

- [ ] **Step 4: Run** the file. Expected: PASS.

- [ ] **Step 5: Commit** `feat: resolve a grant's workflow policy reference (#70)`.

### Task 4: The requester's flows, read from their roles

**Files:**
- Modify: `scrud_django/core/flows.py`
- Modify: `scrud_django/checks.py` (`W023`), `scrud_django/apps.py` (register it), `scrud_django/core/policy_revisions.py` (`refuse_delete`: refuse a domain-form policy named by a stored role, `WorkflowPolicyInUseError` naming the role pks)
- Test: `tests/test_flow_gathering.py`

**Interfaces:**
- Consumes: Task 3.
- Produces:
  - `requester_flows(request, type_iri: str, contexts: Sequence[str], *, action: str) -> dict[str, tuple[FlowGrantSet, ...]]`, cached on the request's underlying object per `(type_iri, tuple(contexts), action)`; `{}` values for a superuser.
  - `@dataclass(frozen=True) class FlowGrantSet`: `flow: Flow`, `references: frozenset[str]` (the reference strings that resolved to it).
  - `flow_for_reference(request, reference: str) -> Flow | None` (from the same per-request cache; the operator's lookup).
  - `roles_naming(policy: Resource) -> list[Role]` and `contexts_using(policy: Resource) -> frozenset[str] | AllContexts` (`ALL_CONTEXTS` sentinel when a settings default names it).

- [ ] **Step 1: Write the failing tests:**
  - `test_assignment_grant_is_a_flow`: user assigned role `{"http.PUT": {<type>: {"condition": {"operator": "scrud_workflow", "policy": <urn>, "authorized_transitions": ["submit"]}}}}` in `acme` → `requester_flows(...)["acme"]` has that flow; in `other` → empty.
  - `test_plain_grant_beside_flow_grant_keeps_the_flow`: another role grants plain `http.PUT` on the type in `acme`; the flow is still found (the merge would have dropped it).
  - `test_star_keys_match`: `"*"` action key and `"*"` type key grants are found.
  - `test_settings_default_flow_applies_everywhere`: `SCOPED_RBAC["POLICY_FOR_AUTHENTICATED"]` naming the URN under context `"*"` → found in any context.
  - `test_superuser_has_no_flows`.
  - `test_invalid_role_definition_contributes_no_flow` (Review Focus 2).
  - `test_same_policy_two_references_is_one_flow` (Review Focus 3).
  - `test_contexts_using` (assignment contexts; `ALL_CONTEXTS` with a default).
  - `test_w023_reports_bad_references` (malformed, dangling, type-bound, outside the domain) and is silent for a good one.
  - `test_delete_of_named_policy_is_409`.

- [ ] **Step 2: Run** `uv run pytest tests/test_flow_gathering.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** For context `c`: the nodes are each settings default's children at `c` and `"*"` (`scoped_rbac.conf.policy_for_authenticated()`, `policy_for_staff()` for staff), and `scoped_rbac.definitions.checked_policy(role.definition)` of each `RoleAssignment` of the user whose `rbac_context == c` (as `scoped_rbac.access._build_policy_for` selects them; call no private function). In each node, follow the action key (`http.<METHOD>` or `"*"`) then the type key (`type_iri` or `"*"`) through public attributes only (`children`, `conditions`, `Operator.configuration`), in the order `scoped_rbac/policy.py:699-718` evaluates them, and collect `scrud_workflow` configurations that have `policy`. Resolve each reference once per request; keep flows whose policy `covers` the type. `roles_naming` narrows candidates with a database text match on the definition for the URN and the policy's key, then confirms by the same walk.

- [ ] **Step 4: Run** the file and `tests/test_authz.py tests/test_policy_revisions.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `feat: find a requester's workflow flows from their roles (#70)`.

### Task 5: The write check and the operator

**Files:**
- Modify: `scrud_django/core/authz.py` (`authorized_transitions` dispatch on `policy`; `["*"]` with `policy`; context var `_flow_transitions`; `_checking_flows(mapping)`), `scrud_django/core/facts.py` (`prior_states` and `transition` of the flow being asked, inside a flow grant's `when`), `scrud_django/core/workflow.py` (`workflow_check` computes per-context flow transitions and sets them around every `allowed` call, `authorize` and `authorize_without_policy` included; refusal text names the flows tried), `scrud_django/core/decisions.py` (`FlowTransition`, `ContextDecision.flows`)
- Test: `tests/test_flow_writes.py`

**Interfaces:**
- Consumes: Task 4's `requester_flows`, `flow_for_reference`.
- Produces:
  - `@dataclass(frozen=True) class FlowTransition`: `urn: str`, `revision: int`, `transition: TransitionData`, `entered: frozenset[str]`.
  - `ContextDecision.flows: tuple[FlowTransition, ...] = ()`, ordered by `urn`: every writer's flow in that context under which the write is a valid transition, whichever grant authorized the write.
  - `authz.checking_flows(transitions: Mapping[int, str | None])` (policy pk → transition name, `None` when invalid under it).

- [ ] **Step 1: Write the failing tests** (both front ends; a domain policy "Review & approve" with states `filling`, `awaiting_approval`, `approved`; types A and B in its domain; contexts `acme`, `beta`, `gamma`):
  - `test_flow_grant_governs_two_types_two_contexts`: participants in `acme` and `beta` may `submit` on A and B; a `submit`-less participant is refused (403/400 as today's workflow refusal).
  - `test_no_flow_grant_in_gamma`: `gamma` with a plain `http.PUT` grant: any write allowed, `decision.flows == ()`.
  - `test_plain_grant_bypasses_flow`: plain PUT leaving every state succeeds with no type-bound policy.
  - `test_type_bound_policy_still_refuses_invalid`: a type-bound policy for A in `acme` refuses an invalid write despite a flow grant and a plain grant.
  - `test_two_flows_or`: grants naming flows P and Q; a transition allowed by either is allowed; `when` reading `prior_states` sees each flow's own states.
  - `test_star_transitions_with_policy`: `["*"]` with `policy` allows a transition added in revision 2 after adoption; `["*"]` without `policy` still allows nothing but a transition named `*`.
  - `test_unresolvable_policy_allows_nothing`: unknown URN, type outside the domain, type-bound policy's URN, unadopted policy.
  - `test_decision_records_flow_transitions`: plain + flow grant holder records the flow's transition; a flow under which the write is invalid records nothing; a superuser's write records `flows == ()`.
  - `test_flows_differ_per_context` (Review Focus 4).
  - `test_flow_adopted_after_grant_written` (Review Focus 5).
  - `test_refusal_names_flows_tried`: a refused flow-grant holder's 400/403 names each flow's URN, revision and transition only when they may GET the policy and its adopted revision (else hidden, as #62's rule).
  - `test_current_transition_stays_type_bound`: a permission class reading `current_transition()` sees `None` where only a flow applies.

- [ ] **Step 2: Run** `uv run pytest tests/test_flow_writes.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** In `workflow_check`, for a non-superuser, per context: `requester_flows(request, type_iri, contexts, action=<method>)`, each flow's `context_transition` (catching `WORKFLOW_ERRORS` → `None`), held in `checking_flows` around the `authorize` / `authorize_without_policy` calls. The operator: with `policy`, look up `flow_for_reference(request, configuration["policy"])`, read its transition from `_flow_transitions` (missing or `None` → `False`), compare with `authorized_transitions` (`["*"]` matches any), evaluate `when` with the facts bound to that flow (a context var the operator sets around `_when_result`; `facts._prior_states` reads it first). Without `policy`, unchanged. Record `ContextDecision.flows` from the valid flow transitions after authorization succeeds.

- [ ] **Step 4: Run** the file, then the whole suite `uv run pytest -q` and `uv run pytest -q --reverse`. Expected: PASS, no existing test changed.

- [ ] **Step 5: Commit** `feat: grants naming a workflow flow decide writes (#70)`.

### Task 6: `may_act`, `actionable` and my-work

**Files:**
- Modify: `scrud_django/core/moves.py` (`Move.policy: str | None = None`; `_may_act_with` adds each requester flow's states and exits; `_Question.transition` asks with `checking_flows` for a flow move), `scrud_django/core/my_work.py` (exit JSON gains `policy`)
- Test: `tests/test_flow_moves.py`

**Interfaces:**
- Consumes: Tasks 4–5 (`requester_flows`, `checking_flows`).
- Produces: `Move(name, from_state, to_state, answer, policy=None)`; `policy` is the flow's URN for a flow move, `None` for a type-bound or settings-default move; my-work exits `{"name", "to", "answer", "policy"}`.

- [ ] **Step 1: Write the failing tests:** for every case of Task 5's first three tests, `may_act` / `may_act_on` / `actionable` answer as the write did (YES/NO; DEPENDS where `when` reads `proposed`), on both front ends; `test_two_flows_same_name_different_states` lists both `submit` moves with their `policy`; `test_my_work_lists_flow_instances` (an assignee in `acme` sees the instance with `policy` on its exit); `test_type_bound_moves_have_null_policy` (existing outputs otherwise unchanged).

- [ ] **Step 2: Run** `uv run pytest tests/test_flow_moves.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** A flow move's answer is the PUT's: the type-bound check in that context as today (if a type-bound policy applies) and the grants evaluated with that flow's transition set in `checking_flows`. `Moves.states` gains the flow states after the type-bound ones, each once.

- [ ] **Step 4: Run** the file and `tests/test_moves*.py tests/test_my_work*.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `feat: moves and my-work answer through the requester's flows (#70)`.

### Task 7: Events and action policies

**Files:**
- Modify: `scrud_django/outbox/receivers.py` (event JSON key `flow_transitions`), `scrud_django/outbox/triggers.py` (`Trigger.workflow: str | None = None`, `Trigger.revision: int | None = None`; `triggers_for` also yields triggers from `entry.flows`), `scrud_django/outbox/resolution.py` (`states_in_context` / `check_still_there` judge a run whose trigger has `workflow` under that flow's adopted revision now; `only_if_may_act` unchanged in shape, recipients judged by their own grants through Task 6)
- Test: `tests/test_action_flows.py`

**Interfaces:**
- Consumes: Task 5's `ContextDecision.flows`; Task 3's `resolve_reference`, `flow_of`.
- Produces: event `transitions` entries unchanged plus `"flow_transitions": [{"context", "workflow", "revision", "transition", "prior_state", "proposed_state", "leaving"}]`; trigger JSON with `workflow` and `revision`.

- [ ] **Step 1: Write the failing tests:** `test_event_has_flow_transitions` (and the old keys equal what they were); `test_transition_rule_fires_from_flow`; `test_enter_rule_fires_from_flow`; `test_flow_run_sent_without_type_bound_policy` (not `NO_WORKFLOW`); `test_flow_run_skipped_when_state_left` (`STATE_LEFT`, judged under the flow); `test_flow_run_skipped_when_flow_gone` (policy deleted or un-adopted → `NO_WORKFLOW`); `test_superuser_write_fires_no_flow_rule`; `test_only_if_may_act_uses_recipient_grants`.

- [ ] **Step 2: Run** `uv run pytest tests/test_action_flows.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement** as the interfaces say; no outbox model migration (the trigger is JSON).

- [ ] **Step 4: Run** the file and `tests/test_action_*.py tests/test_outbox.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `feat: events and action policies see flow transitions (#70)`.

### Task 8: Adoption across contexts, the property warning, documentation

**Files:**
- Modify: `scrud_django/core/adoption.py` (`check_adoption` for the domain form), `scrud_django/checks.py` and `scrud_django/apps.py` (`W022`), `README.md` (a "Workflow flows shared through roles" section under the workflow policy docs; the administrative-grant warning; replace the "not supported yet" note on several types or a family), `docs/release-notes.md` (`## Unreleased`), `docs/follow-ups.md` (plain-grant and role-write tooling; action-policy domains; URN authority rule; upstream validator hook), `CLAUDE.md` (architecture paragraph on `core/flows.py`)
- Test: `tests/test_flow_adoption.py`, `tests/test_readme_flows.py`

**Interfaces:**
- Consumes: Task 4's `contexts_using`, Task 3's `covers`, #62's `stranded_resources`, `stranded_rows`.
- Produces: `domain_types(content: Mapping, using: str) -> list[str]` (entries expanded: family prefixes to the family's current types) in `core/adoption.py`.

- [ ] **Step 1: Write the failing tests:**
  - `test_adoption_refused_in_assigned_context`: an instance of type A in `acme` (where a role assignment names the flow) in no state of revision 2 → 409 listing it with its context.
  - `test_unassigned_context_does_not_block`: the same instance in `gamma` only → 200.
  - `test_default_naming_flow_checks_every_context`.
  - `test_family_type_added_later_is_checked`.
  - `test_w022_warns_on_missing_property` and is silent when present; the adoption logs a warning (`caplog`) naming the type and property.
  - `test_readme_flows`: the README's shared-flow example (two organizations, Simple and Review & approve, an admin role with `["*"]`) runs as written.

- [ ] **Step 2: Run** `uv run pytest tests/test_flow_adoption.py tests/test_readme_flows.py -q`. Expected: FAIL.

- [ ] **Step 3: Implement.** Domain form: contexts are `contexts_using(saved)`; for `ALL_CONTEXTS`, the distinct contexts of the domain types' `ResourceContext` rows; types are `domain_types`; then #62's scans, each instance once, same cap, lock order and refusal. Property reads for `W022`: JSON-logic `var` paths and CEL selections on the content's top-level fields, skipping what cannot be determined.

- [ ] **Step 4: Run** the files, then the full gate: `uv run pytest -q`, `uv run pytest -q --reverse`, `SCRUD_TEST_NO_DRF=1 uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, the two-app migrations check, and the sphinx build. Expected: all pass.

- [ ] **Step 5: Commit** `feat: adopting a shared flow checks every context its roles reach; docs (#70)`.
