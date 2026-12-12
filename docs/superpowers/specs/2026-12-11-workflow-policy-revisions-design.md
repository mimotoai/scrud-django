# Workflow policies with names, revisions and explicit adoption — design

Status: draft for the owner's approval, 2026-12-11. Issue: #62 (S4 of the
checklist-app epic #64), narrowed with the owner (below). Written against
`develop` at 1a0cb7d (0.21.0). Driven by the scrud-checklists app
(`dcharbon/scrud-checklists`, `docs/superpowers/specs/2026-12-04-checklist-app-design.md`,
§6.4: "Changing a flow does not silently change checklists in progress").

## Intent

Today an edit to a stored `WorkflowPolicy` takes effect immediately, for every
resource of its type in its context. An edit that drops or narrows a state
strands the content that was in it: such content can no longer be updated
until the policy changes again (`workflow.py:221-225` says so), and every
`scrud_workflow` grant in the context changes meaning at once (grants name
transitions, looked up in whichever policy applies).

The owner wants changing a workflow to be deliberate and safe: a policy has a
name and revisions; a new revision is drafted without affecting anything; it
takes effect only through an explicit step, an ordinary resource write; and
that step is refused, listing the instances, if any existing instance would
not be in a state under the new revision. Drafting and adopting are separate
acts that grants can give to different people **(owner)**.

### The owner's model of a policy (constraints on every choice below)

- A workflow policy is **access control**: within a scoped-rbac context it
  decides which transitions a credential may make on the resource being
  changed. Choosing a flow is the context's business **(owner)**.
- **Types and resources never name their workflow.** Nothing is added to
  `TypeDefinition` or to instance content **(owner)**.
- The binding stays as it is: a stored policy's `resource_type` names the one
  type it applies to in its `rbac_context`; at most one stored policy per type
  per context (until #40) **(owner: "leave it as is")**.
- A grant only authorizes valid operations: the policy's states, transitions
  and `restrict_update` apply whatever the writer's grants (#60's model).
