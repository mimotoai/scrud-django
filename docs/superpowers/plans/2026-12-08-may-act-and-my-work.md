# What a user may do now, and my work: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Answer "which workflow moves may user U make on this resource now: yes, no or depends", in the core, for any user and with no HTTP request, and serve "my work" (`my-work/mine/`) over the type families on ninja and DRF.

**Architecture:** A new framework-neutral module, `scrud_django.core.moves`, asks the questions the whole PUT making a move would ask: the stored-row object check, and the workflow check in each context. It evaluates the user's policy three-valued (`RootPolicy.evaluate`) on a private asking request. Two small hooks make the existing code answer three-valued, so no decision code is copied:

- a facts mark `asking_move`, under which `proposed` is `UNKNOWN`;
- a flag `answering_undetermined`, under which `scrud_workflow`'s `when` returns `None` instead of denying on an evaluation error.

My work is a computed type in `scrud_django/families.py`, served wherever families are.

**Tech Stack:** Python 3.11–3.13, Django, django-scoped-rbac 0.13.1 (`Decision`, `RootPolicy.evaluate`, `policy_for`), cel-python through `scoped_rbac.cel`, django-ninja and DRF front ends, pytest.

**Spec:** `docs/superpowers/specs/2026-12-08-may-act-and-my-work-design.md` (approved 2026-12-08). Read it before your task: it is the authority this plan argues from.

## Global Constraints

- `scrud_django.core` stays framework neutral: `tests/test_core_imports.py` must pass. `core/moves.py` imports no DRF or ninja.
- **No change to how any write, list or OPTIONS is decided today.** Every existing test passes unchanged. Refactors (Task 2) keep behaviour byte-identical.
- **#60's guarantees hold:**
  - marks are positively scoped (`WriteFacts.covers`);
  - no body ever sets a fact;
  - a malformed `when` still denies and logs once;
  - superusers still bypass `when` on writes.
- **Answers:** `Answer.YES` = `"yes"`, `Answer.NO` = `"no"`, `Answer.DEPENDS` = `"depends"`.
  - YES: the PUT making the move is allowed for every body in the target state.
  - NO: it is refused for every body.
  - DEPENDS: anything else, including a condition that errors on stored data alone.
  - Over-reporting DEPENDS is accepted; a wrong YES or a wrong NO is not.
- **Combining answers:** NO if any part says NO, else DEPENDS if any says DEPENDS, else YES. This applies across contexts and across the object and workflow parts.
- **Nothing on the caller's request.** `may_act` never writes an attribute to, or marks, a live request: no facts record, no workflow mark, no cached policy.
- **My work** is computed type `my-work`, key `mine`, optional query parameter `family=<prefix IRI>`. Its content is `{"items": [{"href", "type", "states", "exits": [{"name", "to", "answer"}]}], "complete": bool}`.
  - It answers with `grants_only=True`.
  - Its cap setting is `SCRUD_MY_WORK_MAX_ROWS` (top-level), defaulting to `scoped_rbac.conf.conditional_list_max_rows()`.
  - It never raises `ConditionalListTooLarge`.
- All four databases (SQLite, PostgreSQL, MySQL, MariaDB) and both front ends behave alike.
- Commit subjects end with ` (#61)`. Follow-ups go in `docs/follow-ups.md` with anchors.
- Never push, open an MR, merge or release.
- Tests follow `CLAUDE.md`'s test conventions and the module they sit beside (plain pytest where that module is plain; safetydance `Given`/`When`/`Then` where it uses it). The test sketches below give names and assertions, not the idiom.

## Review Focus

1. **A wrong yes from an unknown plain body field.** A CEL grant reading a top-level body field (`owner == requester.iri`) in the workflow part must answer DEPENDS, not YES or NO. A missing top-level CEL identifier evaluates to `None` (checked: `evaluate(compile_expression('owner == requester.iri'), {'requester': {...}})` is `None`). Pinned in Task 3.
2. **A `when` that is malformed, or returns a non-bool, under the asking flag.** It must still answer NO (it denies every write), not DEPENDS, and log once. Pinned in Task 1.
3. **Asking inside a live write's checks.** The live request's facts record, marks, workflow mark and policy cache are untouched, and the live write's own checks still read their own facts afterwards. Pinned in Task 4.
4. **A grants-only superuser copy leaking.** The user copy that drops `is_superuser` must never be saved, and must not replace the caller's `request.user`. The real user object must still be a superuser afterwards. Pinned in Task 3.
5. **My work's cap and order.** With rows of several family types, the newest are examined first under one shared cap; hitting the cap gives `complete: false` and never a 500. Pinned in Task 6.

