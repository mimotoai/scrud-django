# Transition requirements Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A flow's transitions carry `requires` (conditions with author-written messages), checked after authorization, so a writer who may make a move but whose content falls short gets a 400 naming what is missing instead of a 403 (#73).

**Architecture:** `WorkflowPolicy` (`scrud_django/workflow.py`) parses and compiles each transition's requirements beside its states, in the states' CEL environment, and answers which are unmet. The write check (`scrud_django/core/workflow.py`) hands the content to be stored to the `scrud_workflow` operator (`core/authz.py::_flow_allows`) through a findings collector: a flow grant whose transition is authorized but whose requirements are unmet allows nothing and records why; a flow grant under which the write is no valid transition records whether the writer may act from the prior state. When nothing allows the write, the refusal reports the furthest finding. Type-bound policies check their own requirements after `authorize`.

**Tech Stack:** Python 3.13, Django, django-ninja and DRF front ends, scoped-rbac (CEL via `scoped_rbac` `compile_expression`/`evaluate`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-23-transition-requirements-design.md` (approved 2026-12-23, 6fc3d60). Issue #73.

## Global Constraints

- JSON: a transition may carry `requires`, a list of objects with exactly the keys `if` (required, CEL string), `message` (required, non-empty string) and `name` (optional string, unique within the transition). Any other key, or any other shape, is refused: `ImproperlyConfigured` from `WorkflowPolicy`, which every policy write turns into 400 `workflow-policy-invalid`. `requires` may be absent or empty; a policy without it behaves exactly as today.
- An `if` compiles and evaluates exactly as a state condition does (`WorkflowPolicy.compile_expression`, `CEL_ENVIRONMENT`, `evaluate`), over the content to be stored (the body after `prepare_write`, the `proposed` the workflow check classifies). It cannot read `requester`, `stored` or grant facts.
- An `if` whose evaluation errors or is not `true` is unmet. An error (or non-boolean) is logged at WARNING on the `scrud_django.workflow` logger naming the policy, its revision, the transition and the requirement (its name, else its 1-based position).
- Problem: status 400, `type` `https://api.openteams.com/http-problem/workflow-requirement-unmet`, `title` "The move's requirements are not met", `detail` the unmet messages joined with a space in report order, extension `unmet`: a list (always a list) of `{"policy": <URN or null>, "revision": <int or null>, "transition": <name>, "requirements": [{"name": <name>, "message": <message>}, …]}`, `name` absent for an unnamed requirement; `policy`, `revision` and `transition` absent (the keys, not null) for an entry the writer may not read (#62 hidden-errors rule: the policy, its revision, or for an update the stored resource).
- Requirements apply to named transitions only, never to `__INITIALIZE__`, `__SAME_STATE__` or `__OVERRIDE__`. Superusers are never asked. A plain grant (no workflow restriction) is bound by no flow's requirements; a type-bound policy's requirements bind every writer but a superuser.
- Order per flow: classify, find the transition, authorize (`authorized_transitions` + `when`), then requirements. Precedence when nothing allows the write: unmet requirements (400 `workflow-requirement-unmet`) over no valid transition for a writer who may act from the prior state (400 `workflow-transition-invalid`) over not authorized (unchanged: 403 `NoWorkflowPolicyDenied` in a flows-only context, 400 "The user isn't authorized…" under a type-bound policy).
- Unchanged: `initial_states`, `restrict_update`, grants' `when`, the stranded-instance check on adoption and delete, superuser overrides, `core/moves.py` (may-act, `Moves`), `my-work/mine/`, action policies and the outbox.
- Both front ends answer with the same status and body: every integration test takes the `front_end` fixture.
- `scrud_django/core/` stays framework neutral (`tests/test_core_imports.py`).
- Repo rules in `CLAUDE.md`: `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format --check .` before each commit; `ruff format`/`ruff check --fix` only on files you touched; never weaken an assertion; no version bump.
- Every commit message ends with the line `Claude-Session: https://claude.ai/code/session_01SAZeWswSffrKHc7ayTLBWb`.

## Review Focus

1. A requirement reading a top-level field the content lacks (the usual CEL shape, `checked == true` on content without `checked`): unmet with its message and a WARNING log, never a 500. Test in Task 1 (`unmet_requirements`) and Task 3 (end to end).
2. A grant `when` that errors for a candidate transition (the checklist app's assigner rule calls `changed(stored, …)` on a create, where `stored` is null): that candidate does not count, the other candidates are still tried, no 500. Test in Task 4.
3. may-act and `my-work/mine/` must not evaluate requirements (they have no proposed content): an instance whose next move requires something answers exactly as before. Test in Task 3.
4. A writer who may not read the flow policy gets the messages but no `policy`/`revision`/`transition`. Test in Task 3 (flows) and Task 5 (type-bound, plain-grant writer).
5. scoped-rbac evaluates grants more than once per refusal (`refusal_reasons` re-asks), and two grants may name one flow: `unmet` holds one entry per flow, never duplicates. Test in Task 3.

---

### Task 1: Requirements in the policy format

**Files:**
- Modify: `scrud_django/workflow.py` (`WorkflowPolicy.__init__`, `compile_allowed_transitions`; new `TransitionRequirement`, `WorkflowPolicy.unmet_requirements`)
- Modify: `scrud_django/static/WorkflowPolicy-schema.json`, `scrud_django/static/WorkflowPolicyRevision-schema.json` (`TransitionSpecification.properties.requires`: `{"type": "array", "description": …}` only; entries are checked in code so a malformed one is `workflow-policy-invalid`, not `json-invalid`)
- Modify: `scrud_django/static/WorkflowPolicy-ld.json`, `scrud_django/static/WorkflowPolicyRevision-ld.json` (terms `requires`, `if`, `message` beside `from`/`to`, in their style)
- Test: `tests/test_transition_requirements.py` (new)

**Interfaces:**
- Produces:
  - `TransitionRequirement` (frozen dataclass in `scrud_django/workflow.py`): `condition: str`, `message: str`, `name: str | None = None`, `position: int` (1-based, in the list), and `data() -> dict` giving `{"name": …, "message": …}` (`name` absent when `None`).
  - `WorkflowPolicy.requirements: dict[str, tuple[TransitionRequirement, ...]]` (transition name → its requirements; absent or empty `requires` → no entry).
  - `WorkflowPolicy.unmet_requirements(transition: str, data) -> tuple[TransitionRequirement, ...]`: in list order; `()` for a reserved name (`INITIALIZE`, `SAME_STATE`, `OVERRIDE`, `LEAVE`), an unknown name, or a transition without requirements; `data` that is not a mapping makes every requirement unmet.

- [ ] **Step 1: Write the failing tests** in `tests/test_transition_requirements.py` (plain pytest; no database unless a test needs one). Build policies from a `REVIEW`-like legacy body (`initial_states` `filling`, states `awaiting_approval`, `approved`, transitions `submit`, `approve`) with `submit.requires = [{"if": "checked == true", "message": "Check every item before submitting.", "name": "checked"}, {"if": "signed == true", "message": "Sign before submitting."}]`.
  - `test_requirements_compiled`: `policy.requirements["submit"]` is two `TransitionRequirement`s, the second with `name is None`, `position == 2`; `"approve" not in policy.requirements`.
  - `test_unmet_in_order`: `unmet_requirements("submit", {"step": "awaiting_approval", "checked": False, "signed": False})` gives both, in order; with `checked: True, signed: True` gives `()`.
  - `test_missing_field_is_unmet_and_logged` (Review Focus 1): content without `checked` → the first is unmet; `caplog` has one WARNING on `scrud_django.workflow` naming `'submit'` and `checked`.
  - `test_reserved_and_unknown_transitions_have_none`: `unmet_requirements("__SAME_STATE__", {})`, `("__INITIALIZE__", {})` and `("nope", {})` are `()`.
  - `test_malformed_requires_refused` (parametrized; each raises `ImproperlyConfigured` whose message names the transition): `requires` not a list (`{}`); an entry not an object (`"x"`); missing `if`; missing `message`; `if` not a string (`1`); `message` empty (`""`); `name` not a string (`3`); two entries with `name` `"a"`; an unknown key (`{"if": "true", "message": "m", "when": "x"}`); an `if` that does not compile (`"checked =="`).
  - `test_policy_write_refuses_malformed_requires` (`django_db`, `front_end`): POST a legacy `WorkflowPolicy` with an entry missing `message` → 400, `type` ends `workflow-policy-invalid`; a revision draft (reuse `tests/test_policy_revisions.py`'s `draft`/`put_policy` helpers) with the same → 400 `workflow-policy-invalid`; a valid `requires` is stored and read back unchanged.
- [ ] **Step 2: Run** `uv run pytest tests/test_transition_requirements.py -q`. Expected: FAIL (`requirements` / `unmet_requirements` / `TransitionRequirement` do not exist; malformed bodies accepted).
- [ ] **Step 3: Implement.** Parse `requires` while `compile_allowed_transitions` walks each transition (its existing "must be an object with 'from' and 'to'" check is the model for messages), compile each `if` with `compile_expression` (catching `InvalidExpression` into `ImproperlyConfigured` naming the transition and the requirement), keep compiled programs privately beside `requirements`, and evaluate them in `unmet_requirements` with `evaluate`, logging an undecided one at WARNING (policy `reference`, revision when the policy has one, transition, requirement name or position, condition text).
- [ ] **Step 4: Run** the new tests, then `uv run pytest -q`. Expected: PASS, nothing else changed.
- [ ] **Step 5: Commit** `feat: transitions carry requirements in the workflow policy format (#73)`.

### Task 2: The `workflow-requirement-unmet` problem

**Files:**
- Modify: `scrud_django/exceptions.py` (new `UnmetRequirements`, `WorkflowRequirementUnmetError`, after `WorkflowRevisionStrandsError`)
- Test: `tests/test_transition_requirements.py`

**Interfaces:**
- Consumes: `TransitionRequirement.data()` (Task 1), as plain dicts.
- Produces:
  - `UnmetRequirements` (frozen dataclass): `policy: str | None`, `revision: int | None`, `transition: str`, `requirements: tuple[Mapping, ...]` (each `TransitionRequirement.data()`), `visible: bool = True`; `data() -> dict` per the Global Constraints shape (`policy`/`revision`/`transition` keys only when `visible`).
  - `WorkflowRequirementUnmetError(ScrudException)`: `__init__(self, unmet: Sequence[UnmetRequirements])`; `status_code = 400`, `default_code = "workflow_requirement_unmet"`, the `type` and `title` of the Global Constraints, `detail` the messages joined with a space; `response_data` adds `"unmet": [entry.data() for entry in unmet]`.

- [ ] **Step 1: Write the failing tests.**
  - `test_unmet_problem_body`: an error of two entries, a visible one `UnmetRequirements("urn:scrud:workflow:tests:review", 2, "submit", ({"name": "checked", "message": "A."}, {"message": "B."}))` and a hidden one `UnmetRequirements("urn:x", 1, "park", ({"message": "C."},), visible=False)` → `status_code == 400`; `response_data({})` has the type and title, `detail == "A. B. C."`, and `unmet == [{"policy": "urn:scrud:workflow:tests:review", "revision": 2, "transition": "submit", "requirements": [{"name": "checked", "message": "A."}, {"message": "B."}]}, {"requirements": [{"message": "C."}]}]`.
  - `test_unmet_problem_through_both_front_ends` is Task 3's end-to-end test; here only the class.
- [ ] **Step 2: Run** `uv run pytest tests/test_transition_requirements.py -q -k problem`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** in the style of `WorkflowRevisionStrandsError`.
- [ ] **Step 4: Run** the tests, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: the workflow-requirement-unmet problem (#73)`.

### Task 3: Flow grants check requirements

**Files:**
- Modify: `scrud_django/core/authz.py` (new `FlowFindings`, `finding_flows`; `_flow_allows`)
- Modify: `scrud_django/core/workflow.py` (`workflow_check`'s flows-only loop; `authorize_without_policy`; new `requirement_unmet_error`; `errors_hidden_unless_readable` and `flows_tried_reasons` refactored onto new `_may_read_policy` / `_may_read_flow`)
- Test: `tests/test_flow_requirements.py` (new; import `a_flow`, `flow_grant`, `plain_put`, `an_instance`, `put`, `assert_put`, `step_of`, `URN`, `NOTE`, `PP`, `WFP`, `WFPR` from `.test_flow_writes`, and `user_with` from `.fixtures`)

**Interfaces:**
- Consumes: `WorkflowPolicy.unmet_requirements` (Task 1); `UnmetRequirements`, `WorkflowRequirementUnmetError` (Task 2).
- Produces:
  - `core.authz.FlowFindings` (dataclass): `content: Mapping` (the content to be stored), `entering: bool = False`, `priors: Mapping[int, str | None]` (flow pk → prior state; Task 4 fills it), `unmet: dict[int, tuple[Flow, str, tuple[TransitionRequirement, ...]]]` (flow pk → flow, transition, unmet), `invalid: dict[int, Flow]` (Task 4).
  - `core.authz.finding_flows(findings: FlowFindings)`: context manager setting it for `_flow_allows`; only the write check sets it, so may-act (`core/moves.py`) never evaluates requirements.
  - `_flow_allows`: once the flow's transition is listed and `when` holds, with findings in force and a named transition, it evaluates `flow.policy.unmet_requirements(name, findings.content)`; unmet → records `findings.unmet[flow.pk]` (overwriting, so repeated evaluation and two grants naming one flow give one entry) and returns `False`; met → `True` as today.
  - `core.workflow.requirement_unmet_error(request, entries, *, prior, readable) -> WorkflowRequirementUnmetError`, where `entries` are the findings' `unmet` values (flows ordered by URN) and, from Task 5, a type-bound entry; each entry's `visible` is `_may_read_flow` (the flow policy and its adopted revision readable, as `flows_tried_reasons` decides today, and for an update `readable()`).
  - `authorize_without_policy(request, type_iri, rbac_context, data, narrow=(), *, tried=(), findings=None, prior=None, readable=None)`: when `allowed` refuses and `findings.unmet` is non-empty, raises `requirement_unmet_error(...)` before the `transition_check=False` question.

- [ ] **Step 1: Write the failing tests** (`django_db`, `front_end`; the module constant `REVIEW_WITH_REQUIRES` is `REVIEW` from `test_flow_writes` with `submit.requires` as in Task 1 and `approve.requires = [{"if": "checked == true", "message": "Only a checked note can be approved."}]`, and the flow is `a_flow(states=REVIEW_WITH_REQUIRES)`; the instance starts in `filling` in context `acme`; the filler holds `flow_grant(["submit", "__SAME_STATE__"])` in `acme`).
  - `test_unmet_requirement_is_400_with_messages`: filler PUTs `step="awaiting_approval", checked=False, signed=True` → 400, `type` ends `workflow-requirement-unmet`, `unmet == [{"policy": URN, "revision": 1, "transition": "submit", "requirements": [{"name": "checked", "message": "Check every item before submitting."}]}]`, step still `filling`.
  - `test_met_requirements_allow`: `checked=True, signed=True` → 200, step `awaiting_approval`.
  - `test_missing_field_is_unmet_end_to_end` (Review Focus 1): body without `checked` → 400 naming `checked`.
  - `test_unauthorized_writer_still_gets_403`: a bystander holding `flow_grant(["approve"])` (no `submit`) proposes the same unmet content → 403 (`NoWorkflowPolicyDenied`'s status), no `unmet` in the body.
  - `test_admin_star_is_bound`: a writer holding `flow_grant(["*"])` gets the same 400 for unmet content and 200 for met content.
  - `test_plain_grant_is_not_bound`: a writer holding `plain_put()` makes the unmet move → 200.
  - `test_any_grant_allowing_wins`: a writer holding both the filler grant and `plain_put()` → 200 for unmet content.
  - `test_two_grants_one_flow_one_entry` (Review Focus 5): a writer with two roles each granting `submit` under `URN` → 400 with exactly one `unmet` entry.
  - `test_two_flows_two_entries`: a second flow (`QUICK_URN`, `QUICK` states from `test_flow_writes`, its `park` requiring `{"if": "signed == true", "message": "Sign first."}`), the writer granted `submit` under `URN` and `park` under `QUICK_URN`, content unmet under both → two entries ordered by URN.
  - `test_hidden_flow_entry` (Review Focus 4): a writer whose role grants the flow transition but not GET on `WFP`/`WFPR` → 400 whose entry has only `requirements`.
  - `test_may_act_ignores_requirements` (Review Focus 3): for the filler, `scrud_django.core.moves.may_act` (or `may_act_on`, as `tests/test_flow_moves.py` calls it) on the `filling` instance gives the same answer for `submit` with the requirement-carrying flow as with plain `REVIEW`; `GET my-work/mine/` lists the instance in both cases.
- [ ] **Step 2: Run** `uv run pytest tests/test_flow_requirements.py -q`. Expected: FAIL (403s where 400s are expected; met moves pass already).
- [ ] **Step 3: Implement.** In `workflow_check`'s flows-only loop, build one `FlowFindings(content=proposed, entering=flows_in(c).entering)` per context and ask `authorize_without_policy` inside `finding_flows(findings)` with `findings`, `prior`, `readable`. Refactor the read checks out of `errors_hidden_unless_readable` and `flows_tried_reasons` into `_may_read_policy(request, workflow_policy, prior, readable) -> bool` and `_may_read_flow(request, flow, prior, readable) -> bool` without changing either caller's behaviour.
- [ ] **Step 4: Run** the new tests, `tests/test_flow_writes.py`, `tests/test_flow_moves.py`, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: flow grants refuse unmet transition requirements with a 400 (#73)`.

### Task 4: No valid transition is a 400 for a writer who may act from the prior state

**Files:**
- Modify: `scrud_django/workflow.py` (new `WorkflowPolicy.transitions_from`)
- Modify: `scrud_django/core/workflow.py` (`_flows_by_context` keeps each flow's prior state; `_FlowsIn.priors`; `authorize_without_policy`'s second refusal)
- Modify: `scrud_django/core/authz.py` (`_flow_allows` when the flow's transition is `None`)
- Test: `tests/test_flow_requirements.py`

**Interfaces:**
- Consumes: `FlowFindings`, `finding_flows`, `authorize_without_policy`'s `findings` (Task 3).
- Produces:
  - `WorkflowPolicy.transitions_from(state: str) -> tuple[str, ...]`: the names of the transitions whose `from` includes `state` (in-place ones included), then `SAME_STATE` unless `state` is in `restrict_update`; `()` for an unknown state.
  - `_FlowsIn.priors: Mapping[int, str | None]`: per flow pk, the stored content's one state under the flow (`None` when entering, or when the stored content is in no state or several).
  - `_flow_allows` with findings in force and no valid transition (`name is None`): the candidates are `(INITIALIZE,)` when `findings.entering`, else `flow.policy.transitions_from(findings.priors[flow.pk])` (none when the prior is `None`); `"*"` lists them all, otherwise those the grant lists. For each listed candidate it evaluates `when` under `_asking_flow(flow, candidate)`; the first that holds records `findings.invalid[flow.pk] = flow`. An evaluation error counts as not holding. Returns `False` always.
  - `authorize_without_policy`: after the unmet check, when `findings.invalid` is non-empty, raises `WorkflowTransitionError(None, None, None, message="The write is no valid transition under the workflow flows that let the user act here.", reasons=flows_tried_reasons(request, [(flow, None) for flow in invalid, by URN]))`, or `HiddenWorkflowTransitionError()` for an update whose stored resource the writer may not read (`readable()` false).

- [ ] **Step 1: Write the failing tests** (same fixtures; the flow is `REVIEW` without requirements).
  - `test_no_state_is_400_for_the_assignee`: filler (`flow_grant(["submit", "__SAME_STATE__"])`) PUTs `step="nowhere"` → 400, `type` ends `workflow-transition-invalid`, `reasons` names `URN` and "no valid transition".
  - `test_no_state_is_403_for_a_bystander`: a writer granted `submit` with `when='requester.iri == "urn:scoped-rbac:user:0"'` (never holds) → 403.
  - `test_create_in_no_initial_state_with_a_transition_branching_when` (Review Focus 2): a creator granted POST with `["__INITIALIZE__"]` and `when='transition == "__INITIALIZE__" ? true : changed(stored, proposed, ["step"])'` POSTs `step="nowhere"` → 400 `workflow-transition-invalid` (would be 403 with `transition` bound to null).
  - `test_erroring_when_candidate_does_not_count`: a grant listing `["submit", "__SAME_STATE__"]` with `when='transition == "submit" ? stored.missing.field == 1 : true'` PUTs `step="nowhere"` → 400 (the `submit` candidate errors, `__SAME_STATE__` holds), no 500.
  - `test_transitions_from` (unit): `REVIEW`'s `transitions_from("filling") == ("submit", "__SAME_STATE__")`; with `restrict_update: ["filling"]` (legacy body) it is `("submit",)`; `transitions_from("nope") == ()`.
  - `test_unmet_beats_invalid`: two flows, under one the write is unmet, under the other in no state with the writer able to act → 400 `workflow-requirement-unmet`.
- [ ] **Step 2: Run** `uv run pytest tests/test_flow_requirements.py -q`. Expected: the new tests FAIL (403s).
- [ ] **Step 3: Implement** as the Interfaces say. `_flows_by_context` computes each flow's prior state with `flow.policy.state(prior)` for a context it does not enter, catching the workflow errors to `None`.
- [ ] **Step 4: Run** the file, `tests/test_flow_writes.py`, `tests/test_flow_moves.py`, `tests/test_workflow_when.py`, then `uv run pytest -q`. Expected: PASS. A test in `test_flow_writes.py` that pinned a 403 for a writer who may act from the prior state and proposed content in no state now sees 400: change it only by adding the new assertion and saying why in the commit message (the spec's one behaviour change).
- [ ] **Step 5: Commit** `feat: a write in no state of the writer's flow is a 400 for whoever may act from its state (#73)`.

### Task 5: Type-bound policies check requirements

**Files:**
- Modify: `scrud_django/core/workflow.py` (`authorize`; `workflow_check`'s type-bound loop)
- Test: `tests/test_flow_requirements.py`

**Interfaces:**
- Consumes: Tasks 1–4.
- Produces: `authorize(request, type_iri, workflow_policy, transition_data, rbac_context, data, narrow=(), *, tried=(), findings=None, superuser=False, prior=None, readable=None)`. Unless `superuser`, it computes the type-bound policy's own unmet requirements for `transition_data.transition` over `data` (the content to be stored). Allowed with own unmet → raise `requirement_unmet_error` of one entry (the policy's `urn` content field or `None`, its revision number or `None`, the transition; visible by `_may_read_policy`). Refused with `findings.unmet` non-empty → raise it with the flows' entries (by URN) followed by the type-bound entry when its own are unmet. Otherwise unchanged. `workflow_check` passes `findings` (a `FlowFindings` per context, inside `finding_flows`), `superuser`, `prior`, `readable`. A type-bound refusal raised before `authorize` (content in no state of it, a transition it lacks) is untouched.

- [ ] **Step 1: Write the failing tests** (`a_type_bound_policy(NOTE, "acme", states=REVIEW_WITH_REQUIRES)` from `test_flow_writes`).
  - `test_type_bound_requirements_bind_a_plain_grant`: `plain_put()` writer, unmet `submit` → 400 `workflow-requirement-unmet`, one entry with `transition == "submit"`, `policy is None` (no URN).
  - `test_type_bound_entry_hidden_from_a_non_reader` (Review Focus 4): the same writer without GET on `WFP` → the entry has only `requirements`; the messages are present.
  - `test_type_bound_and_flow_requirements_both_apply`: the type-bound policy without requirements on `submit`, a flow (domain covering `NOTE`) whose `submit` requires `signed`, the writer authorized only through the flow grant → 400 naming the flow's requirement; with the type-bound policy also requiring `checked` and both unmet → two entries, the flow's first.
  - `test_type_bound_no_state_unchanged`: content in no state of the type-bound policy → 400 `workflow-transition-invalid` as before, for anyone.
  - `test_superuser_skips_requirements`: a superuser makes the unmet move → 200 (and the decision records the named transition, not `__OVERRIDE__`).
- [ ] **Step 2: Run** `uv run pytest tests/test_flow_requirements.py -q -k type_bound`. Expected: FAIL.
- [ ] **Step 3: Implement** as the Interfaces say.
- [ ] **Step 4: Run** the file, `tests/test_rest_workflow.py`, `tests/test_workflow_override.py`, `tests/test_flow_writes.py`, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: type-bound policies check their transitions' requirements (#73)`.

### Task 6: The property-domain checks read requirements

**Files:**
- Modify: `scrud_django/workflow.py` (new `requirement_conditions`)
- Modify: `scrud_django/core/adoption.py` (`missing_properties` callers: the adoption WARNING), `scrud_django/checks.py` (`W022`, and `W005` for settings defaults)
- Test: the existing modules that test `W005`, `W022` and the adoption warning (`grep -rn "W022\|W005" tests`), extended there

**Interfaces:**
- Produces: `requirement_conditions(content: Mapping) -> list[tuple[str, str]]`: for a policy's (or revision's) state fields, `(where, condition)` for each requirement `if`, `where` being `f"requirement {name!r} of transition {transition!r}"` or, unnamed, `f"requirement {position} of transition {transition!r}"`; malformed parts skipped. `missing_requirement_properties(states, types, using) -> list[tuple[str, str, str]]` beside `missing_properties` in `core/adoption.py`: `(type IRI, where, property)`, same rules.

- [ ] **Step 1: Write the failing tests.** `test_adopting_requirements_strands_nothing`: a flow in use (an instance in `filling` with content failing a new requirement) adopts a revision that only adds `requires` to `submit` → 200, nothing stranded. Then one per check, each with a requirement reading `chekced` on a type whose schema is closed (reuse the fixture the existing W022 test uses): the adoption logs a WARNING naming `requirement 'checked' of transition 'submit'` and `chekced`; `W022` reports it; `W005` reports it for a settings default policy.
- [ ] **Step 2: Run** them. Expected: FAIL (nothing reported).
- [ ] **Step 3: Implement**: each check and the adoption log iterate `requirement_conditions` beside the states, with wording "the condition of {where} reads {name!r}" parallel to the state messages, which stay unchanged.
- [ ] **Step 4: Run** the touched test modules, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: property-domain checks read transition requirements (#73)`.

### Task 7: Documentation

**Files:**
- Modify: `README.md` ("Workflow policies": the `requires` format and evaluation; "Workflow flows shared through roles": the order, who is bound, the 400/403 rule and precedence; a `workflow-requirement-unmet` example body beside the other problem examples)
- Modify: `docs/release-notes.md` (top section, beside #70's entry: #73, additive, and the one behaviour change: a writer who may act from the prior state and proposes content in no state of their flow, or no transition of it, gets 400 instead of 403)
- Modify: `docs/follow-ups.md` (new section `move-exits-requirements`: a move's exits could carry its transition's requirement messages so a form shows them before trying; the test that would expose it)
- Modify: `CLAUDE.md` (one sentence in the #70 paragraph: requirements are evaluated in `_flow_allows` only under `finding_flows`, set by the write check, never by `core/moves.py`)
- Test: `tests/test_readme_flows.py` if it replays README JSON (add the example there)

- [ ] **Step 1:** Write the README sections and the example body; if `tests/test_readme_flows.py` replays README examples, add one for an unmet requirement and run it first (FAIL until the README text exists).
- [ ] **Step 2: Run** `uv run pytest -q` and `uv run --group docs sphinx-build -W -b html docs docs/_build`. Expected: PASS, no warnings.
- [ ] **Step 3: Commit** `docs: transition requirements (#73)`.

## Known risks

- scoped-rbac may stop evaluating grants at the first that allows; findings are therefore only trusted on a refusal (Task 3 raises from them only when `allowed` is false).
- `refusal_reasons` evaluates the grants again under the same findings; entries are keyed by flow pk so re-evaluation overwrites, never duplicates (Review Focus 5).