- Overlapping states are a feature (#40); nothing here may foreclose several
  named policies per type and context later.
- Superusers bypass workflow authorization (#31).
- Configuration through the resource API is first class: everything here is
  done by writing resources.

## Scope (owner, 2026-12-11)

In:

1. A `WorkflowPolicy` gets a **name**.
2. **Revisions**: the policy's states, transitions and `restrict_update` live
   in immutable revisions, each its own resource.
3. **Explicit adoption**: a revision takes effect only by a PUT of the policy
   naming it, refused unless every existing instance of the policy's type in
   its context is in exactly one state of that revision; the refusal lists the
   instances that are not.
4. The write check, `may_act`, `actionable` and my-work all answer by the
   adopted revision.
5. **Authorization**: drafting and adopting are separable by ordinary grants.
6. **Migration**: a policy stored today works exactly as before, edits
   included.

Out (deferred to a follow-up issue, to be opened): one policy applying to
several types or to a type family ("one flow, many types, no copies" in
#62's text). The owner set this aside; neither "the policy names a family"
nor "the policy lists types" is chosen. #40 (several policies per type and
context) stays its own issue.

## Goals

1. A revision can be drafted (POSTed) at any time without changing any
   write's outcome.
2. Adopting a revision is one PUT of the policy; from its commit on, every
   write, `may_act` / `actionable` answer and my-work listing for the type in
   that context uses that revision, and nothing reads an unadopted one.
3. An adoption that would strand an instance is refused (409) with the
   instances named, and changes nothing.
4. Drafting and adopting are authorized by grants on two different types, so
   a role can hold one without the other with no conditions needed; a
   `WorkflowPolicy` governing `WorkflowPolicy` (or the revision type) works as
   for any type.
5. Every stored policy, settings default, test and README example that works
   today works unchanged.

## Non-goals

- Several types or a family per policy (deferred, above).
- Several policies per type and context (#40).
- Diffing revisions, or migrating instances between revisions (mappings).
  Adoption refuses; it never rewrites content.
- Revisions of settings defaults (`DEFAULT_WORKFLOW_POLICIES`): they stay code.
- Changing how a legacy (unrevisioned) policy behaves.

## Anti-goals (failure even if it works)

- A write, `may_act` or my-work answer computed under a revision other than
  the adopted one, or two of them disagreeing.
- An adoption that commits while an instance it checked is outside every state
  of the adopted revision (see Risks for the race and its mitigation).
- A revision that changes after it is written.
- A way to change what is in effect for a revisioned policy that skips the
  stranded-instance check.
- Anything on a type or a resource that names its workflow.

## Approaches considered

- **A. Revisions inside the policy** (`revisions: [...]`, `adopted: N` in one
  resource). Smallest change: one row, one query, one lock. Drafting and
  adopting are both PUTs of the same resource, separable only by #60
  conditions (`changed(stored, proposed, ['adopted'])`) or a policy over
  `WorkflowPolicy`; a grant without them gives both. Not chosen.
- **B. Revisions as their own resources (chosen by the owner).** A new
  built-in type `WorkflowPolicyRevision`, immutable; the policy names the
  adopted one; adopting is a PUT of the policy. Plain per-type grants separate
  the two acts. Costs a new type and its delete and context rules; the owner
  then chose to serve it as a plain built-in with no endpoint of its own.
- **C. `TypeDefinition`-style** (top-level states are the draft; the adopted
  revision read back from django-reversion history). Rejected: enforcement
  would depend on prunable audit history, and the policy one reads would not
  be the one in effect.

## Design

### 1. Two forms of `WorkflowPolicy`

**Legacy form** (unchanged): top-level `initial_states`, `states`,
`transitions`, optional `restrict_update`. Edits take effect immediately, as
today. `name` is allowed and optional.

**Revisioned form** (new): no top-level state fields, and at least one of
`name`, `adopted` and `last_revision`. Content with neither form's fields
(`{}` past the API, or content that is not an object) stays legacy: an
empty policy refusing every write it governs, as before (final review of
#62, so that every stored policy works unchanged, Goal 5).

```json
{
  "rbac_context": "acme",
  "resource_type": "https://checklists.example/types/acme/mr-checklist",
  "name": "review-approve",
  "adopted": 2
}
```

- `name`: required in the revisioned form; a non-empty string. It identifies
  the policy to people and is the obvious region key for #40. No uniqueness
  rule beyond today's one-policy-per-type-per-context (which already makes it
  unique there). *(my call)*
- `adopted`: the number of the revision in effect, or `null`/absent for none.
  A revisioned policy with nothing adopted is **not in effect**: the type in
  that context falls back to its settings default, as with no stored policy.
  It still counts for the one-per-type-per-context rule. *(my call: this is
  what lets a policy exist before its first revision, since a revision points
  at its policy.)*
- A body with both top-level state fields and `adopted` is refused (400,
  `workflow-policy-invalid`). The schema (`WorkflowPolicy-schema.json`)
  describes both forms; `resource_type` stays required in both.
- In the revisioned form `resource_type` and `rbac_context` are fixed once
  created (400 on a change): changing either would apply the adopted revision
  to other instances unchecked, and would detach the revisions' contexts.
  *(my call)*
- **Converting** a legacy policy: POST its revisions (they may point at a
  legacy policy), then PUT the policy in the revisioned form with `adopted`
  set. That PUT is an adoption and gets the check (section 3).
  A revisioned policy cannot be PUT back into the legacy form (400): a
  revisioned policy changes what is in effect only through adoption.
  *(my call)*

### 2. `WorkflowPolicyRevision`, a built-in type

IRI `http://api.openteams.com/json-ld/WorkflowPolicyRevision`, slug
`workflow-policy-revisions`, its own JSON Schema and JSON-LD context beside
`WorkflowPolicy`'s. It is a **plain built-in type, like `WorkflowPolicy`**
**(owner, 2026-12-11)**: one more entry in `registration._BUILT_INS`, served
by the ordinary built-in routes on ninja and DRF with no endpoint of its own
and no write hooks. Its rules live in the core beside `WorkflowPolicy`'s:
validation in `core.writes.validate_write` (beside `validate_policy_write`),
the delete refusal in `core.writes.destroy`, and the locked re-check in
`core.writes.serialized_policy_save`.

```json
{
  "rbac_context": "acme",
  "policy": "<the policy's key>",
  "revision": 2,
  "initial_states": {"filling": "!submitted"},
  "states": {"awaiting_approval": "submitted && !has(review.decision)", "...": "..."},
  "transitions": {"submit": {"from": "filling", "to": "awaiting_approval"}},
  "restrict_update": ["approved"]
}
```

- **Immutable**: the item route serves PUT like any built-in's, and the
  core refuses every PUT of a revision (400, `workflow-policy-invalid`,
  "a WorkflowPolicyRevision cannot be changed; draft a new revision").
  *(owner: no special endpoint, so 400 rather than 405)*
- **POST** (in the write's transaction, under `lock_workflow_policy_type`, so
  numbering and adoption are serialized with policy writes):
  - `policy` must name a stored `WorkflowPolicy` (legacy or revisioned); 400
    otherwise. It is the policy's key, the last segment of its detail URL; the
    builder may also render a link.
  - `rbac_context` must equal the policy's (absent means the default context
    `""`); 400 otherwise. The request check then asks grants in the policy's
    context.
  - The state fields pass `WorkflowPolicy`'s construction checks (states,
    conditions compile, transitions name defined states, one transition per
    state pair, reserved names, `restrict_update`), 400
    `workflow-policy-invalid` with the reason, exactly as a legacy policy's
    write is checked today.
  - The policy is revisioned or has all of `initial_states`, `states` and
    `transitions`: one stored past the API in neither form takes no draft
    (400 `workflow-policy-invalid` naming the missing fields; PUT it, in
    either form, first), checked again under the lock. Recording its
    `last_revision` would make one with no state fields revisioned, adopting
    nothing. *(owner, post-review of !52.)*
  - `revision` is **sent by the client** and must be the policy's next
    number, its `last_revision + 1` (absent `last_revision` counts as 0), so
    the first is 1; anything else, or none, is refused (400 naming the
    expected number). *(owner: a built-in has no hook to fill it in.)* The
    policy's `last_revision` is a server-owned integer: the revision POST
    sets it, on the policy row, in the same locked save, and a policy PUT
    must echo the stored value: omitting it (when one is stored) or changing
    it is refused (400 naming it), since validation never rewrites a body. So **a number is never reused**, even after a delete, and of two
    drafts racing for one number the second is refused under the lock, as
    optimistic concurrency would.
  - Drafting has no effect on any write.
- **DELETE**: refused (409, `workflow-policy-revision-in-use`) while the
  policy adopts it; otherwise allowed. *(my call: drafts made in error can be
  removed; history of adopted revisions survives because the adopted one
  cannot be deleted, and earlier adopted ones are recoverable from
  django-reversion like any resource.)*
- A revision is an ordinary resource otherwise: grants on the revision type in
  its context, conditional requests, search, outbox, reversion history.

**Deleting a policy** that has revisions is refused (409,
`workflow-policy-in-use`, naming how many). To remove a revisioned policy:
PUT `adopted: null` (checked against the default, section 3), delete its
revisions, then delete it. *(my call: no cross-type cascade that would bypass
the revision type's grants.)*

### 3. Adoption and the stranded-instance check

An **adoption** is any write of a revisioned policy that changes what is in
effect for its type in its context. It is always a PUT: a revision points
at a stored policy, so no revision can exist for a policy being created,
and a POST of a revisioned policy with a non-null `adopted` is refused
(400). The adoptions:

- a PUT that changes `adopted` (to another revision, earlier or later; or to
  `null`, which puts the settings default, if any, in effect);
- the converting PUT of section 1.

`adopted` must name a stored revision whose `policy` is this policy (400
otherwise). Then, in the write's transaction, the **check**: every instance
governed by `resource_type` in the policy's `rbac_context` must be in
**exactly one** state, initial or not, of the policy that would be in effect
(the adopted revision; for `null`, the settings default, and no check when
there is none). Content in no state, or in several, is stranded: in several,
its next update would be refused as ambiguous
(`WorkflowAmbiguousStateError`).

The instances checked **(owner: own models included)**:

- **Resources** of `resource_type` whose contexts include the policy's
  `rbac_context`: selected by their `ResourceContext` rows, then compared
  again in Python (`rbac_contexts_of`), as `stored_policies_in` does. The
  content checked is the stored content.
- **An app's own models** governed under the IRI
  (`core.transitions.govern(model, iri, state_of=..., contexts_for=...)`;
  README ~752): every row of each such model whose `contexts_for` includes
  the policy's context, the content checked being its `state_of`, as the
  workflow check reads it (for a model governed by API versions, the
  governing registration, `core.transitions.governing`, as E017 assumes).
  Own models have no context index, so this is a scan of each governed
  model's table. A row whose `state_of` or `contexts_for` raises is
  stranded (it could not be written either), named with its error's class.
  A row in no context (`contexts_for` empty) is under the settings default
  only and is not checked.

Refusal: **409**, `type`
`https://api.openteams.com/http-problem/workflow-policy-revision-stranded`,
title "Workflow revision would strand resources", a new `ScrudException`
beside `TypeFamilyInUseError` in `exceptions.py`:

```json
{
  "type": "https://api.openteams.com/http-problem/workflow-policy-revision-stranded",
  "title": "Workflow revision would strand resources",
  "status": 409,
  "detail": "Revision 3 of workflow policy 'review-approve' leaves 2 resources of https://checklists.example/types/acme/mr-checklist in context 'acme' in no state or in several: 41, 57.",
  "revision": 3,
  "count": 2,
  "stranded": [
    {"key": "41", "href": "https://…/acme-mr-checklist/41/", "states": []},
    {"key": "57", "href": "https://…/acme-mr-checklist/57/", "states": ["approved", "rejected"]}
  ]
}
```

- `stranded` lists each instance by key and link, with the states of the
  revision it meets (`[]` for none), up to a cap (proposed 100); `count` is
  the total. An own-model row is named by its model (`app_label.Model`) and
  primary key, with `href` `null` (the core cannot reverse an app's
  hand-written routes). *(my call: the issue asks for the instances to be listed;
  adoption is administrative, so, as with a `TypeDefinition`'s schema check
  (README ~927), it names instances whatever the adopter may read. The
  README says so.)*
- The check applies to superusers too: it is an integrity check like a
  `TypeDefinition`'s schema check, not workflow authorization, which is what
  #31 bypasses. *(my call)*
- A write of a revisioned policy that leaves `adopted` unchanged (renaming
  it) runs no check.
- Legacy-form writes run no check (unchanged behaviour).

### 4. The lookup: one place, every answer

`workflow_policies_for(resource_type, contexts)` (`workflow.py:693`) stays the
single lookup the write check, `core.decisions`, `core.moves` (`may_act`,
`may_act_on`, `actionable`) and `core.my_work` use. It changes as follows:

- A stored legacy policy: as today.
- A stored revisioned policy with `adopted` set: the `WorkflowPolicy` compiled
  from the adopted revision's state fields, with `resource` the **policy**
  resource (so the one-per-context rule, links and `rbac_context` reading are
  unchanged) and the revision known to it (for references, below).
- A stored revisioned policy with nothing adopted: the settings default, as
  if none were stored.

The adopted revision is read in the same query as the policies, or one more
query per lookup (the builder decides; the write path reads policies on every
write today, uncached). `STORED_POLICY_CACHE` keys a revisioned policy's
compiled form by the revision resource (pk, ETag, `modified_at`) as well as
the policy's, so adopting another revision compiles that one.

Because everything answers through this lookup, `may_act`, `actionable` and
my-work give the same answers as the write with no change of their own; tests
prove it (Testing).

**References.** `StoredPolicyReference` (what errors and
`ContextDecision.policy` name) gains the adopted revision: its URL stays the
policy's, it adds `revision` (the number), and it compares and hashes by the
policy's pk and ETag (adoption changes the ETag) as today. A workflow error
from a revisioned policy says which revision refused it. `__OVERRIDE__`,
`leaving`, decisions and actions are otherwise unchanged.

**Hidden errors.** Today a workflow error's policy and state names are
hidden unless the writer may GET the policy (`core/workflow.py`,
`errors_hidden_unless_readable`). For a revisioned policy the states live in
the revision, so they are shown only when the writer may GET **both** the
policy and its adopted revision; otherwise the error is hidden as today.
This holds for writes and for `may_act` alike, on ninja and DRF. *(my call:
neither type's grants leak the other's content.)*

### 5. Authorization

Unchanged mechanism, two types **(owner: separable)**:

| Act | Grant (in the policy's `rbac_context`) |
|---|---|
| Create a policy (legacy or revisioned) | `http.POST` on `WorkflowPolicy` |
| Draft a revision | `http.POST` on `WorkflowPolicyRevision` |
| Adopt (or un-adopt) a revision, convert a policy | `http.PUT` on `WorkflowPolicy` |
| Remove a draft | `http.DELETE` on `WorkflowPolicyRevision` |
| Delete a policy | `http.DELETE` on `WorkflowPolicy` |

- A Definer role in the checklist app holds the revision grants; an
  organization admin holds `http.PUT` on `WorkflowPolicy`.
- Finer rules use what exists **(owner: "workflow policy for editing workflow
  policies should support what is supported")**: #60 conditions on these
  grants, and a `WorkflowPolicy` whose `resource_type` is `WorkflowPolicy` (or
  `WorkflowPolicyRevision`), with `scrud_workflow` grants on its transitions.
  The design adds nothing that stops either; a test pins a policy governing
  `WorkflowPolicy` writes.
- No right on the governed type is required to adopt, as none is to write a
  policy today. *(my call; see "Calls to check")* Both grants stay
  administrative: the README's warning (~2708) is extended to name the
  revision type and adoption.
- **Grants that name dropped or renamed transitions.** Adopting a revision
  re-points every `scrud_workflow` grant in the context, as editing a legacy
  policy does today; a grant naming a transition the revision lacks then
  allows nothing. Adoption does not scan scoped-rbac's roles for such grants:
  adopting is the deliberate act, and the README says what it does to
  grants. *(my call; a grant scan or warning is a possible follow-up.)*
  Likewise `SCRUD_WORKFLOW_ACTIONS` keyed by a transition name a revision
  renames stop firing for it; the README notes it.

### 6. Migration and compatibility

- No data migration. Stored policies are legacy-form and behave exactly as
  today, edits included. No model change is expected (both types store
  content in `Resource`); if the builder finds one is needed, it ships with
  its migration.
- System checks: `scrud_django.E005` (a stored policy that does not compile)
  covers stored revisions too, naming the revision; E002/E003/W001 apply to
  both policy forms unchanged; a revisioned policy whose `adopted` names no
  revision of its own (stored past the API) is a new Error naming it, and
  the lookup treats it as `ImproperlyConfigured` for that type and context
  (writes fail closed there, as a duplicate policy does today). `W005`
  (undeclared properties) stays defaults-only.
- `lock_workflow_policy_type` is taken by revision writes too (registration's
  `lock_if_workflow_policy` and `type_locked` learn the revision type), so a
  revision POST, an adoption and a policy delete run one at a time.

### 7. Documentation

README "Workflow policies": the two forms, revisions, adoption and its
refusal, the grant table, converting a legacy policy, and the extended
administrative warning. CLAUDE.md's architecture paragraph on workflow gains
one sentence on revisions. The follow-up issue for multi-type and family
policies is opened and linked from the README's "not yet" notes.

## Testing expectations

- On SQLite, PostgreSQL, MySQL and MariaDB; ninja and DRF (parity cases in
  `tests/test_front_end_parity.py` and `tests/test_core_parity.py`).
- Drafting a revision changes no write's outcome (a write before and after the
  POST is decided the same).
- Adoption: in effect from commit, for the write check, `may_act`,
  `actionable` and my-work alike (one test asks all four about the same
  resource before and after adopting a revision that renames a transition and
  removes another).
- Own models: the stranded check covers a governed model's rows (using
  `tests/own_models.py`), names them by model and key, treats a raising
  `state_of` as stranded, and skips rows in another context.
- Hidden errors: a writer who may GET the policy but not the adopted revision
  sees the error hidden.
- Refusals: each 400 in sections 1–2; a PUT of a revision (400); a draft
  whose `revision` is not the next number (400, naming it); deleting an
  adopted revision and a policy with revisions (409); the stranded refusal
  with instances in no state and in several, its `count`, the cap, and
  that nothing changed; un-adopting to a default that would strand, and to
  no default (no check); a superuser's adoption still refused.
- Revision numbers are never reused after a delete.
- Grants: a role with only revision grants cannot adopt; a role with only
  `http.PUT` on `WorkflowPolicy` cannot draft; a `WorkflowPolicy` governing
  `WorkflowPolicy` refuses an adoption its grants do not authorize.
- Legacy policies: every existing workflow test passes unchanged, with no
  edits to its assertions.
- Errors from a revisioned policy name the revision; `ContextDecision.policy`
  carries it to actions.
- Concurrency (PostgreSQL and MySQL): an adoption and a revision POST of one
  policy serialize; see Risks for instance writes.

## Risks

- **Instance writes racing an adoption.** Ordinary writes take no type lock,
  so an instance update under the old revision could commit into a state the
  new revision lacks after the check read it. Mitigation in v1: the check
  reads the instances `select_for_update` (an update locks its row first, so
  it waits and then is decided under the new revision). A concurrent
  **create** of a new instance is not blocked by row locks; the builder either
  takes the governed type's row lock in the adoption (as `type_locked` does
  for conditional creates; creates' foreign key checks then wait) or records
  the gap in `docs/follow-ups.md` with the test that would expose it, as
  `family-write-races` does.
- **The scan is O(instances of the type in the context)**, with CEL per
  instance, as the `TypeDefinition` schema check is; for own models, O(rows
  of each governed model), with no context index. S8's generated tables
  would make the resource side a query.
- **Own-model rows racing an adoption**: the check locks the governed rows it
  reads (`select_for_update`), as for resources; the same create gap applies
  and is handled the same way.
- **Two forms of one type** add a branch to every place that reads policy
  content (`workflow_policies_for`, the system checks, `condition_text`,
  W005). Mitigation: one helper that yields a policy's in-effect state fields,
  used everywhere.

## Left to the builder

- The JSON Schemas and JSON-LD contexts of `WorkflowPolicyRevision` and the
  two-form `WorkflowPolicy`.
- Whether the lookup reads the adopted revision by join or by a second query.
- Where the code lives (`core`, per CLAUDE.md, beside `WorkflowPolicy`'s
  rules).
- The cap on `stranded` (proposed 100) and the error class names.
- Task order, provided the lookup change (section 4) lands with adoption, not
  after.

## Calls to check

The owner decided scope, the binding, separability, approach B, and that the
stranded check covers own models. These are my calls inside them, flagged for
review:

1. A revisioned policy with nothing adopted is not in effect (default
   applies).
2. `resource_type` and `rbac_context` are fixed for revisioned policies, and
   there is no way back to the legacy form.
3. Un-adopting is checked against the settings default.
4. The stranded check applies to superusers.
5. The refusal lists instances whatever the adopter may read, up to a cap.
6. Draft revisions can be deleted; adopted ones cannot; a policy with
   revisions cannot be deleted.
7. Adopting needs no right on the governed type.
8. Adoption does not scan grants naming dropped or renamed transitions; the
   README warns instead.
9. A revisioned policy's workflow errors show states only to a writer who may
   read both the policy and the adopted revision.