---

## File Structure

| File | Responsibility |
|------|----------------|
| `scrud_django/core/authz.py` (modify) | `answering_undetermined()` flag; `scrud_workflow` returns `None` for an undetermined `when` under it; `decision_in_contexts`, the three-valued form of `may_act_in_context`, which is rewritten on it |
| `scrud_django/core/facts.py` (modify) | `asking_move` mark: `stored` the content, `proposed` `UNKNOWN`, action `http.PUT` |
| `scrud_django/core/resources.py` (modify) | `stored_write_decision`, the PUT object check on stored content, three-valued, from the type's requirement leaves |
| `scrud_django/core/moves.py` (create) | `Answer`, `Move`, `Moves`, `may_act`, `may_act_on`, `actionable`, `Examined`, the asking request |
| `scrud_django/families.py` (modify) | `my_work_type_spec()`, `my_work(request, key)` compute; joins what ninja and DRF serve with families |
| `scrud_django/drf/families.py` (modify) | registers my-work with `ComputedResourceViewSet` |
| `scrud_django/static_documents/MyWork-schema.json`, `MyWork-ld.json` (create) | schema and JSON-LD context, beside `TypeFamily-*.json` (find the folder `_static_document` reads) |
| `tests/test_moves_asking.py` | Task 1 |
| `tests/test_moves_object_check.py` | Task 2 |
| `tests/test_moves.py` | Tasks 3–5 |
| `tests/test_moves_parity.py` | Task 4: the grid against real PUTs |
| `tests/test_my_work.py` | Task 6 |
| `tests/test_my_work_bench.py` | Task 7 |
| `tests/test_upstream_drift.py` (modify) | Task 3: what grants-only relies on |
| `tests/test_front_end_parity.py` (modify) | Task 6 |
| `README.md`, `docs/release-notes.md`, `docs/follow-ups.md` (modify) | Task 7 |

Test patterns to copy:

- `tests/test_workflow_when.py`: real PUTs with `when` grants and workflow policies.
- `tests/test_request_facts.py`: facts under marks.
- `tests/test_studio_computed.py`: a computed type on both front ends.
- `tests/test_family_router.py`: families.

---

### Task 1: The asking mark and a three-valued `when`

**Files:**
- Modify: `scrud_django/core/facts.py` (add `asking_move` after `checking_operation`, around line 392)
- Modify: `scrud_django/core/authz.py` (the `_transition` ContextVar block, around 32-52; `authorized_transitions` around 418-425; `_when_allows` around 472-524)
- Test: `tests/test_moves_asking.py`

**Interfaces:**
- Produces: `facts.asking_move(request, *, stored: Mapping, type_iri: str, pk=None, stored_contexts: Sequence[str] | None = None)`, a context manager.
  - It pushes a `WriteFacts(stored=snapshot_content(stored), proposed=UNKNOWN, action="http.PUT", type_iris=frozenset({type_iri}), pk=pk, stored_contexts=…)` mark via `_marked`.
  - `_stored_and_proposed` already handles a `WriteFacts` mark: covered checks read `stored` as it is in the context and `proposed` `UNKNOWN`; uncovered write checks read null; GET/HEAD checks read their resource.
  - Check that `_facts_in` leaves `UNKNOWN` as is (`with_context` returns non-mappings unchanged).
- Produces: `authz.answering_undetermined()`, a context manager setting a new `ContextVar` `_answering_undetermined` (default `False`).
  - Under it, `authorized_transitions` returns `None` (scoped-rbac reads it as UNDETERMINED) where `when`'s CEL evaluation returned `None` (an error, such as reading `UNKNOWN` or a missing identifier).
  - `True` and `False` stay as they are.
  - These stay `False` under the flag: a non-bool non-`None` result, a malformed `when` or `authorized_transitions`, a hook that cannot be resolved, an exception computing the fields, no question in force, and a transition not listed.
  - Outside the flag nothing changes.
- Rule: one code path. Split `_when_allows` into `_when_result(when, resource) -> bool | None` (with `None` only for a CEL evaluation result of `None`). `_when_allows` becomes `_when_result(...) is True`, and the operator returns `_when_result(...)` under the flag. Do not copy the evaluation.

- [ ] **Step 1: Write the failing tests** in `tests/test_moves_asking.py`. Follow `tests/test_workflow_when.py` for policy and user setup, and `tests/test_request_facts.py` for reading facts.

