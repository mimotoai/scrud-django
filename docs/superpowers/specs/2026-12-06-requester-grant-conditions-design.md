# Grant conditions that read the requester, on every operation — design

Status: draft for the owner's approval, 2026-12-06. Issue: #60 (S2 of the
checklist-app epic #64). Driven by the scrud-checklists app
(`dcharbon/scrud-checklists`, `docs/superpowers/specs/2026-12-04-checklist-app-design.md`,
§6.5 "Only the assignee acts").

## Intent

Grants, given through role assignments in a context, authorize every operation
scrud serves. A grant's condition should be able to read **who is asking** and
**what the operation does**, for example "only the assignee of a state the
stored instance is in may change its answers" or "only the owner may delete
it". This must work for **any operation**: a read, a list, a create, an
update, a delete, or a route of an app's own **(owner)**. A refused requester
is told why, with the `message` of the condition that refused them
**(owner)**.

The owner's model, which this design keeps **(owner)**:

- A workflow policy matches states as patterns on content and connects them
  with transitions. Nothing in a policy reads the requester.
- Grants authorize. A grant can limit its holder to some transitions
  (`scrud_workflow`) and narrow further by conditions such as
  `assignee == current user`.
- A grant only ever authorizes *valid* operations. The JSON Schema, the
  policy's states, transitions and `restrict_update` apply on top of every
  grant.
- Every operation is governed except a superuser's, as today.
- Resource types such as the checklist's are ordinary scrud types. Nothing in
  scrud-django knows about checklists.

## Owner decisions

- **Approach A: scrud supplies request facts to every grant condition it
  evaluates.** It does this through scoped-rbac's existing hook for
  request-dependent fields (`access.cel_resource`: an object's
  `cel_resource(request)`, which `RoleAssignment` already uses), plus a `when`
  on `scrud_workflow` that reads the same facts. Not chosen:
  - **B, one new scrud operator for everything.** Plain CEL conditions would
    still not see the requester: two condition languages for one purpose, and
    a duplicate of evaluation scoped-rbac already does.
  - **C, upstream U2 only** (scoped-rbac adds `requester` to its CEL).
    scoped-rbac cannot know the stored and proposed content together, the
    states, or the transition, so the assignee rule would still need scrud. A
    does not rule out C later: both should use the name `requester`.
  - **Earlier framings, set aside:** a stored write-condition resource,
    conditions on `TypeFamily` and `TypeDefinition`, and actor conditions in
    `WorkflowPolicy`. They put authorization outside grants, or put the
    requester into the workflow. A `when` limited to `scrud_workflow` alone
    was also set aside, because it did not cover every operation.
- **Every operation.** No HTTP method or route kind is left out.
- **Refusals carry their messages.**
- **No dependency on type families.** Grants name type IRIs, as today. Grants
  on a whole family are U1, upstream.

## Goals

### 1. The request facts

Every CEL grant condition scrud evaluates reads these variables, beside the
content's own top-level fields, which it reads as today:

| Variable | Value |
|---|---|
| `requester` | `{"iri": <the user's IRI>}`, from scoped-rbac's `SCOPED_RBAC["USER_IRI"]` hook (`scoped_rbac.iris.user_iri`). `null` for an unauthenticated request. |
| `action` | The permission's action IRI (`http.GET`, `http.PUT`, ...). |
| `stored` | The stored content, as it is in the context being evaluated. `null` where there is none: a create, a move into the context, a list's request check, or any check made before the resource is looked up. |
| `proposed` | The body, as it is in the context being evaluated. `null` where there is none: a read, a list, a delete. |
| `prior_states` | The names of the states `stored` is in under the context's workflow policy: a list, `[]` with no `stored` or no policy. A list so that conditions keep working when overlapping states land (#40, S6). |
| `transition` | The transition the workflow check is authorizing. `null` outside it. |

These are **scrud's names, and scrud's values win.** A content property with
one of these names is shadowed in conditions, which read it as
`stored.<name>` or `proposed.<name>`. Otherwise a body carrying
`"requester": ...` could impersonate someone in the request check. A new
system check, a Warning, names each type whose JSON Schema declares a
top-level property with a reserved name.

