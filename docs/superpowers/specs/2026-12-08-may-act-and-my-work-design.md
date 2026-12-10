# What a user may do to a resource now, and "my work" (#61)

Issue #61. This is S5 of the checklist app ([design](https://gitlab.com/dcharbon/scrud-checklists/-/blob/main/docs/superpowers/specs/2026-12-04-checklist-app-design.md), §6.5–6.6), part of epic #64. It depends on S1 (#59, type families) and S2 (#60, conditions that read the requester and the operation's facts), and both are merged.

## Intent

The checklist app asks one question in three places: **which workflow moves can this user make on this resource right now?**

- The **my-work page** lists the instances where the requester can move the work along.
- **Notification** (S3, later) tells a state's assignee about an instance that has entered their state, but only if they can act on it.
- The **"no silent stalls" check** (an S2 stored condition, later) refuses to assign someone who has no way out of the state they're assigned to.

The owner's principle is that what the app needs is built in scrud in general. So scrud answers the question in its core, for any governed type, and serves "my work" as a computed resource type over type families. The app only reads it.

## Goals

1. **A core question, `may_act`.** Given a user and a resource's content (stored, or about to be written), it lists the workflow moves out of the content's current state or states. Each move gets one of three answers: **yes**, **no**, or **depends** (it depends on what the write would contain). The answers are those **the whole PUT** making that move would get, as far as they can be decided without its body:
   - the PUT's object check on the stored row: plain CEL grants on the stored content, and the type's `object_checks` and `TypeOptions.checks`;
   - its workflow check: `scrud_workflow` with its `when`, CEL conditions reading #60's facts, and every context of the resource.
2. **The reverse question over many resources, `actionable`.** It lists the resources in a queryset where the user has at least one real exit answered yes or depends.
3. **A computed resource type, `my-work`.** It answers `actionable` for the requester over the families the API serves, on ninja and DRF alike.
4. **It works without an HTTP request and for any user.** Notification runs after commit in the outbox, and the stall check asks about the assignee, not the requester.
5. **Measured cost.** v1 evaluates row by row on today's storage. A benchmark records the cost, which feeds the generated-tables track (S8).

## Non-goals