```python
def test_asking_move_gives_stored_and_unknown_proposed(...):
    # Under asking_move(request, stored={"rbac_context": "org", "step": 1},
    # type_iri=T, pk=7), request_fields(...) for Permission("http.PUT", T) in "org"
    # on a resource with pk 7:
    assert fields["stored"]["step"] == 1
    assert fields["proposed"] is UNKNOWN
    assert fields["action"] == "http.PUT"

def test_asking_move_is_positively_scoped(...):
    # Permission("http.PUT", OTHER_TYPE) under the same mark:
    assert fields["stored"] is None and fields["proposed"] is None

def test_when_reading_proposed_is_undetermined_under_the_flag(...):
    # Grant: scrud_workflow ["submit"], when "!changed(stored, proposed, ['a'])".
    # Under _checking_transition("submit"), asking_workflow(...), asking_move(...),
    # answering_undetermined():
    assert policy.evaluate(perm, "org", condition_resource({}, "org", every=True)) is Decision.UNDETERMINED

def test_when_reading_proposed_denies_without_the_flag(...):
    # Same, without answering_undetermined():
    assert ... is Decision.DENIED

def test_when_reading_stored_decides_under_the_flag(...):
    # when "stored.owner == requester.iri": ALLOWED for the owner, DENIED for another user.

def test_malformed_when_still_denies_under_the_flag(caplog):
    # when "(((" → DENIED under the flag; logged at ERROR once across two evaluations.

def test_non_bool_when_denies_under_the_flag(...):
    # when "'yes'" → DENIED.

def test_unlisted_transition_denies_under_the_flag(...):
    # transition "approve" not in ["submit"] → DENIED.
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_moves_asking.py -q`
Expected: FAIL (`asking_move` and `answering_undetermined` are not defined).

- [ ] **Step 3: Implement** `asking_move` and `answering_undetermined`, with the `_when_result` split, as in Interfaces. Extend the `core/facts.py` module docstring with one bullet for `asking_move`, beside `checking_operation`'s.

- [ ] **Step 4: Run the new tests, then the #60 suites, to see them pass**

Run: `uv run pytest tests/test_moves_asking.py tests/test_workflow_when.py tests/test_request_facts.py tests/test_refusal_reasons.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

`git commit -m "feat: ask a move's facts, with an undetermined when (#61)"`

---

### Task 2: The PUT object check on stored content, three-valued and shared

**Files:**
- Modify: `scrud_django/core/authz.py` (`may_act_in_context`, around 311-322)
- Modify: `scrud_django/core/resources.py` (add `stored_write_decision` after `check_object`, around 450)
- Test: `tests/test_moves_object_check.py`

**Interfaces:**
- Produces: `authz.decision_in_contexts(request, permission, obj, contexts) -> scoped_rbac.policy.Decision`.
  - Over `access.usable_contexts(contexts)`, each context reads `condition_resource(obj, c)` through `access.cel_resource(request, …)`, evaluated with `access.policy_for(request).evaluate(permission, access.context_name(c), …)`.
  - The result is ALLOWED if any context is ALLOWED, else UNDETERMINED if any is UNDETERMINED, else DENIED.
  - With no usable context: ALLOWED if `access.request_user(request)` is a superuser, else DENIED (as `access.may_act_on`).
- Change: `may_act_in_context(...)` becomes `decision_in_contexts(...) is Decision.ALLOWED`. This is the one shared path: `grants_allow`, `readable_by_grants` and the route's object check reach it through `_grants_meet`. Add a drift test (Step 1) pinning that this equals `access.may_act_on` for every grant in the grid, so an upstream change to `may_act_in` shows.
- Produces: `resources.stored_write_decision(request, resource_type, content: Mapping) -> Decision`. It answers what the PUT's object check would on the stored `content`, with `request` a PUT carrying the user:
  1. Hooks: for each hook leaf of `requirement_for(resource_type)` (`is_hook`), `leaf.has_object_permission(request, content)`, the same call the route's object check makes (this asks `TypeOptions.checks` in each context and `object_checks`). If any returns `False` or raises a refusal (`REFUSALS`), the result is DENIED.
  2. Grants: `decision_in_contexts(request, Permission("http.PUT", resource_type.type_uri), content, resource_contexts(content))`.
  3. The caller sets the marks (Task 3 runs it under `_checking_write()` and `asking_move`, as the route runs it under `authorizing_write(covered=True)`).
- Ruling: `requirement_for` gives a `Resource` type `[GrantsLeaf, HookLeaf?]`, with no `AnyOf`, so the route's `_object_permitted` asks exactly these two things. Sharing `decision_in_contexts` and the hook leaves is the extraction. `_object_permitted`'s `AnyOf` handling is not restructured.

- [ ] **Step 1: Write the failing tests** in `tests/test_moves_object_check.py`.

```python
@pytest.mark.parametrize("grant", GRID)  # unconditional; CEL "owner == requester.iri"; CEL "stored.x == 1"; none
def test_may_act_in_context_matches_scoped_rbac(grant, ...):
    assert may_act_in_context(req, perm, content, ctxs) == access.may_act_on(req, perm, content, ctxs)  # drift pin