The context being evaluated stays what it is today: `rbac_context`, as
scrud's `in_context` and `with_context` already present it.

### 2. Wherever a grant condition is evaluated

The facts reach every evaluation of a grant's condition that scrud makes or
causes:

- the request check, the object check, a list's per-row check (scoped-rbac's
  conditional list, up to `SCOPED_RBAC["CONDITIONAL_LIST_MAX_ROWS"]`), the
  post-save check and the workflow check;
- on every front end: ninja, DRF (`IsAuthorized` and the views' object
  checks), the UI and the studio;
- for every method, including OPTIONS's `Allow` (scrudful's copy of a check),
  DELETE, and an `@action` of a DRF viewset subclass that asks the grants;
- for an app's own models. Those served through scrud's core
  (`ModelWorkflow`) get the facts from it. A model checked directly by
  scoped-rbac's ninja blocks (`rbac_load`, `item_check`) gets them by using a
  scrud helper that gives the model a `cel_resource(request)`: a mixin, or a
  function the model's own `cel_resource` calls.

A test proves each path supplies the facts, on both front ends
(`front_end`), with parity coverage.

### 3. `scrud_workflow` takes a `when`

A grant has one condition, and scoped-rbac's grammar has no AND. So "these
transitions, and only for the assignee" lives in one condition:

```json
{"operator": "scrud_workflow",
 "authorized_transitions": ["__SAME_STATE__", "submit"],
 "when": "prior_states.exists(s, s in stored.assignees && stored.assignees[s] == requester.iri)"}
```

- With `when`, a listed transition is allowed only when `when` is `true`.
  Without it, the grant means what it means today.
- `when` reads the facts above and the body's top-level fields, as a CEL
  condition would. It is compiled in scoped-rbac's configured environment, so
  the same functions are available.
- It is evaluated in the workflow check, where every fact is known. In the
  write's other checks (its request, object and post-save checks) the operator
  allows as today, because the workflow check follows and decides.
- A `when` that is not a string, or does not compile, makes the condition
  invalid. It denies everywhere and is logged at ERROR once per value, as a
  malformed `authorized_transitions` is (`_report_malformed`).

### 4. CEL functions

scrud registers its built-in functions with scoped-rbac
(`scoped_rbac.conf.register_cel_function`) when the app is ready, as it
registers the `scrud_workflow` operator. Plain CEL grant conditions and
`when` can then both use them. The first is `changed(stored, proposed,
keys)`: true when any key in the list `keys` differs between the two
mappings. A key present on one side and absent on the other counts as
changed. When `stored` is `null`, every key present in `proposed` counts.

Example: the Assigner role's in-place update,
`"when": "!changed(stored, proposed, ['answers', 'submitted', 'review'])"`.

### 5. Messages on refusal

A refusal answers with the `message` of each condition evaluated for the
refused permission that was not met, found with scoped-rbac's
`Policy.explain()`: every one, without repeats, because any one of those
grants would have allowed. They are only the requester's own grants (the
policy is the requester's), so no other role's conditions are revealed.

