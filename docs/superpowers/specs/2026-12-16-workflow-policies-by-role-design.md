# Workflow policies associated with types by roles — design

Issue #70 (follow-up to #62, S4 of epic #64). Brainstormed with the owner on
2026-12-16. Marks: **(owner)** is the owner's decision; *(my call)* is the
designer's, open to correction.

## Intent

The checklist app ships flows ("Simple", "Review & approve") that many
checklist types use, and that every organization using the app uses. Today a
`WorkflowPolicy` is bound to one `resource_type` in one `rbac_context`, so the
app would need a copy of each flow per type per organization, and a new
revision would have to be adopted in every copy.

The owner's model removes that binding as the way a flow is chosen:

- **A workflow policy is access control.** It decides which transitions a
  credential may make. Types and resources never name their workflow
  (standing owner rule, #62).
- **A policy names the types it applies to only to declare the domain of
  properties it reads** to determine state: which schemas its state rules can
  interpret **(owner)**.
- **The association of a workflow with a resource type is made in the role
  definition and assignment** **(owner)**: a grant on a type, in the context
  a role is assigned in, names the workflow whose transitions it authorizes.

So one stored flow, identified portably, serves every type in its domain and
every organization whose roles name it; adopting a revision of it changes
them together, under the stranded-instance check.

## Owner decisions (2026-12-16)

1. **Role-associated.** A `scrud_workflow` grant names the policy it draws
   its transitions from.
2. **A plain grant is not restricted by any workflow.** "If the role says you
   are allowed to PUT in that context with no workflow restrictions, then
   you're allowed to PUT." Tooling to find such cases comes later.
3. **Policies are identified by URN**, so role templates are portable across
   deployments: `urn:scrud:workflow:<authority>:<name>`. The app or
   organization picks `<authority>` freely for now; the owner is not sure
   yet, so this rule is **provisional** and may be tightened later.
   A grant may also name a policy by its relative URI.
4. **A grant may name a policy stored in any context** ("keep it flexible").
   One stored flow can serve every organization.
5. **Adoption checks the contexts where a role assignment brings the policy
   in**, for instances of the policy's domain types; writes of roles and
   assignments are not checked against stranded instances (tooling later).
6. **Approach B**: one step gathers the requester's workflow policies; the
   write check, `may_act`, `actionable` and my-work all use it.
7. **The platform is kept apart from the applications it hosts.** A write's
   flows are **the writer's**: the flows its roles name. A superuser is a
   platform admin, **outside** every flow: their writes record no
   grant-named transition and fire no action keyed by one. An
   *application's* admin is **inside** the flow: the application's role
   templates give its admins `scrud_workflow` grants naming the flow, with
   every transition. That a plain grant moves content without recording a
   transition is the application's design to avoid (by not giving plain
   grants to people who act in a flow), not the platform's to repair.

## Goals