def test_decision_in_contexts_is_three_valued(...):
    # "owner == requester.iri" on content without "owner": UNDETERMINED;
    # with owner == the user: ALLOWED; another owner: DENIED.

def test_decision_in_contexts_any_context_allows(...):
    # Content in ["a", "b"], grant only in "b": ALLOWED.

def test_stored_write_decision_refused_by_a_checks_hook(...):
    # Type registered with checks=(lambda r, t, body, ctx: False,): DENIED even for a superuser.

def test_stored_write_decision_refused_by_object_checks(...):
    # object_checks=(lambda r, t, obj: obj.get("open") is True,) on {"open": False}: DENIED.

def test_stored_write_decision_no_context_is_superuser_only(...):
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_moves_object_check.py -q`
Expected: FAIL (names not defined).

- [ ] **Step 3: Implement** `decision_in_contexts`, rewrite `may_act_in_context` on it, and add `stored_write_decision`.

- [ ] **Step 4: Run the new tests and the whole suite**

Run: `uv run pytest -q`
Expected: PASS, with no change in any existing test.

- [ ] **Step 5: Commit**

`git commit -m "feat: the PUT object check on stored content, three-valued (#61)"`

---

### Task 3: `may_act` in one context

**Files:**
- Create: `scrud_django/core/moves.py`
- Modify: `tests/test_upstream_drift.py`
- Test: `tests/test_moves.py`

**Interfaces:**
- Consumes: Task 1 (`asking_move`, `answering_undetermined`) and Task 2 (`stored_write_decision`). Also `authz._checking_transition`, `_checking_write`, `asking_workflow`, `condition_resource`, `is_workflow_superuser`; `scrud_django.workflow.workflow_policies_for` and `default_workflow_policy_for`; `core.decisions.normalized_contexts_after`; `rbac_contexts_of`.
- Produces, exactly as the spec's §1 code block:
  - `Answer(enum.Enum)`: `YES`, `NO`, `DEPENDS`.
  - `@dataclass(frozen=True) Move(name: str, from_state: str, to_state: str, answer: Answer)`.
  - `@dataclass(frozen=True) Moves(states: tuple[str, ...], exits: tuple[Move, ...], in_place: Answer | None)`.
  - `may_act(user, *, type_iri: str, content: Mapping, contexts: Sequence[str] | None = None, pk=None, grants_only: bool = False, like=None) -> Moves`.
    - `contexts=None` means `rbac_contexts_of(content)`.
    - `like` is an optional live request whose host and scheme (`META` `SERVER_NAME`, `SERVER_PORT`, `HTTP_HOST`, `wsgi.url_scheme`) the asking request copies, so a `USER_IRI` hook that builds URLs gives the same IRI. Nothing is written to `like`.
  - `_answer(decision: Decision) -> Answer` (ALLOWED→YES, DENIED→NO, UNDETERMINED→DEPENDS) and `_worst(*answers) -> Answer`, private helpers Task 4 reuses.
- **The asking request:** `_asking_request(user, *, grants_only, like) -> HttpRequest`, a fresh `django.http.HttpRequest` with `method = "PUT"`.
  - Its `user` is `user`.
  - With `grants_only` and `user.is_superuser`, its `user` is `copy.copy(user)` with `is_superuser = False`. That copy is never saved. Pin in a docstring that the copy is never saved and never escapes the asking request.
  - With that copy, `access.policy_for` builds the grants plus settings and staff defaults (`_build_policy_for` without its superuser branch), and `is_workflow_superuser` is false. No private scoped-rbac name is used.
  - Ruling on the spec's open choice: no upstream MR. The copy reuses scoped-rbac's own builder, and the drift test pins it.
- **The workflow answer of a move in a context with a policy:** under `_checking_transition(name)`, `asking_move(asking, stored=content, type_iri=…, pk=pk, stored_contexts=contexts)`, `asking_workflow(asking, Permission("http.PUT", type_iri), c)` and `answering_undetermined()`, it is `_answer(access.policy_for(asking).evaluate(permission, c, condition_resource({}, c, every=True)))`.
  - The empty body is deliberate: with `every=True` it gives `{"rbac_context": c}`, so any other plain field a CEL grant reads is a missing identifier, which is UNDETERMINED (Review Focus 1).
- **The object part:** under `_checking_write()` and `asking_move(...)`, it is `_answer(stored_write_decision(asking, resource_type, content))`. `resource_type` is the `ResourceType` row for `type_iri`.
- **States and exits in one context:**
  - `states = policy.matching_states(content, policy.state_expressions)`.
  - With exactly one state `s`: exits are `policy.allowed_transitions.get(s, {})` items with `to != s`, in dict order. Each `Move(name, s, to, worst(object, workflow(name), cap))`.
  - `cap` is DEPENDS when the type has a hook leaf (narrow and post-save hooks need the body), else YES.
- **In place:**
  - The name is `policy.allowed_transitions[s][s]` if present, else `"__SAME_STATE__"`.
  - For `s in policy.restrict_update` the name is `policy.in_place_transitions.get(s)`.
  - `in_place` is `None` where no name exists. Otherwise it is the worst of object, workflow(name) and cap, which may be NO.
  - Ruling (spec says both "None if the policy allows none" and "None when refused for every body"): `None` means the policy has no in-place edit; NO means the grants refuse one.
- **A type with no policy in any context** gets `Moves((), (), None)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_moves.py`. Use a two-state policy `filling --submit--> awaiting`, as `tests/test_workflow_when.py` builds one.

```python
def test_unconditional_put_grant_answers_yes(...):
    m = may_act(user, type_iri=T, content={"rbac_context": "org", "state": "filling"})
    assert m.states == ("filling",)
    assert m.exits == (Move("submit", "filling", "awaiting", Answer.YES),)
    assert m.in_place is Answer.YES

