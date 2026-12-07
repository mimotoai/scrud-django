# Requester-aware conditions on `scrud_workflow` grants — design

Status: draft for the owner's approval, 2026-12-06. Issue: #60 (S2 of the
checklist-app epic #64). Driven by the scrud-checklists app
(`dcharbon/scrud-checklists`, `docs/superpowers/specs/2026-12-04-checklist-app-design.md`,
§6.5 "Only the assignee acts").

## Intent

A grant, given through a role assignment in a context, authorizes a write. A
grant conditioned on `scrud_workflow` already limits a role to the transitions it
lists. The owner wants a grant to be able to **limit those transitions further by
who is asking and what the write does**, for example "only when the requester is
the assignee of a state the stored instance is in" **(owner)**.

The workflow policy is unchanged in role **(owner)**: states are patterns matched
on content, and transitions connect them. Nothing in a policy reads the
requester. Authorization lives in grants. Resource types such as the checklist's
instances and definitions are ordinary scrud types, and nothing in scrud-django
knows about checklists.

A grant only ever authorizes *valid* writes **(owner)**. The JSON Schema, the
policy's states, transitions and `restrict_update` apply on top of every grant.
The new condition is one more way a grant narrows what its holder may do.
Superusers are not limited by grants, as today.

## Owner decisions

- **Approach 1: an optional CEL `when` on the `scrud_workflow` operator's
  configuration.** The grant allows a listed transition only when `when` holds.
  Not chosen:
  - **Requester-reading CEL in scoped-rbac grants in general (U2, upstream).**
    A scoped-rbac condition cannot name the stored state or the transition, and
    sees the body in one check and the stored content in another, never both,
    so it cannot say "the assignee of the state the instance is in".
  - **Earlier framings, set aside:** a separate stored write-condition
    resource, a field on `TypeFamily` and `TypeDefinition`, and actor conditions
    inside `WorkflowPolicy`. These put authorization outside grants, or put the
    requester into the workflow.