- **A 403** (`permission_denied`) carries them.
- **A workflow refusal** (`WorkflowTransitionError`, "isn't authorized to
  perform this state transition") carries the messages of the
  `scrud_workflow` conditions that refused it.
- **A list's or a create's refusal** carries them.
- **A 401** for an anonymous requester carries them too.
- **A 404 that hides a resource the requester may not read carries none.**
  A reason would confirm that the resource exists.
- **The UI** shows them where it shows a refusal today.
- **Both front ends answer the same** (parity).
- **A refusal with no messages** (conditions without one, or no grant at all)
  answers exactly as today.

### 6. Fail closed

A condition that cannot be decided does not allow. scoped-rbac already
treats an evaluation error as undetermined, and an undetermined decision
denies wherever a decision is final.

## The app's rule, as grants (illustration, not scrud code)

In an organization's context, on the checklist instance type:

- **Participant:** `http.PUT` conditioned on `scrud_workflow` with
  `authorized_transitions: ["__SAME_STATE__", "submit"]` and the `when` above,
  with `"message": "Only the assignee of the checklist's current step can
  change it."`; plus `http.GET`.
- **Assigner:** `__INITIALIZE__` with no `when`; `__SAME_STATE__` with
  `when: "!changed(stored, proposed, ['answers', 'submitted', 'review'])"`.
- **A rule on another method**, for instance "only the assignee may delete
  while filling": `http.DELETE` with the CEL condition
  `"filling" in prior_states && stored.assignees.filling == requester.iri`.

## Non-goals

- A change to scoped-rbac. Everything here uses its existing hooks
  (`cel_resource`, `register_cel_function`, operators, `explain`).
- "What may this requester do now" (S5, #61). `Allow` stays as scoped-rbac
  computes it: conditions on a write read its body, so `Allow` cannot decide
  them.
- Validating conditions when a role is written. Roles are scoped-rbac's
  resources.
- Registered functions for workflow *state* conditions (`workflow.py`'s
  `CEL_ENVIRONMENT` stays `new_environment({})`). That is a separate change if
  flows need it (S4).

## Anti-goals (a failure even if it works)

- **A request body that can set a fact.** `requester`, `stored`,
  `prior_states` and `transition` come from the server, never the body.
- **A condition that cannot be decided but is treated as allowing,** at any
  check that decides.
- **A refusal message that reveals a resource the requester may not read.**
- **Any change in meaning for an existing grant** whose condition reads none
  of the facts. The exception is a content property named like a fact, which
  the system check reports.
- **An operation or front end that evaluates grants without the facts.**
  A condition must mean the same thing everywhere.
- **The requester leaking into what a state means.** States stay
  content-only.

## Constraints

- Domain logic in `scrud_django/core/`. `core/authz.py` holds
  `condition_resource`, `in_context`, `with_context` and the `scrud_workflow`
  operator. The workflow check (`core/workflow.py`: `workflow_check` →
  `authorize` → `allowed`) sets what `when` reads, as `_checking_transition`
  does for the transition.
- Facts are computed lazily or once per request where possible.
  `prior_states` costs a policy evaluation per row in a conditional list, so
  it is computed only for conditions that read it. User IRIs are cached per
  request, as scoped-rbac caches them for `RoleAssignment`.
- CLAUDE.md conventions. Generic suites on both front ends, and parity tests.
  SQLite while working; the PostgreSQL, MySQL and MariaDB suites run through
  the Docker-network runner script before the MR.
- The README documents the facts, `when`, `changed`, messages and the
  reserved names. The release notes record the addition, and the shadowing as
  a change for types that declare a reserved name.

## Left to the builder

- **How the facts reach scoped-rbac.** `ResourceMixin.cel_resource(request)`
  for stored rows. `condition_resource` given the request (and `stored` where
  known) for bodies. And every place scrud gives a condition the content
  itself (`drf.permissions.content_of` and the other `condition_resource`
  call sites). One function should build the fields, so that no path differs.
- **How `when` gets its facts.** One context variable set beside the
  transition, or the transition state widened to carry it. Reset however the
  check ends.
- **A plain CEL condition reading `stored` in an item write's request
  check,** which runs before the lookup (`stored` is `null` there, so
  `stored.x` is undecidable and the request check denies). Proposed: on an
  item route (PUT, PATCH, DELETE), the request check passes an undetermined
  decision, as scoped-rbac does for a list request and for `Allow`, because
  that route's object check (with `stored`), workflow check and post-save
  check follow and each must be `ALLOWED`. The plan confirms the post-save
  check is final for every item write before relying on it; if it is not,
  the alternative is giving the request check `stored`.
- **The shape of messages in the problem body.** For example a `reasons`
  list beside `detail`, and `detail` the single message when there is
  exactly one. It must be the same on both front ends.
- **`changed`'s CEL declaration.** A `null` `stored` needs its own overload
  or `dyn`.
- **How `stored` is presented in a context the write moves the resource out
  of.** It matches what the transition there was computed from.
- **The system check's id,** and the wording of the README and release note.