1. One stored `WorkflowPolicy`, with its name, revisions and adoption (#62),
   can govern writes on any number of types, in any number of contexts,
   through the roles that name it.
2. A role template naming a policy by URN works unchanged in every
   deployment that stores the policy with that URN.
3. The write check, `may_act`, `may_act_on`, `actionable` and my-work agree:
   they all find a requester's flows through one step.
4. Adopting a revision is refused (409, listing the instances) if any
   instance of a domain type, in a context where an assignment brings the
   policy in, would be in no state or in several of the revision.
5. Every stored policy, settings default, grant, test and README example that
   works today works unchanged.

## Non-goals

- Tooling that finds roles whose plain grants bypass a flow, or role writes
  that bring a policy into a context with stranded instances (owner: later).
- Several policies per type and context through the type binding (#40). (Grants
  naming different policies for the same type already work here; see
  section 4.)
- Grants on a family (scoped-rbac #72, U1). Grants stay per type; the app
  keeps its interim of writing per-type grants at publish.
- One `ActionPolicy` for several types (#63 kept it per type; a follow-up may
  reuse this design's domain and URN).
- URNs for kinds other than workflow policies (the column allows them later).
- Registering `scrud` as a URN namespace with IANA.

## Anti-goals (failure even if it works)

- A write, `may_act`, `actionable` or my-work answer that finds a different
  set of flows for the same requester, type and context than the others.
- Anything on a type or a resource that names its workflow.
- A grant that names a policy it cannot find and allows anything (it fails
  closed).
- An adoption that commits while an instance it checked is stranded under
  the adopted revision (the #62 race; same mitigation, section 6).
- A change in behaviour for any type-bound policy or settings default.

## Constraints

- Django 5.x, ninja and DRF front ends (both must behave the same),
  PostgreSQL, MySQL/MariaDB and SQLite (CI runs all).
- scoped-rbac 0.14: grants are per type key; `access.policy_for(request)`
  gives a requester's effective, merged policy, cached per request;
  `Role.definition` is JSON; `RoleAssignment` has `user`, `role`,
  `rbac_context`; settings also give policies to every authenticated user
  and to staff.
- Superusers bypass workflow authorization (#31); scoped-rbac allows them
  outright.
- Overlapping states are a feature (#40).
- Resource-API configuration is first class: everything is done by writing
  resources (policies, revisions, roles, assignments).

## Approaches considered

**Where the flow choice lives** (settled by the owner's model, recorded for
the record): a list of governed types on the policy, a family named by the
policy, or a family default with per-type entries. All three made the policy
choose its types; the owner's model puts the choice in roles. Not pursued.

**How the policy is identified in a grant:** a relative URI only (works
today, but the integer key differs per database, so templates are not
portable); a UUID (portable, opaque); `urn:uuid:`; any client-chosen IRI;
**`urn:scrud:workflow:<authority>:<name>` (owner)**, readable in templates,
the kind visible so a role write can refuse a reference that is not a
workflow.

**How the write path finds a requester's flows:**

- **A. Each grant computes its own transition** in the `scrud_workflow`
  operator. Smallest change to the write path, but `may_act`, my-work and
  adoption would each need their own way to find a requester's policies.
  Not chosen.
- **B. One gathering step (owner).** Before asking scoped-rbac, scrud reads
  the requester's `scrud_workflow` grants on the type in the write's
  contexts, resolves each named policy, and computes the transition under
  each; the operator looks up its own policy's transition. Every reader
  shares the step; adoption uses the same grants read in reverse.
- **C. Replace the type binding with roles everywhere.** Breaks every stored
  policy and settings default (#62's Goal 5). Rejected.

## Design

### 1. A URN on resources

- **As planned (2026-12-16, amending the approved text):** the URN is a
  field of the policy's content, `urn`, **mirrored** by `Resource.save()`
  into a nullable, unique `Resource.urn` column (as `rbac_context` is
  mirrored into `ResourceContext` rows), which gives the unique index and
  the one-query lookup. It is therefore content: write conditions see it,
  as they see `rbac_context`. Only `WorkflowPolicy` content is mirrored;
  another type's `urn` property stays ordinary content and is neither
  refused nor mirrored (refusing it would break apps whose schemas have a
  `urn` property). `QuerySet.update()` and bulk writes bypass the mirror,
  as they bypass `ResourceContext`.
- Syntax for a workflow policy: `urn:scrud:workflow:<authority>:<name>`.
  The prefix `urn:scrud:workflow:` is compared exactly (lowercase);
  `<authority>` contains no `:` and is chosen freely **(owner,
  provisional)**; `<name>` is the rest. Both are non-empty and use only
  RFC 8141 NSS characters *(the exact character rule is left to the
  builder)*.
- On POST a client may supply it; without one scrud generates
  `urn:scrud:workflow:uuid:<uuid4>` into the content. A duplicate is
  refused (409); a malformed one, or one with another kind, 400; a PUT that
  changes or drops it, 400.
- The migration adds the column and gives every stored `WorkflowPolicy` a
  generated URN, in content and column. *(my call: every policy, so any of
  them can be named by a grant.)*

### 2. A third form of `WorkflowPolicy`: the domain form

#62 has the legacy form (inline states) and the revisioned form (`name`,
`adopted`, revisions), both bound by `resource_type`. Add:

```json
{
  "rbac_context": "checklists",
  "urn": "urn:scrud:workflow:checklists:review-and-approve",
  "name": "Review & approve",
  "domain": ["https://checklists.example/types/"],
  "adopted": 2
}
```

- **Detected by `domain`** (present) and no `resource_type`. A body with
  both is refused (400). *(my call)*
- **Revisioned**, always: states live in `WorkflowPolicyRevision`s, adopted
  by a PUT, exactly as #62's revisioned form (revision rules, numbering,
  immutability, the type lock). *(my call: adoption is only defined for
  revisions, and the point is a shared flow that changes safely.)*
- **`domain`**: a non-empty list; each entry a registered type IRI or a
  family prefix (a stored or code `TypeFamily`'s `prefix`). Unknown entries
  400. A family entry covers types added to the family later. **(owner
  framing: the domain declares the properties the policy reads; list/family
  mix and the warning below are my calls, unchallenged by the owner.)**
- **Property check, a warning**: a type in the domain whose schema lacks a
  top-level property the adopted revision's state rules read gets a warning:
  a system check (`scrud_django.W022`) and a logged warning when a
  policy write or an adoption causes it. Never a refusal. *(As planned:
  scrud has no way to carry warnings in a response, so the approved
  "`warnings` entry in the response" is dropped.)* *(my call)* Which
  properties a rule reads is taken from the compiled conditions where it can
  be (JSON-logic paths, CEL field selections on the content); a rule whose
  reads can't be determined is skipped, not warned *(builder decides the
  extraction)*.
- **No uniqueness rule by type and context** for the domain form: several
  domain policies may share types and contexts. The URN is the identity.
  `check_policy_is_unique` applies to the type-bound forms only.
- **The domain form is not found by the type-bound lookup.** It applies only
  through grants (section 3).
- `rbac_context` is where the policy is stored and administered (who may PUT
  it, POST its revisions); it does **not** limit where it applies **(owner:
  any context)**.

### 3. Grants name a policy

The `scrud_workflow` condition gains an optional `policy`:

```json
"https://checklists.example/types/acme/mr-checklist": {
  "condition": {
    "operator": "scrud_workflow",
    "policy": "urn:scrud:workflow:checklists:review-and-approve",
    "authorized_transitions": ["submit", "__SAME_STATE__"],
    "when": "…"
  }
}
```

- `policy` is a URN (section 1) or a relative URI of a `WorkflowPolicy`
  detail route (resolved against the API serving the request, any version)
  **(owner: URN or relative URI)**.
- It must resolve to a **domain-form** policy whose domain covers the grant's
  type key. *(my call: naming a type-bound policy, or a type outside the
  domain, is a configuration error.)* Not resolving, or not covering the
  type: the grant allows nothing (fails closed), and the write's refusal says
  why when the writer may read the role.
- **Role writes are not refused** for a bad `policy`: scoped-rbac 0.14
  validates a definition only by its operators being registered
  (`scoped_rbac/definitions.py:33-43`) and offers no hook for an operator's
  configuration, and the Role routes are scoped-rbac's. A malformed
  reference, a URN of another kind, one resolving to nothing, or to a policy
  whose domain does not cover the type, is a **warning** (a system check
  over stored roles); the grant fails closed at write time. *(my call: no
  upstream release needed; an upstream validator hook is a follow-up.)*
- A grant **without** `policy` keeps today's meaning: transitions of the
  type-bound policy (stored or settings default) for its type and context.
- A grant naming a policy with nothing adopted allows nothing *(my call:
  "not in effect")*.
- **`"authorized_transitions": ["*"]` with a `policy`** authorizes every
  transition of the named flow's adopted revision, `__INITIALIZE__` and
  `__SAME_STATE__` included, so an application admin's grant needs no edit
  when a revision adds a transition. `"*"` without `policy` stays refused,
  as today. *(my call, from decision 7)*

### 4. The gathering step

One function, the only way any reader finds a requester's flows (proposed
`requester_workflows(request, resource_type, contexts)` in
`scrud_django/core/`, name left to the builder). For each context it
returns:

- the **type-bound** policy, exactly as `workflow_policies_for` gives it
  today (stored legacy or revisioned, or settings default, or none); and
- the **grant-named** policies (**the writer's flows**, decision 7): the
  distinct domain-form policies named by `scrud_workflow` grants on the
  type's key (or `"*"`) in that context, in the requester's roles, each
  resolved to its adopted revision, compiled through `STORED_POLICY_CACHE`.
  None for a superuser.

**Read from the roles, not the merged policy.** `access.policy_for(request)`
cannot be the source: when grants merge, an allow-all node drops the
conditions beside it (`scoped_rbac/policy.py:612-613`, `:746-747`,
`_merged_nodes` `:889-891`), so an application admin who also holds a plain
grant would have no `scrud_workflow` conditions left to find; and evaluation
stops at the first grant that allows (`policy.py:699-718`). The step reads
the requester's `RoleAssignment`s (their roles' `definition`s, in the
assignments' contexts) and the settings' authenticated and staff policies
directly, with scoped-rbac's context rules for which assignment reaches
which context, and caches the result per request. *(my call, forced by the
builder check.)* Authorization itself still goes through scoped-rbac's
evaluation as today; the step only finds flows and computes their
transitions.

**The write check** (`core/workflow.py`, `workflow_check`), per context of
the write:

1. Superuser: allowed outright (unchanged).
2. **The type-bound policy**, if any, applies exactly as today: the transition
   under it, refused if invalid (no state, ambiguity, `restrict_update`), and
   authorized by plain grants or by `scrud_workflow` grants *without*
   `policy`. Unchanged, so Goal 5 holds.
3. **Each grant-named policy** computes its own prior and proposed states and
   transition (`__INITIALIZE__`, `__SAME_STATE__` or a named one). A grant
   naming that policy allows the write when its transition is in the grant's
   `authorized_transitions` and its `when` holds, with the facts
   (`prior_states`, `transition`) under **that** policy. A transition that is
   invalid under a policy (no state, several) makes that policy's grants
   allow nothing; it does not refuse the write by itself.
4. The write is allowed in the context when any grant allows it: a plain
   grant (no workflow restriction, **owner**), a `scrud_workflow` grant
   under step 2, or one under step 3 — **unless the type-bound policy
   refuses it as invalid in step 2**, which it still does as today.
   *(my call: scoped-rbac's OR over grants; it lets overlapping flows work,
   #40.)*

The operator (`core/authz.authorized_transitions`) changes only to look up
the transition for the grant's `policy` from what the step computed, instead
of the single `current_transition`.

**Refusals** name the flows that were tried: for each grant-named policy, its
URN, adopted revision and the transition it saw (hidden unless the writer
may GET the policy and its revision, as #62's hidden-errors rule).

**Decisions.** `ContextDecision` keeps its type-bound `policy` and
transition exactly as today, and gains a list of **flow transitions**: for
each of the writer's flows in that context under which the write is a valid
transition (prior and proposed states each exactly one), the policy's URN,
adopted revision, transition and states entered, ordered by URN. A flow
under which the write is invalid records nothing. Recorded whichever grant
authorized the write (a writer holding a plain grant and a flow grant still
records the flow's transition). *(my call)* A save outside a write check
(no requester: `core/transitions.py:150-200`) records none.

**Facts.** `prior_states`, `transition` and `current_transition()` keep
reading the type-bound policy only, as today, for plain CEL conditions,
permission classes and `narrow` checks; per-flow facts exist only in a
`scrud_workflow` grant's `when`, evaluated under the grant's own policy.
*(my call: Goal 5; documented.)*

**`may_act`, `may_act_on`, `actionable`, my-work** answer through the same
step: a transition is available when a grant under the type-bound policy or
under one of the requester's flows would allow it, each computed as in the
write check. Each `Move` and my-work exit gains `policy` (the URN; `null`
for a settings default), since two flows may both offer "submit" to
different states. *(my call: an additive field.)* my-work lists an instance
when any of the requester's flows offers it an action.

**Events.** `OutboxEvent.transitions` keeps its type-bound entries as
today; the flow transitions go under a new key beside them. *(my call:
additive, so existing consumers are unaffected.)*

**Action policies (#63).** Rules keyed by transition fire for transition
names in the decision, type-bound or from any of the writer's flows; rules
keyed by state entered, for states entered under any of them. `ActionRun`
(or its trigger) records the workflow policy's URN and revision it came
from (an outbox migration), and at send time `states_in_context` /
`check_still_there` (`outbox/resolution.py:105-145`) judge the instance
under **that** flow's adopted revision, not only the type-bound policy
(today a run without a type-bound policy is skipped as `NO_WORKFLOW`).
`only_if_may_act` judges each recipient by their own grants, through the
same step. *(my calls; a `policy` filter on a rule is a follow-up.)*

### 5. Adoption reaches every context the policy is used in

Adopting a revision of a domain-form policy (a PUT changing `adopted`) runs
#62's stranded-instance check over:

- **the contexts**: every `rbac_context` of a `RoleAssignment` whose role's
  definition has a `scrud_workflow` grant naming this policy (by URN or by
  relative URI), **plus every context** if a settings default (authenticated
  or staff policy) names it **(owner: option 1)**;
- **the types**: every type in the domain at the time of the PUT (family
  entries expanded to the family's current types);
- **the instances**: resources of those types in those contexts, and own
  models governed under those IRIs (as #62), in exactly one state of the
  revision, or stranded.

Finding the roles: a scan of `Role.definition` for the URN and the policy's
relative URIs, done in Python over the roles a database query narrows by a
text match on the definition *(builder decides the narrowing per database;
correctness comes from the Python check)*. The refusal is #62's 409, listing
stranded instances with their context, up to the cap.

Writes of roles and assignments are **not** checked against stranded
instances **(owner: tooling later)**; README says so.

Locks, as #62: under the `WorkflowPolicy` type lock, then the policy row; the
known race with concurrent instance writes keeps #62's mitigation (instances
locked as scanned) and the same documented residue.

### 6. Authorization

- Creating, adopting and deleting a domain-form policy: `http.POST`,
  `http.PUT`, `http.DELETE` on `WorkflowPolicy` in **the policy's own
  `rbac_context`**; drafting revisions: `http.POST` on
  `WorkflowPolicyRevision` there (as #62).
- **That PUT changes the flow in every context whose roles name the policy**
  **(owner accepted, "keep it flexible").** The README's warning about
  administrative policy grants is extended to say so.
- Naming a policy in a role needs only the right to write the role.
  Resolving a reference does not require the requester or the role writer
  to read the policy *(my call)*.
- Deleting a domain-form policy that a stored role names: refused (409,
  naming the roles, like `TypeFamilyInUseError`). *(my call)*

### 7. Compatibility

- Type-bound policies (legacy and revisioned), settings defaults, grants
  without `policy`: unchanged in behaviour.
- New field on every `Resource` row (nullable); policies get URNs in the
  migration.
- The README's "not supported yet" note on several types or a family is
  replaced by this design's section.

### 8. Documentation

README: the domain form, URNs, grants naming a policy, how plain grants and
named policies combine, what adoption checks and what it does not (role
writes), the warning about administering a shared flow, a checklist example
with Simple and Review & approve shared across two organizations. Release
notes. Follow-ups: plain-grant and role-write tooling; action-policy
domains; URN authority rule.

## Testing expectations

- A domain-form policy named by grants governs writes on two types in two
  organizations' contexts; a third organization with no such grant is not
  governed by it.
- A plain `http.PUT` grant allows a write that leaves every state of a
  grant-named flow; with a type-bound policy present, that policy still
  refuses an invalid write (Goal 5).
- Two grants naming different policies for one type: a transition allowed by
  either is allowed; `when` reads each policy's own facts.
- A grant naming an unknown URN, a type outside the domain, or a policy with
  nothing adopted allows nothing.
- `may_act`, `actionable` and my-work agree with the write for each of the
  above, on ninja and DRF.
- Adoption: refused listing instances in an assigned context; not affected
  by an unassigned context's instances; a settings default naming the policy
  makes every context count; family entries pick up a type added later.
- URN: supplied, generated, duplicate 409, malformed 400, immutable; the
  migration fills existing policies; lookups by URN and by relative URI.
- Role writes with a malformed `policy` are refused; dangling references
  warn.
- The property warning fires for a missing property and not otherwise.
- A superuser's write records no flow transition and fires no flow action;
  a writer holding both a plain grant and a flow grant records the flow's
  transition; a write invalid under a flow records nothing for it.
- `["*"]` with `policy` allows a transition added by a later revision.
- An action run from a flow with no type-bound policy in the context is
  sent (not skipped as `NO_WORKFLOW`), judged under the recorded flow.
- Existing event JSON, `Move`s and my-work exits are unchanged apart from
  the added fields.
- Every existing workflow test passes unchanged; the suite passes on all
  databases and without DRF.

## Risks

- **Reading roles directly** duplicates scoped-rbac's rule for which
  assignment reaches which context; a divergence would make the flows found
  differ from the grants evaluated. Use scoped-rbac's own context helpers,
  and test against its evaluation.
- **Adoption cost**: a role scan plus an instance scan across many contexts.
  Acceptable for administrative writes; measure on PostgreSQL.
- **Silent bypass** by plain grants is by design (owner) and documented;
  tooling comes later.
- **Authority collisions** in URNs: two apps choosing the same
  `<authority>:<name>` conflict only when installed together (duplicate 409
  at install).

## Left to the builder

- The exact URN character rule (within RFC 8141).
- How `urn` travels in bodies and representations (a body field mapped to
  the column is expected).
- The gathering step's name and module, and how it caches per request.
- How the role scan narrows candidates per database.
- How rule reads are extracted for the property warning.
- System-check ids.

## For the checklist app (application design, not this work)

Decision 7 puts this in the app: its role templates give application admins
`scrud_workflow` grants naming each flow with `["*"]`, and give plain write
grants to nobody who acts in a flow, so every change to a checklist records
its transition and fires its notifications. The app's design should say so.

## Calls to check

1. The domain form is always revisioned (no inline states).
2. A URN column on `Resource`, accepted only for `WorkflowPolicy` for now;
   every existing policy gets a generated one.
3. A grant naming a type-bound policy, or a type outside the domain, allows
   nothing.
4. A type-bound policy still refuses invalid writes even when a grant-named
   policy or a plain grant would allow them.
5. Bad `policy` references in roles warn (system check) rather than refuse.
6. Deleting a domain-form policy that roles name is refused.
7. The writer's flows are read from their role assignments, not scoped-rbac's
   merged policy.
8. Decisions record the transition under each of the writer's flows where
   the write is valid, whichever grant authorized it; action rules fire for
   them; action runs record the flow and are judged under it at send time.
9. `["*"]` with a `policy` authorizes every transition of that flow.
10. Plain CEL facts and `current_transition()` stay type-bound.
11. `Move`s and my-work exits gain `policy`; events gain a key for flow
    transitions. Both additive.
12. The property check is a warning.
