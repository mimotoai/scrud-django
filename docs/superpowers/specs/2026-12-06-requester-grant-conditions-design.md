# Grant conditions that read the requester, on every operation — design

Status: draft for the owner's approval, 2026-12-06. Issue: #60 (S2 of the
checklist-app epic #64), with django-scoped-rbac #73 (the app's U2) as its
upstream part. Driven by the scrud-checklists app
(`dcharbon/scrud-checklists`, `docs/superpowers/specs/2026-12-04-checklist-app-design.md`,
§6.5 "Only the assignee acts").

## Intent

Grants, given through role assignments in a context, authorize every
operation. A grant's condition should be able to read **who is asking** and
**what the operation does**, for example "only the assignee of a state the
stored instance is in may change its answers" or "only the owner may delete
it". This must work for **any operation** **(owner)**:

- a read, a list, a create, an update, a PATCH, a delete;
- an app's own routes;
- scoped-rbac's own routes (roles and role assignments).

A refused requester is told why, with the `message` of the condition that
refused them **(owner)**.

The owner's model, which this design keeps **(owner)**:

- **A workflow policy** matches states as patterns on content and connects
  them with transitions. Nothing in a policy reads the requester.
- **Grants authorize.** A grant can limit its holder to some transitions
  (`scrud_workflow`) and narrow further by conditions such as
  `assignee == current user`.
- **A grant only ever authorizes *valid* operations.** The JSON Schema, the
  policy's states, transitions and `restrict_update` apply on top of every
  grant.
- **Every operation is governed** except a superuser's, as today.
- **Resource types such as the checklist's are ordinary scrud types.** Nothing
  in scrud-django knows about checklists.

## Owner decisions

- **Approach A: request facts available to every grant condition, with a
  `when` on `scrud_workflow` that reads the same facts.** Not chosen:
  - **B, one new scrud operator for everything.** Plain CEL conditions would
    still not see the requester.
  - **Earlier framings, set aside:** a stored write-condition resource,
    conditions on `TypeFamily` and `TypeDefinition`, actor conditions in
    `WorkflowPolicy`, and a `when` on `scrud_workflow` alone. They put
    authorization outside grants, put the requester into the workflow, or
    left operations out.