def test_no_grant_answers_no(...):            # exits all NO, in_place NO
def test_listed_without_when_is_yes(...):     # scrud_workflow ["submit"]: submit YES, in_place NO
def test_when_on_stored_decides(...):         # README Participant `when`: assignee YES, other NO
def test_when_on_proposed_is_depends(...):    # Assigner "!changed(stored, proposed, [...])" on __SAME_STATE__: in_place DEPENDS
def test_plain_body_field_grant_is_depends_for_owner_and_no_for_other(...):
    # http.PUT CEL "owner == requester.iri"; content owner == user → DEPENDS; owner == other → NO
def test_checks_hook_refusal_is_no(...)       # TypeOptions checks refusing on stored → every exit NO
def test_hooked_type_caps_yes_at_depends(...) # checks hook allowing → unconditional grant gives DEPENDS
def test_restrict_update_without_in_place_is_none(...)
def test_type_without_policy_has_no_moves(...): assert may_act(...) == Moves((), (), None)
def test_grants_only_superuser_gets_their_grants(...):
    su = superuser with no roles
    assert all(e.answer is Answer.NO for e in may_act(su, ..., grants_only=True).exits)
    assert su.is_superuser                                   # the caller's object is not mutated
    assert type(su).objects.get(pk=su.pk).is_superuser       # the copy was never saved
def test_superuser_without_grants_only_is_yes(...)
```

Add to `tests/test_upstream_drift.py`:

```python
def test_policy_for_a_non_superuser_copy_keeps_grants_and_staff_defaults(...):
    # A staff superuser with one RoleAssignment; copy.copy, is_superuser=False on a fresh HttpRequest:
    # policy_for(...) is not the ALLOWED bypass, allows the role's grant and the staff default, refuses others.
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_moves.py tests/test_upstream_drift.py -q`
Expected: FAIL (`scrud_django.core.moves` is missing).

- [ ] **Step 3: Implement** `core/moves.py` as in Interfaces, for content in one context with a policy. The cases Task 4 covers (several contexts, a context without a policy, overlapping states, no state, no context) may raise `NotImplementedError` until Task 4 replaces it.

- [ ] **Step 4: Run to see them pass, plus the core-imports check**

Run: `uv run pytest tests/test_moves.py tests/test_upstream_drift.py tests/test_core_imports.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

`git commit -m "feat: may_act answers a resource's moves in a context (#61)"`

---

### Task 4: `may_act` across contexts, overlaps, superusers, and parity with real PUTs

**Files:**
- Modify: `scrud_django/core/moves.py`
- Test: `tests/test_moves.py`, `tests/test_moves_parity.py`