- **No dependency on type families.** A grant names a type IRI, as today. Grants
  on a whole family are U1, upstream. Shared flows for a family are S4 (#62).

## Goals

- A `scrud_workflow` condition accepts an optional `"when"`: a CEL expression
  (a string). With it, the grant allows a transition that is in
  `authorized_transitions` only when `when` evaluates to `true`. Without it,
  the grant means what it means today.
- `when` reads these variables, for the context being checked:
  - `stored`: the stored content, or `null` for a create or a move into the
    context (no prior state there).
  - `proposed`: the body the workflow check reads, after `prepare_write`.
  - `requester`: `{"iri": <the user's IRI>}` from scoped-rbac's
    `SCOPED_RBAC["USER_IRI"]` hook (`scoped_rbac.iris.user_iri`), or `null` for
    an unauthenticated request.
  - `context`: the `rbac_context` being checked.
  - `transition`: the transition's name, the same as `current_transition()`.
  - `prior_states`: a list of the state names the stored content is in under
    the context's policy, `[]` when there is no stored content there. Today
    that is zero or one state. It is a list so that conditions keep working
    when overlapping states land (#40, S6).
  - `proposed_state`: the state the proposed content is in.
- Anything else fails closed:
  - A `when` that evaluates to anything but `true` refuses the transition for
    that grant. That includes an evaluation error such as a missing property,
    or a result that is not a boolean.
  - A `when` that is not a string, or does not compile, makes the condition
    invalid. It denies everywhere and is logged at ERROR once per value, as a
    malformed `authorized_transitions` is today (`_report_malformed`).
- The CEL environment for `when` holds the functions configured in
  `SCOPED_RBAC["CEL_FUNCTIONS"]` plus scrud's built-in functions. The first
  built-in is `changed(stored, proposed, keys)`: true when any key in the list
  `keys` differs between the two mappings. A key present on one side and absent
  on the other counts as changed. `stored` may be `null`, in which case every
  key present in `proposed` counts as changed.
- It works wherever the workflow check runs: ninja, DRF (`WorkflowValidator`),
  the UI, and an app's own models (`ModelWorkflow`, `govern`). Every one of
  them asks the core's `workflow_check`.
- The README's `scrud_workflow` section documents `when`, its variables and
  `changed`, with the checklist-style example below. The release notes record
  the addition.

## The app's rule, as grants (illustration, not scrud code)

Grants in an organization's context, on the checklist instance type:

```json
{"http.PUT": [{"<instance type IRI>": {"condition": {
   "operator": "scrud_workflow",
   "authorized_transitions": ["__SAME_STATE__", "submit"],
   "when": "prior_states.exists(s, s in stored.assignees && stored.assignees[s] == requester.iri)"}}}]}
```

The Assigner role holds two entries: `__INITIALIZE__` with no `when`, and
`__SAME_STATE__` with
`"when": "!changed(stored, proposed, ['answers', 'submitted', 'review'])"`. A
write passes when any grant allows it, so an assignee may fill answers and an
assigner may reassign, and neither may do the other's write. A role whose
transitions need different conditions uses one grant entry per condition, so a
single `when` per condition is enough.

## Non-goals

- Requester-reading conditions for reads, lists, deletes, or writes the workflow
  check does not cover. `scrud_workflow` already allows nothing there, and that
  does not change. Deletes run no workflow check (follow-up
  `delete-no-workflow-check`).
- A change to scoped-rbac. The operator's configuration is already free-form
  (`OperatorConfig: {'operator': ..., additionalProperties...}`).
- "What may this requester do now" (S5, #61). `Allow` and the UI's offered
  actions stay as they are: the covered request and object checks still allow
  a `scrud_workflow` grant, and the workflow check decides.
- Surfacing a grant condition's `message` in the refusal.
- Validating `when` when a role is written. Roles are scoped-rbac's resources,
  and scrud sees the condition only when it evaluates it.
- Registered CEL functions for workflow *state* conditions (`workflow.py`'s
  `CEL_ENVIRONMENT` stays `new_environment({})`). That is a separate change if
  flows need it (the app's "every required item answered" helper, S4).

## Anti-goals (a failure even if it works)

- **A `when` that can allow what the grant without it would not.** `when` only
  narrows the grant.
- **A `when` that cannot be decided but is treated as allowing.**
- **`when` evaluated in the covered request, object or post-save checks,**
  where `stored` and `prior_states` are not the workflow check's. It is
  evaluated only while the workflow check authorizes a transition.
- **Any change in meaning for an existing grant without `when`.**
- **The requester leaking into what a state means.** States stay content-only.

## Constraints

- Domain logic goes in `scrud_django/core/`. `core/authz.py` holds the operator
  (`authorized_transitions`). The workflow check (`core/workflow.py`:
  `workflow_check` → `authorize` → `allowed`) sets what the operator reads
  through a context variable, as `_checking_transition` does for the
  transition today. The front ends need no change.
- An app's own models go through the same core path (`ModelWorkflow`), so
  `when` applies to them with no extra work. Their tests cover it.
- CLAUDE.md conventions. The generic suites run on both front ends
  (`front_end`), and the change has parity coverage. SQLite during the work;
  the PostgreSQL, MySQL and MariaDB suites run through the Docker-network
  runner script before the MR.

## Left to the builder

- How the facts reach the operator: one context variable holding the
  activation, set beside the transition, or the transition state widened to
  carry it. Either way it is reset when the check ends, however it ends.
- Compiling and caching `when` expressions by their text, and how the
  environment combines scoped-rbac's configured functions with scrud's
  built-ins.
- `changed`'s CEL declaration. A `null` `stored` needs its own overload or a
  `dyn` declaration, because scoped-rbac's `function_decl` maps only plain
  Python annotations.
- How `stored` is presented in a context the write moves the resource out of.
  It should match what the transition there was computed from.
- The exact wording of the README example and the release note.