- The stall check and notification themselves (S2's stored condition and S3's action bindings). They call `may_act` later.
- "All work" for superusers, and any UI for my work. A UI may add an all-work view later.
- `__INITIALIZE__` ("may U create one?") and DELETE. Moves are updates (PUT) only.
- An app's own models (`core.transitions.govern`, `ModelWorkflow`). v1 answers for scrud `Resource`s, which is what families hold; own models are follow-up `may-act-own-models`.
- Overlapping states as a feature (#40). v1 answers as today's write does (below), and follows the write when #40 changes it.
- Pushing condition evaluation down to SQL, or caching or maintaining a table of who can act on what. That belongs to S8.

## Anti-goals (failure even if it works)

- **An answer that differs from what the write would get.** For example: yes when the PUT would be refused, or no when it would be allowed with that body.
- **Listing a resource the requester cannot read** (GET), or revealing its existence through my work. Hidden equals missing.
- **Treating "can't decide without the body" as yes or as no.** It is depends.
- **A request whose evaluation changes state:** no writes, no workflow marks left on a live request, and no facts leaking into other checks (#60's positive scoping).
- **Two decision paths that can drift apart.** The asking path must reuse `scrud_workflow`'s decision code, not copy it.

## Decisions made with the owner

- **Three answers:** yes / no / depends. Both my work and the stall check count depends as able to act.
  - **yes** means the PUT making the move would be allowed whatever its body, provided the body sits in the target state.
  - **no** means it would be refused whatever its body.
  - **depends** is everything else. That includes a condition that errors on stored data alone, such as reading a key the stored content lacks. Over-reporting depends is accepted; a wrong yes or a wrong no is not.
- **The whole PUT, not only the workflow check** (owner, 2026-12-08). The stored-row object check is asked too, so a refusal that is certain without the body is a definite no.
- **Overlapping stored states match today's write** (owner, 2026-12-08). An update of content in several states is refused for everyone but superusers (`WorkflowAmbiguousStateError`, `scrud_django/workflow.py:236-245`), so every exit answers no and the states are still listed. When #40 changes the write, `may_act` follows, because it mirrors the write path.
- **Approach B: a dedicated asking path.** It is neither a replayed PUT nor a reading of the grants without evaluating them. The policy is evaluated with scoped-rbac's three-valued `evaluate`, so ALLOWED, DENIED and UNDETERMINED become yes, no and depends.
- **My work is scoped to the user's grants.** A superuser's bypass is ignored there, so a superuser sees the moves their grants give them. An "all work" view for superusers can come later with a UI.
- **My work is defined by authorization, not by an `assignees` field.** "Assigned to me" comes from the grants' conditions, for example the Participant `when` in the README's #60 section. scrud knows nothing of assignees.

## Approaches considered

- **A. Replay a write.** Build a stand-in PUT, record the write's facts (`stored` the row, `proposed` unknown), and call `core.workflow.allowed()` once per move.
  - It reuses the write's exact path.
  - It fakes a method and a body, depends on the write-scoped marks that took three fix rounds in #60, and gives only yes or no.
  - Not chosen.
- **B. A dedicated asking path (chosen).**
  - A facts mark for a hypothetical move.
  - The user's policy is evaluated three-valued for `http.PUT`.
  - The write's `scrud_workflow` decision code is shared.
  - A minimal request carries the user.
- **C. Read the grants without evaluating them.** Read `authorized_transitions` and skip `when`. It is fast, but it cannot see who is assigned. Rejected.

For my work, a maintained "who can act on what" table was considered and left to S8: it goes stale when grants change.

## Design

### 1. The question: `scrud_django.core.moves`

A new module, framework neutral like the rest of `core`:

```python
class Answer(enum.Enum):
    YES = "yes"
    NO = "no"
    DEPENDS = "depends"

@dataclass(frozen=True)
class Move:
    name: str          # the transition's name in the policy
    from_state: str
    to_state: str
    answer: Answer

@dataclass(frozen=True)
class Moves:
    states: tuple[str, ...]     # the states the resource's content is in (overlap allowed)
    exits: tuple[Move, ...]     # moves to another state, in policy order
    in_place: Answer | None     # __SAME_STATE__ (an in-place edit); None if the policy allows none

def may_act(user, *, type_iri, content, contexts, pk=None, grants_only=False) -> Moves: ...
def may_act_on(user, resource, *, grants_only=False) -> Moves: ...  # a stored Resource
def actionable(user, resources, *, grants_only=False, limit=None) -> Iterator[tuple[Resource, Moves]]: ...
```

How `may_act` works:

- **Content, not only stored rows.** `may_act` takes the content and its contexts, so the stall check can ask about an assignment that is being written. `content` plays the part of `stored` for the hypothetical move. `may_act_on` is the convenience for a stored `Resource`, reading its content as a GET reads it.
  - It must give the right answer when called inside a live write's checks. Its asking request is separate, its marks are positively scoped, and the live write's facts record is untouched. Test this.
- **States and moves, per context, as the write.**
  - In each of the resource's contexts, the policy is looked up as the `Resource` workflow check looks it up (`workflow_policies_for`, `default_workflow_policy_for`, `core/workflow.py:371-374`), and the states are `matching_states` of the content under it.
  - The **exits** are the union, over the contexts' policies, of `allowed_transitions` from the content's state to a different state: one `Move` per (from, to, name).
  - A move is then answered per context as the write would be there:
    - In a context whose policy does not define that move from the content's state, the write would fail there, so that context answers **no**.
    - In a context with no policy, it answers as `authorize_without_policy` decides (`core/workflow.py:541-561`): a grant conditioned only on `scrud_workflow` gives no there, and an unconditional or CEL grant is evaluated.
  - When the content matches several states in a context, every exit answers no, as today's write refuses it. A superuser without `grants_only` gets yes, as their write's `__OVERRIDE__` would.
  - `in_place` answers the edit that stays in the state, named exactly as `determine_transition` names it (`scrud_django/workflow.py:217-263`): `allowed_transitions[s][s]` where the policy has one (it can come from a transition listing several states), else `__SAME_STATE__`, and `restrict_update` states only through their `in_place_transitions`. It is `None` when the write would be refused for every body.
- **The object check on the stored row.** The answer covers the whole PUT, so `may_act` also asks what the PUT's object check would ask of the stored content:
  - the user's `http.PUT` grants, evaluated on the stored content with the same facts (plain fields read from `content`, not from an unknown body);
  - the type's `object_checks` and `TypeOptions.checks`, given the stored resource (`core/types.py:178-189`, `scrud_django/registration.py:2384-2400`).

  A definite refusal there makes every move no. An undetermined one caps every move at depends. The check is reached through the core's own functions, not a route: the planner extracts what `check_object` / `load_for_read` (`core/resources.py:416-450, 524-546`) ask into a function both the route and `may_act` call, with no second copy.
- **Each move's workflow answer** is what the workflow check would decide for a PUT making that move, by `user`, in each context of the resource:
  - The user's policy is evaluated for `Permission(http.PUT, <the resource's type IRI>)` in that context with `RootPolicy.evaluate`. ALLOWED becomes yes, DENIED no, and UNDETERMINED depends.
  - Contexts combine the way the write requires every context to pass. The answer is no if any context answers no, otherwise depends if any answers depends, otherwise yes.
  - A resource in no context is decided as the write is: superusers only, unless `grants_only`, where it is no.
- **The facts seen while asking** (`core/facts.py`) come from a new mark, `asking_move(user, resource, move)`, positively scoped: it covers only checks of `http.PUT` on the resource's type and pk.
  - `requester` is the user.
  - `action` is `http.PUT`.
  - `stored` is the resource's stored content, read as a GET reads it.
  - `proposed` is **unknown**: #60's `UNKNOWN`, a value CEL cannot read.
  - `prior_states` is the resource's states.
  - `transition` is the move's name, or `__SAME_STATE__`.
  - The plain fields a CEL condition reads from a write's body are unknown too, so a condition that reads them answers depends.
- **`scrud_workflow` in the asking path.** `core.authz.authorized_transitions` keeps its rules: a move not in the grant's list does not allow, and with no `when` a listed move allows. A `when` is evaluated with the facts above. Under the asking mark, the operator returns the **three-valued** result:
  - `True` and `False` stay as they are.
  - `None`, which scoped-rbac reads as UNDETERMINED, is returned when `when`'s evaluation errors because it reads an unknown fact, for example `changed(stored, proposed, …)` or a plain body field.
  - Outside the asking mark, behaviour is unchanged: an error denies.
  - This is one code path with a flag set by the mark, not a copy.
- **Narrow checks.** The workflow check's `narrow` hooks, `(request, body, context) -> bool`, are asked with the body as sent. There is no body here, so they are not asked during the workflow part. A move that would be yes on a type with narrow checks answers **depends**. (My call: it is honest, and refusing outright would under-report work.) The same hooks asked on the stored resource in the object check (above) are asked, and can give a definite no.
- **Type hooks refuse superusers too**, even about `__OVERRIDE__` (`core/workflow.py:31-32`). So a superuser's move on a hooked type answers as the hooks decide, not yes outright.
- **`grants_only`.** The user's policy is built from their grants without scoped-rbac's superuser bypass: the settings defaults, the staff defaults for a staff user, and their `RoleAssignment`s, exactly as `_build_policy_for` builds them (`scoped_rbac/access.py:352-360`) but without the superuser branch. Without `grants_only`, a superuser's moves are all yes, as their write would be. scoped-rbac builds the bypass into `_build_policy_for`, so scrud needs the policy without it:
  - preferably a small public scoped-rbac function (a U-item upstream, merged and released before this ships);
  - failing that, a scrud-side wrapper, with `tests/test_upstream_drift.py` pinning what it relies on.
  - Which one is the planner's call after checking upstream. A drift test is required either way.
- **The asking request.** `may_act` builds a minimal `HttpRequest` carrying `user`, with no session, body or method side effects, so that scoped-rbac's `policy_for` and the `REQUEST_FIELDS` hook (requester) work. The policy is cached on that request.
  - `actionable` reuses one asking request per user across rows, so the policy is built once.
  - Nothing is written to, or marked on, the caller's live request.
- **Results.**
  - `Moves.exits` keeps the order of `allowed_transitions`.
  - A resource whose type has no workflow policy in any context gets `Moves((), (), None)`.
  - Content that matches no state has no states and no exits (its write would be refused). Content in several states lists them all, with every exit answered as above (no, as today's write).

`actionable(user, resources, …)` runs `may_act_on` over a queryset in the queryset's own order, in chunks, and yields each resource with at least one exit answered yes or depends. `limit` caps the rows *examined*, not the rows yielded. The caller learns that the cap was reached from a sentinel or attribute; the planner chooses the exact shape.

### 2. "My work": a computed resource type

- **Route.** `my-work`, served by every `api()` (and DRF's `scrud_django.drf.urls`) where families are served (`families=True`). It is a computed type in the existing style: `computed_resource_type_spec`, GET, HEAD and OPTIONS only, authenticated, and an ETag taken from the content.
  - Its one key is `mine`, so the URL is `my-work/mine/`, following the precedent of `ui-selectable-branches/mine/`.
  - An optional query parameter, `family=<prefix IRI>`, narrows it to one family.
  - An unknown key or an unserved family is 404.
- **Content.**
  ```json
  {"items": [{"href": "<item URL>", "type": "<type IRI>", "states": ["filling"],
              "exits": [{"name": "submit", "to": "awaiting_approval", "answer": "yes"}]}],
   "complete": true}
  ```
  - The items are the instances of the served family types (`served_family_types` for the serving label) that the requester may **read**, have a workflow policy, and have at least one exit answered yes or depends under `actionable(request.user, …, grants_only=True)`.
  - **Readable** means the requester may GET the item on its detail route, checked per row (as `ui/studio/computed.py:372` `_latest_readable` does). The type's list grant is not required: a participant may hold item GET only. `readable_queryset` is not used, because it asks the list grant and raises `ConditionalListTooLarge`.
  - Items are ordered most recently modified first, then by pk.
  - The rows are examined in that same order, in one query across every family type, so the cap is shared and never drops recent work in favour of old.
  - `exits` lists only the yes and depends exits.
  - `href` is the item's URL in the serving API (`core.urls.type_reverse`).
- **Cap.** Rows examined are capped by a setting, `SCRUD_MY_WORK_MAX_ROWS` (top-level, like `SCRUD_WORKFLOW`), defaulting to `conditional_list_max_rows()`. When the cap is reached, `complete` is `false`. My work never raises `ConditionalListTooLarge` or refuses for a missing list grant.
- **Parity.** The ninja and DRF answers are identical. Add the case to `tests/test_front_end_parity.py`.

### 3. Measuring the cost

- A benchmark test, marked `bench` and skipped by default, seeds a family with N instances (1k, 10k) across a few types, with the README's assignee grants. It times `my-work/mine/`.
- Results for SQLite and PostgreSQL are recorded in a new follow-up, `my-work-cost`, with the measured rows per second, as input to S8.

## Constraints

- `core` stays framework neutral (`tests/test_core_imports.py`). Front ends call only the core.
- All four databases and both front ends behave alike. Python 3.11–3.13.
- #60's guarantees hold:
  - the asking mark is positively scoped;
  - no body ever sets a fact;
  - a malformed `when` still denies and logs once;
  - superusers still bypass `when` on writes.
- No change to how any write, list or OPTIONS answer is decided today. The asking path is new and separate.
- Follow-ups go in `docs/follow-ups.md` with anchors. Commit subjects end with `(#61)`.

## Testing (Review Focus)

- **Parity with the write path.** For a grid of grants × each move, `may_act`'s answer agrees with real PUTs:
  - yes ⇒ every tested body in the target state is allowed;
  - no ⇒ every tested body is refused;
  - depends ⇒ the tested bodies are not all decided the same way, or a condition errors on stored data.

  The grid: unconditional, `authorized_transitions` with and without `when`, a `when` reading `stored`/`requester`/`prior_states`, a `when` reading `proposed`, a CEL condition on `stored`, a plain-field CEL grant such as `owner == requester.iri` (definite no for a non-owner from the object check), and a type `checks` hook that refuses.
- **The README's assignee example.** The assignee gets `submit` yes, a non-assignee gets no, and an Assigner's in-place edit is depends (`!changed(…)`).
- **Overlapping states:** every exit is no, as today's write; the states are listed.
- **Multiple contexts:** a no in one context gives no; a context whose policy lacks the move gives no; a context with no policy follows `authorize_without_policy`.
- **Asking inside a live write's checks** gives the right answer and leaves the write's facts untouched.
- **Superusers:** all yes without `grants_only`; their grants only with it.
- **No live-request side effects:** after `may_act`, the caller's request has no facts record, no workflow mark and no cached policy for another user.
- **My work** lists only resources the requester may GET. A hidden resource never appears, even with a yes move; an item readable without the type's list grant does appear.
- **The cap** sets `complete: false`.
- **`family=`** narrows. A family not served is 404.
- **Parity case** on both front ends.

## Left to the planner

- The exact shape of `actionable`'s cap signal.
- Whether scoped-rbac gains a public "policy from grants" function (upstream MR first) or scrud wraps it.
- How the `scrud_workflow` three-valued flag is threaded: a context variable set by `asking_move`, alongside `_transition`.
- The README section ("What a user may do now, and my work"), and the release notes.