**Interfaces:**
- Consumes: Task 3's `may_act`, `_worst`, `_answer` and asking request.
- **Contexts** are those `workflow_check` asks for an `Update` keeping the stored contexts: `normalized_contexts_after(contexts, contexts)`.
  - Policies come from `workflow_policies_for(type_iri, contexts)`, or `[(None, default_workflow_policy_for(type_iri))]` when the contexts are `[None]`, exactly as `core/workflow.py:368-372`.
  - `states` is the union, in context order, of each context's matching states.
  - Exits are the union of each context's exits, one `Move` per `(from, to, name)`, first-seen order.
  - Each move's answer is the worst over contexts:
    - **A context with a policy that lacks the move** from its state: NO.
    - **A context without a policy** (in the contexts kept): `a` is the policy evaluated as in Task 3 with transition `None`, and `b` is the same under `_checking_write()` instead of `_checking_transition`. The context answers YES if `a` is YES; NO if `b` is NO; NO if `a` is NO and `b` is YES; else DEPENDS. This mirrors `authorize_without_policy` plus the request check, which refuses where `b` is NO.
    - **Context `None`** (the resource is in no context): YES for a workflow superuser of the asking request, else NO.
- **Content in several states in a context:**
  - For a non-superuser of the asking request (`is_workflow_superuser`), every exit from those states answers NO, and `in_place` is `None`.
  - For a superuser, `__OVERRIDE__` is evaluated (YES unless hooks refuse or cap).
- **Content in no state** in a context: no states, no exits from it, and `in_place` `None`, unless the user is a superuser of the asking request. Then `in_place` is the override's answer.
- **Isolation:** `may_act` sets nothing on `like` or on any request but its own asking request. All marks and context variables are reset on exit, even on an exception.

- [ ] **Step 1: Write the failing tests.** In `tests/test_moves.py`:

```python
def test_a_context_that_says_no_makes_no(...):          # content in ["a", "b"], grant only in "a" → NO
def test_a_context_whose_policy_lacks_the_move_is_no(...)  # stored policy in "b" without "submit" → NO
def test_a_context_without_policy_and_a_scrud_workflow_grant_is_no(...)
def test_a_context_without_policy_and_an_unconditional_grant_is_yes(...)
def test_overlapping_states_answer_no_and_list_states(...):
    m = may_act(user, ..., content=<in both "filling" and "review">)
    assert set(m.states) == {"filling", "review"} and all(e.answer is Answer.NO for e in m.exits)
def test_overlapping_states_superuser_override_is_yes(...)
def test_no_context_is_superuser_only(...)
def test_asking_inside_a_live_write_leaves_its_facts(...):
    # Inside a real PUT's object check (a TypeOptions.checks hook that calls may_act for another user),
    # may_act answers as outside, and the PUT's own conditions still read its own stored/proposed
    # (a grant "proposed.x == 1" allows the PUT with x == 1).
def test_may_act_leaves_nothing_on_like(...):
    # After may_act(user, ..., like=req): no attribute named _scrud_* added to req or req._request,
    # access.policy_for cache on req unchanged, req.user unchanged.
```

In `tests/test_moves_parity.py`, check each answer against real PUTs through the ninja test client. For each grant in GRID and each move of a two-state policy, against bodies `B` in the target state (one plain, one with `owner` changed, one with `answers` changed):

```python
GRID = [unconditional, wf_listed_no_when, wf_when_stored, wf_when_requester,
        wf_when_prior_states, wf_when_proposed, cel_on_stored, cel_owner_plain_field,
        refusing_checks_hook]

@pytest.mark.parametrize("grant", GRID)
def test_answer_agrees_with_real_puts(grant, ...):
    answer = <may_act answer for the move>
    results = {put(body).status_code < 300 for body in B}
    if answer is Answer.YES: assert results == {True}
    if answer is Answer.NO:  assert results == {False}
    # DEPENDS: no assertion on results (over-reporting is accepted), but these grants must
    # answer DEPENDS, not YES or NO: wf_when_proposed, cel_owner_plain_field (owner).
```

Each PUT runs in its own savepoint, with the row restored, so every body starts from the same stored content.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_moves.py tests/test_moves_parity.py -q`
Expected: FAIL on the new cases.

- [ ] **Step 3: Implement** the rules in Interfaces.

- [ ] **Step 4: Run to see them pass**

Run: `uv run pytest tests/test_moves.py tests/test_moves_parity.py tests/test_moves_asking.py tests/test_moves_object_check.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

`git commit -m "feat: may_act across contexts, as the write decides (#61)"`

---

### Task 5: `may_act_on` and `actionable`

**Files:**
- Modify: `scrud_django/core/moves.py`
- Test: `tests/test_moves.py`