- **The facts reach conditions through a hook upstream in scoped-rbac
  (#73)**, not by scrud wrapping each place it evaluates. Some evaluations
  happen inside scoped-rbac, where scrud cannot reach:
  - the body checks of its ninja building blocks;
  - PATCH, whose condition fields merge the body over the object;
  - the Role and RoleAssignment routes scrud mounts.

  One hook, called wherever scoped-rbac evaluates a condition, covers them
  all. With its default, `requester`, it settles U2 generally. scrud
  plugs its own facts into it.
- **Every operation; refusals carry their messages; no dependency on type
  families** (grants on a family are U1, scoped-rbac #72).

## Part 1, upstream: scoped-rbac #73 (what scrud needs)

scoped-rbac gets its own short design in its repository when this work
starts. This is the contract scrud plans against.

- **A request-fields hook,** a setting (name to that design, for example
  `SCOPED_RBAC["CONDITION_FIELDS"]`). It is a callable given the request, the
  resource as the condition would read it, the permission and the context
  being evaluated. It returns a mapping of extra fields.
- **It is called for every condition evaluation that has a request:**
  - request checks, each value of a list `rbac_context` included;
  - object checks and conditional list rows;
  - the PATCH destination check, and post-save rechecks;
  - its ninja building blocks, `crud_router`, DRF's `IsAuthorized`, and its
    Role and RoleAssignment routes;
  - `explain()`.
- **The hook's fields win over the resource's fields and over a body.** A
  body cannot set them.
- **The default hook gives `requester`:** `{"iri": user_iri(request, user)}`,
  or `null` for an anonymous request, cached per request as
  `RoleAssignment.cel_resource` caches IRIs. An app's hook can call the
  default and extend its result.
- **A refusal carries the `message` of each unmet condition** that was
  evaluated for the refused permission, for example as `reasons` on
  `AccessDenied`. scoped-rbac's own error answers include them; a hiding
  `ObjectNotFound` does not.
- **Release:** shadowing a content field named `requester` changes the
  meaning of an existing condition that read one, so the MR bumps the minor
  version before merging, per scoped-rbac's release rule (a merge to
  `master` publishes). scrud-django then raises its lower bound.

## Part 2: scrud-django #60

### 1. The facts

Through the upstream hook, scrud supplies these to every condition, beside
the content's own top-level fields, which conditions read as today:

| Variable | Value |
|---|---|
| `requester` | scoped-rbac's default (above). |
| `action` | The permission's action IRI (`http.GET`, `http.PUT`, ...). |
| `stored` | The content **before** the operation, as it is in the context being evaluated. `null` for a create, a move into the context, a list's request check, or a check made before the resource is looked up. |
| `proposed` | What the operation writes, as it is in the context being evaluated. `null` for a read, a list, a delete. |
| `prior_states` | The names of the states `stored` is in under the context's workflow policy: a list, `[]` with no `stored` or no policy. A list so that conditions keep working when overlapping states land (#40, S6). |
| `transition` | The transition the workflow check is authorizing. `null` outside it. |

- **The facts describe the operation, not the check** (builder check; my
  call). In every check of one write, the post-save check included, `stored`
  is the content before the write and `proposed` what it writes. So
  `stored.owner == requester.iri` on `http.PUT` lets an owner hand the
  resource over. The pre-write snapshot already exists:
  `WorkflowDecision.prior`.
- **They work for an app's own models too.** scrud's hook reads what scrud's
  checks recorded on the request. `ModelWorkflow` records the same, and a
  model checked by scoped-rbac's blocks alone gets `requester` and `action`
  from the hook, with `stored` and `proposed` wherever the block supplies
  them.
- **Reserved names.** These names are reserved, and the facts win over
  content fields with the same names.
  - A type declared in code whose JSON Schema declares a top-level property
    with a reserved name gets a system-check Warning.
  - A `TypeDefinition` whose schema does so is refused, 400 (my call:
    `TypeDefinition` is new in 0.19.0, and a type defined at runtime would
    otherwise shadow a field with no warning).

### 2. `scrud_workflow` takes a `when`

A grant has one condition, and scoped-rbac's grammar has no AND. So "these
transitions, and only for the assignee" lives in one condition:

```json
{"operator": "scrud_workflow",
 "authorized_transitions": ["__SAME_STATE__", "submit"],
 "when": "prior_states.exists(s, s in stored.assignees && stored.assignees[s] == requester.iri)"}
```

- With `when`, a listed transition is allowed only when `when` is `true`.
  Without it, the grant means what it means today.
- `when` reads the facts and the body's top-level fields, as a CEL condition
  would. It is compiled in scoped-rbac's configured environment.
- It is evaluated in the workflow check, where every fact is known. In the
  write's other checks the operator allows as today, because the workflow
  check follows and decides.
- A `when` that is not a string, or does not compile, makes the condition
  invalid. It denies everywhere and is logged at ERROR once per value, as a
  malformed `authorized_transitions` is.

### 3. CEL functions

scrud registers its built-in functions with scoped-rbac
(`conf.register_cel_function`) when the app is ready, as it registers the
`scrud_workflow` operator, so plain CEL grant conditions and `when` share
them. The first is `changed(stored, proposed, keys)`: true when any key in
the list `keys` differs between the two mappings. A key present on one side
only counts as changed. When `stored` is `null`, every key present in
`proposed` counts.

### 4. Messages on refusal

scrud passes scoped-rbac's reasons through, and adds its own for the
workflow:

- **A 403, 401 and a refused list or create** carry the messages.
- **A workflow refusal** (`WorkflowTransitionError`, "isn't authorized to
  perform this state transition") carries the messages of the
  `scrud_workflow` conditions that refused it.
- **A hiding refusal carries none** (builder check; my call):
  - the 404 for a resource the requester may not read;
  - `HiddenWorkflowTransitionError`.

  A reason would reveal content the requester may not read.
- **The UI** shows the messages where it shows a refusal today.
- **Both front ends answer the same** (parity).
- **A refusal with no messages** answers exactly as today.

The messages come only from the requester's own grants, because the policy
evaluated is theirs.

### 5. Fail closed

A condition that cannot be decided does not allow. scoped-rbac treats an
evaluation error as undetermined, and an undetermined decision denies
wherever a decision is final.

## The app's rule, as grants (illustration, not scrud code)

In an organization's context, on the checklist instance type:

- **Participant:** `http.PUT` conditioned on `scrud_workflow` with
  `authorized_transitions: ["__SAME_STATE__", "submit"]` and the `when` above,
  `"message": "Only the assignee of the checklist's current step can change
  it."`; plus `http.GET`.
- **Assigner:** `__INITIALIZE__` with no `when`; `__SAME_STATE__` with
  `when: "!changed(stored, proposed, ['answers', 'submitted', 'review'])"`.
- **A rule on another method**, for instance "only the assignee may delete
  while filling": `http.DELETE` with the CEL condition
  `"filling" in prior_states && stored.assignees.filling == requester.iri`.

## Non-goals

- "What may this requester do now" (S5, #61). `Allow` stays as scoped-rbac
  computes it.
- Validating conditions when a role is written.
- Registered functions for workflow *state* conditions (`workflow.py`'s
  `CEL_ENVIRONMENT` stays `new_environment({})`). That is a separate change if
  flows need it (S4).

## Anti-goals (a failure even if it works)

- **A request body that can set a fact.**
- **A condition that cannot be decided but is treated as allowing,** at any
  check that decides.
- **A refusal message that reveals what the requester may not read.**
- **Any change in meaning for an existing grant** whose condition reads none
  of the facts. The exception is a content field named like a fact, which
  the system check reports and `TypeDefinition` refuses.
- **An operation, route or front end that evaluates grants without the
  facts.**
- **The requester leaking into what a state means.** States stay
  content-only.

## Constraints

- **Order of work:** scoped-rbac #73 is designed, merged and released first,
  through its own MR and release, with the owner's go-ahead at each step.
  scrud's work can start against a local editable install or a git branch of
  scoped-rbac, but merges only once the release is on PyPI.
- **Domain logic in `scrud_django/core/`.** The workflow check
  (`core/workflow.py`: `workflow_check` → `authorize` → `allowed`) records
  what `when` and the hook read, as `_checking_transition` does for the
  transition.
- **Cost:** `prior_states` costs a policy evaluation per row in a conditional
  list, so it is computed only for conditions that read it.
- **Tests and checks:** CLAUDE.md conventions, generic suites on both front
  ends, and parity tests. SQLite while working; the PostgreSQL, MySQL and
  MariaDB suites run through the Docker-network runner script before the MR.
- **Docs:** the README documents the facts, `when`, `changed`, messages and
  the reserved names. The release notes record the addition, and the
  shadowing as a change.

## Left to the builder

- **How scrud's hook learns the operation's facts:** a request attribute or a
  context variable that the checks set, reset however the check ends.
- **A plain CEL condition reading `stored` in an item write's request
  check,** which runs before the lookup (`stored` is `null` there, so the
  condition is undecidable and the request check denies). Proposed: on an item
  route (PUT, PATCH, DELETE), the request check passes an undetermined
  decision, as scoped-rbac does for a list request and for `Allow`, because the
  object check (with `stored`), the workflow check and the post-save check
  follow, and each must be `ALLOWED`. With the facts describing the operation,
  the post-save check decides `stored.x`. The plan confirms that check is
  final for every item write; if it is not, the alternative is giving the
  request check `stored`.
- **The shape of messages in scrud's problem body,** the same on both front
  ends.
- **`changed`'s CEL declaration.** A `null` `stored` needs its own overload
  or `dyn`.
- **How `stored` is presented in a context the write moves the resource out
  of.** It matches what the transition there was computed from.
- **The system check's id,** and the wording of the README and release note.