**Interfaces:**
- Produces: `may_act_on(user, resource: Resource, *, grants_only=False, like=None) -> Moves`. It calls `may_act` with `type_iri=resource.resource_type.type_uri`, `content=content_of(resource)` and `pk=resource.pk`.
- Produces: `@dataclass Examined(count: int = 0, capped: bool = False)`, the cap signal (ruling on the spec's open shape).
- Produces: `actionable(user, resources: QuerySet[Resource], *, grants_only=False, limit: int | None = None, examined: Examined | None = None, like=None) -> Iterator[tuple[Resource, Moves]]`.
  - It walks `resources` in the queryset's own order, in chunks of 500 (`.iterator(chunk_size=500)`, with `select_related("resource_type")`), using **one** asking request for every row, so the policy is built once.
  - It yields the rows with at least one exit answered YES or DEPENDS.
  - `limit` caps the rows examined. When a row beyond `limit` exists, `examined.capped` is `True`. `examined.count` is the number examined.

- [ ] **Step 1: Write the failing tests**

```python
def test_may_act_on_reads_the_stored_resource(...)
def test_actionable_yields_only_rows_with_a_real_exit(...)   # 3 rows: yes, depends, no → 2 yielded
def test_actionable_keeps_queryset_order(...)
def test_actionable_cap_counts_examined_rows(...):
    ex = Examined(); list(actionable(u, qs, limit=2, examined=ex))
    assert ex.count == 2 and ex.capped is True
def test_actionable_exactly_at_the_cap_is_not_capped(...)    # 2 rows, limit 2 → capped False
def test_actionable_builds_the_policy_once(django_assert_max_num_queries / mock _build_policy_for call count == 1)
```

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_moves.py -q -k "may_act_on or actionable"`
Expected: FAIL.

- [ ] **Step 3: Implement** `may_act_on`, `Examined` and `actionable`.

- [ ] **Step 4: Run to see them pass**

Run: `uv run pytest tests/test_moves.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

`git commit -m "feat: actionable lists the resources a user may move along (#61)"`

---

### Task 6: The `my-work` computed type

**Files:**
- Modify: `scrud_django/families.py` (`my_work_type_spec()`, `my_work(request, key)`, `MY_WORK_SLUG = "my-work"`, `MY_WORK_TYPE_URI = "http://api.openteams.com/json-ld/MyWork"`)
- Modify: `scrud_django/ninja/api.py:458` (served beside `family_type_specs()` when `families`)
- Modify: `scrud_django/drf/families.py` (`family_resource_type_urls` also registers `my_work_type_spec()` with `registration.computed_urls` and `ComputedResourceViewSet`, as `ui/studio/computed.py:studio_computed_type_urls` does)
- Create: `MyWork-schema.json` and `MyWork-ld.json` beside `TypeFamily-schema.json`
- Modify: `tests/test_front_end_parity.py`
- Test: `tests/test_my_work.py`

**Interfaces:**
- Consumes: Task 5's `actionable` and `Examined`; `core.families.all_families`, `serves`, `served_family_types`; `core.versions.serving_label`; `core.computed.check_authenticated`; `core.resources.object_readable`; `core.types.requirement_for`; `core.urls.type_reverse`.
- Produces: `my_work(request, key: str) -> dict`, the `compute`:
  1. `check_authenticated(request)`.
  2. A `key` other than `"mine"` raises `Http404`.
  3. `label = serving_label()`. The families are those served for `label`.
     - With `?family=<prefix>`, only the family whose `prefix` equals it.
     - A `family=` naming no served family raises `Http404`.
  4. `types = served_family_types(label=label)`, narrowed to those under the chosen prefixes.
  5. `rows = Resource.objects.filter(resource_type__in=types).order_by("-modified_at", "-pk")`: one query, newest first, one shared cap.
  6. Filter rows per row to those the requester may GET: `object_readable(request, rt, row, requirement_for(rt))`.
     - Do this inside a generator handed to `actionable` (or by giving `actionable` the readable rows lazily), so unreadable rows count toward the cap but never appear.
     - Ruling: the cap counts rows examined, readable or not, so the cost is bounded.
  7. Call `actionable(request.user, …, grants_only=True, limit=max_rows, examined=ex, like=request)`, with `max_rows = getattr(settings, "SCRUD_MY_WORK_MAX_ROWS", None) or conditional_list_max_rows()`.
  8. Each item is `{"href": type_reverse(<detail of row>, request), "type": rt.type_uri, "states": list(m.states), "exits": [{"name", "to", "answer": e.answer.value} for YES/DEPENDS exits]}`.
  9. Return `{"items": [...], "complete": not ex.capped}`.
- If `actionable` takes a queryset only, give it a filtered queryset per chunk, or widen its parameter to `Iterable[Resource]`. Widening is the expected route; keep Task 5's tests passing.

- [ ] **Step 1: Write the failing tests** in `tests/test_my_work.py`, on ninja and DRF (parametrized, as `tests/test_studio_computed.py`).

```python
def test_my_work_lists_the_assignees_work(client_for):   # README Participant grant; assignee sees item, exit submit "yes"
def test_my_work_omits_a_non_assignees_items(...)
def test_my_work_omits_an_unreadable_item_with_a_yes_move(...)   # PUT grant, no GET grant → absent
def test_my_work_lists_an_item_readable_without_list_grant(...)   # item GET grant only
def test_my_work_superuser_sees_their_grants_only(...)
def test_my_work_order_is_newest_first_across_types(...)
def test_my_work_cap_sets_complete_false(settings):
    settings.SCRUD_MY_WORK_MAX_ROWS = 2   # 3 actionable rows → 2 examined, complete False, status 200
def test_my_work_family_param_narrows(...)
def test_my_work_unserved_family_is_404(...)
def test_my_work_unknown_key_is_404(...)
def test_my_work_requires_authentication(...)   # 401/403 as other computed types answer
def test_my_work_is_read_only(...)               # POST/PUT/DELETE 405; OPTIONS ok
```

Add a `my-work/mine/` case to `tests/test_front_end_parity.py`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_my_work.py tests/test_front_end_parity.py -q`
Expected: FAIL (route missing).

- [ ] **Step 3: Implement** as in Interfaces.

- [ ] **Step 4: Run to see them pass, then the family and computed suites**

Run: `uv run pytest tests/test_my_work.py tests/test_front_end_parity.py tests/test_family_router.py tests/test_family_router_drf.py tests/test_computed_types.py tests/test_core_imports.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

`git commit -m "feat: my-work lists what the requester may move along (#61)"`

---

### Task 7: Benchmark, docs and follow-ups

**Files:**
- Create: `tests/test_my_work_bench.py`
- Modify: `pyproject.toml` (`markers`: add `"bench: timing benchmarks; skipped unless --run-bench"`), `tests/conftest.py` (a `--run-bench` option that un-skips them)
- Modify: `README.md` (new section "What a user may do now, and my work", after the #60 assignee example around line 2160)
- Modify: `docs/release-notes.md` (Unreleased → Added)
- Modify: `docs/follow-ups.md`

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1: Write the benchmark.** `@pytest.mark.bench`, `test_my_work_cost[1000|10000]`:
  - seed one family with N instances across 3 types, with the README's Participant grants, one in ten assigned to the requester;
  - time `my-work/mine/` with `SCRUD_MY_WORK_MAX_ROWS = N`;
  - print rows per second, and assert only that it answers 200 and `complete` is `True`.
- [ ] **Step 2: Run it on SQLite**

Run: `uv run pytest tests/test_my_work_bench.py --run-bench -q -s`
Expected: two timings printed. Without `--run-bench` the tests are skipped.

- [ ] **Step 3: Write the docs.**
  - **README section:** `may_act`, `may_act_on` and `actionable` with a short example. Cover the three answers, what `grants_only` does, and that `my-work/mine/` lists readable work and `complete`. Mention `SCRUD_MY_WORK_MAX_ROWS` and `?family=`.
  - **Release notes:** an "Added" bullet each for `scrud_django.core.moves` and `my-work`.
  - **Follow-ups (anchored):**
    - `my-work-cost`, with the SQLite timings, and PostgreSQL to be filled by the DB-suite run;
    - `may-act-own-models`;
    - `my-work-all-work` (superusers' all-work view, with a UI).
- [ ] **Step 4: Run the docs and lint checks**

Run: `uv run ruff check . && uv run ruff format --check . && uv run pytest tests/test_readme*.py tests/test_docs*.py -q` (whichever doc tests exist: `ls tests | grep -i -e readme -e docs`)
Expected: PASS.

- [ ] **Step 5: Commit**

`git commit -m "docs: may_act, actionable and my work; benchmark (#61)"`

---

## Finish

After the final review, run the full suite (`uv run pytest -q` and `uv run pytest -q --reverse`), the no-DRF suite, and the PostgreSQL/MySQL/MariaDB suites with the Docker-network runner script. Record the PostgreSQL benchmark in `my-work-cost`. Then ask the owner before pushing or opening an MR.
