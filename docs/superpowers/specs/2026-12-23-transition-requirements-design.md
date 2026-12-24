# Transition requirements: what a flow requires, apart from who may act — design

Issue #73 (follow-up to #70). Found by the checklist app's v1 run (its Task 8).
Brainstormed with the owner on 2026-12-23. Marks: **(owner)** is the owner's
decision; *(my call)* is the designer's, open to correction.

## Intent

A workflow answers two different questions, and scrud answers both with one
mechanism today:

- **What you are authorized to do**: which transitions a writer may take, and
  when. Grants answer this (`scrud_workflow`, `authorized_transitions`, `when`),
  and a refusal is a 403.
- **What you are required to do**: what must be true of the content for a move
  to be made at all, whoever makes it. Nothing answers this today except the
  state conditions, so a requirement has to be written into a state.

The owner: "Scrud has workflow authorization in place. What this is
highlighting is the need for workflow validation... and specifying the split
between them. There is a distinction between what you are *authorized* to do vs
what you are *required* to do. Workflows should likely differentiate them."

**The case that found it.** The checklist app's Review & approve flow writes
"every required item is answered" into its state: `awaiting_approval` is
`submitted && complete && !has(review.decision)`. An assignee who submits an
incomplete checklist proposes content that is in no state of the flow. Since
#70 a write invalid under a flow is not refused for it; that flow's grants
allow nothing, so the write is refused as unauthorized: 403, with the grant's
message, "Only the person assigned to this step can change it." That is said
to the very person assigned, and nothing tells them the checklist is
incomplete.

## Owner decisions (2026-12-23)

1. **Requirements on transitions (approach A).** A transition of a flow may
   carry requirements, each a condition with a message its author writes. States
   only classify where content is; grants decide who may take a transition;
   requirements decide what must be true to take it.
2. **Order of the check:** classify, find the transition, authorize (403 with
   the grant's message), then the requirements (400 with the author's
   messages). A writer who is not authorized learns nothing of the flow's
   requirements.
3. **Who requirements bind:** everyone who writes under the flow, application
   admins with `["*"]` included. An application admin is inside the flow
   (owner, 2026-12-16: "authorised to any transition in the workflow as an
   admin in the application"); being authorized for every transition does not
   excuse them from what the flow requires. A writer whose plain grant has no
   workflow restriction is outside every flow and not bound (owner, #70
   decision 2); a superuser is outside every flow (#31, #70).
4. **What is left alone:** creates and in-place edits keep `initial_states` and
   `restrict_update`; requirements apply to named transitions. Adopting a
   revision never checks requirements against stored instances.

## Approaches considered

- **A. Requirements on transitions (chosen).** Described below. Each concept
  does one job; the flow's author writes the message the refused writer reads;
  a requirement can be changed without stranding a stored instance, since it
  applies only to moves.
- **B. Report the refusal differently, nothing more.** A write a flow
  authorizes but whose content is in no state of it would be a 400
  `workflow-transition-invalid` instead of a 403. Smaller, but the message
  stays generic ("matches no state"), the author cannot say what is missing,
  and requirements stay inside state conditions, where changing one can
  strand instances.
- **C. Validation rules attached to the type.** Dropped: the owner decided
  (2026-12-22) that one type may run different flows in different contexts
  while its format stays the same, so what a move requires belongs to the
  flow, not the type.

## The design

### A transition's requirements

A transition may carry `requires`, a list of requirements:

```json
"transitions": {
  "submit": {
    "from": "filling", "to": "awaiting_approval",
    "requires": [
      {"if": "complete", "message": "Answer every required item before submitting.", "name": "complete"}
    ]
  },
  "approve": {
    "from": "awaiting_approval", "to": "approved",
    "requires": [{"if": "complete", "message": "Only a complete checklist can be approved."}]
  }
}
```

- `if` (required): a CEL condition. It reads exactly what a state condition
  reads, compiled in the same environment: the top-level properties of the
  content to be stored (the body after `prepare_write`), no registered
  functions. So the policy's property domain (#70: the types a policy names
  declare the properties it reads) governs requirements as it governs states,
  and the same undeclared-property check applies to them. A requirement
  cannot read `requester`, `stored` or the grant's facts: what depends on who
  is writing is authorization and belongs in a grant's `when`. *(my call:
  narrower than the "plus `stored`" played back on 2026-12-23; keeps one
  environment and one domain check, and nothing in sight needs the stored
  content. A later need can add it.)*
- `message` (required): a non-empty string, shown to the refused writer
  verbatim. No templating. *(my call)*
- `name` (optional): an identifier, unique within the transition, for clients
  that map a failed requirement to a field or a hint. *(my call)*
- `requires` is optional and may be empty; a policy without it behaves exactly
  as today. It is allowed wherever `transitions` is: revisions, the domain form
  and type-bound policies, the legacy form included. *(my call: parity)*
- Validation when the policy or revision is written (400
  `workflow-policy-invalid`, as for other malformed fields): `requires` not a
  list, an entry not an object, a missing or non-string `if` or `message`, an
  empty `message`, a duplicate `name`, unknown keys, and an `if` that does not
  compile. An `if` reading a property outside the domain (domain form) is not
  refused: it warns, as a state condition does (`scrud_django.W022`, `W005`
  for a settings default, and the adoption's WARNING log). *(corrected
  2026-12-23, ruling R9: the same rule as states, which warn)*

### How a write is decided, in each of the writer's flows

For a create or update under a flow (a type-bound policy, or a flow a grant
names):

1. **Classify** the stored content and the proposed content into the flow's
   states (unchanged).
2. **Find the transition** between them (unchanged): a named transition,
   `__INITIALIZE__` or `__SAME_STATE__`.
3. **Authorize** the writer for that transition (unchanged): a grant naming the
   flow whose `authorized_transitions` include it and whose `when` holds. If
   none does, the flow allows nothing (403, as today).
4. **Requirements (new).** For a named transition, evaluate every requirement's
   `if` against the content to be stored. Every one must hold. An evaluation
   error, or a result that is not `true`, is unmet *(my call: fail closed)*, and
   an error is logged at WARNING with the policy, revision and requirement
   *(my call)*. Unmet requirements refuse the write (below).

A type-bound policy keeps its standing rule: a write invalid under it is
refused whatever grants say, so its requirements bind every writer but a
superuser, plain grants included. That is not a change: a type-bound policy has
always validated every writer.

### Refusals

- **A requirement unmet:** 400, problem type `workflow-requirement-unmet`
  (new), title "The move's requirements are not met", `detail` joining the
  messages, and the extension `unmet`: a list with one entry per flow (or
  type-bound policy) whose requirements refused the write, each
  `{"policy": <URN, or null for a policy without one>, "revision": …,
  "transition": <name>, "requirements": [{"name": …, "message": …}, …]}`,
  the requirements in the order the flow lists them (`name` omitted when the
  requirement has none). Always a list, even of one, so a client reads one
  shape. *(my call: a new problem type rather than a variant of
  `workflow-transition-invalid`, so a client can tell "fix your content" from
  "this move does not exist")*
- **What is hidden.** The messages are always shown: the author wrote them
  for the writer. `policy`, `revision` and `transition` follow #62's
  hidden-errors rule (`errors_hidden_unless_readable`): left out (the keys
  absent) for a writer who may not read the policy, its revision or the
  stored resource. This matters for a type-bound policy, whose requirements
  bind a plain-grant writer who may not read it; a writer authorized by a
  flow grant usually may. *(my call: the standing rule, applied as to every
  other workflow error)*
- **Content in no state, or a move that is no transition of the flow**, under
  a flow a grant names: 400 `workflow-transition-invalid` (as a type-bound
  policy already answers), for a writer who **may act from the prior state**
  under that flow. That is, a grant naming the flow, for the write's
  method, type and context, lists a candidate transition and its `when` holds
  with `transition` bound to that candidate. The candidates are every
  transition of the flow that starts at the prior state (named ones, in-place
  ones and `__SAME_STATE__`; `"*"` lists them all), or `__INITIALIZE__` for a
  create; the `when` is evaluated once per candidate the grant lists, and any
  one holding is enough. The facts are those of the write (`prior_states`,
  `stored`, `proposed`, `requester`), so the check needs the prior state kept
  where the flow found no valid transition. Any other writer still gets the
  403. *(my call: per candidate rather than `transition` bound to `null`, which
  would send a `when` that branches on the transition, such as the checklist
  app's assigner rule, down the wrong branch)* The
  #62 hidden-errors rule still decides what the 400 names (states, URN) for a
  writer who may not read the policy. *(my call: the person assigned learns
  the content is wrong; a bystander learns nothing beyond "not yours")*
- **Several flows.** The write is allowed when any of the writer's flows (or a
  plain grant) allows it, as today. When none does, the refusal reports the
  flows that got furthest: an unmet requirement (400, every such flow an entry
  of `unmet`) over content in no state or no such move (400, the reasons of
  every such flow, as `flows_tried_reasons` gives them today) over not
  authorized (403). *(my call)*
- **A context with a type-bound policy.** Its path is unchanged and decided
  first, as today: content in no state of it is a 400 for anyone, and a writer
  it does not authorize gets its 400 ("The user isn't authorized…"); a refusal
  there stands whatever the writer's flows say. What is new: its requirements
  are checked once it has authorized the move, and when the write is
  authorized there through a flow grant instead, both the type-bound policy's
  requirements and that flow's apply. Every unmet one is reported, in one
  `unmet` list. *(my call: the type-bound path keeps its order, so the release
  changes one behaviour, below)*

### What does not change

- `initial_states`, `restrict_update`, `__SAME_STATE__` edits, and grants'
  `when`.
- The stranded-instance check on adoption and deletion: it classifies stored
  content only. Requirements apply to future moves and never strand an
  instance.
- Superusers: they override as today (`__OVERRIDE__`); requirements are not
  evaluated for them.
- may-act, `Moves` and `my-work/mine/`: whether a user may move an instance
  depends on the stored content and their grants; requirements depend on the
  content they will propose, which these do not know. Exposing a transition's
  requirement messages in a move's exits (so a form can show what a move needs
  before it is tried) is a follow-up, not part of this. *(my call)*
- Action policies and the outbox: a refused write sends nothing, as now.

### Both APIs

The ninja API and the DRF API refuse with the same status and problem body
(standing parity rule). Both route through the same workflow check, so this is
one change in the core, tested through both.

### Naming in code

`scrud_django.core.requirements` already exists and means something else
(RBAC requirements of a view). The new code uses "transition requirements"
(for example `scrud_django.core.transition_requirements`, an exception
`WorkflowRequirementUnmetError`). The JSON key is `requires`. *(my call)*

## Effect on the checklist app (for its design, not built here)

Review & approve's states become pure classification:

| State | Condition |
|---|---|
| `filling` | `!submitted` |
| `awaiting_approval` | `submitted && !has(review.decision)` |
| `approved` | `submitted && has(review.decision) && review.decision == "approve"` |
| `rejected` | `submitted && has(review.decision) && review.decision == "reject"` |

`submit` and `approve` each require `complete`. Submitting an incomplete
checklist is then a 400 `workflow-requirement-unmet` with "Answer every required
item before submitting." The app's ruling that approval needs a complete
checklist moves out of a state and into the flow. The app adopts a new revision
of its shipped flow once a scrud release carries this.

## Release

A new minor release. `requires` is additive. One behaviour changes: under a
flow a grant names, a writer who may act from the prior state and proposes
content in no state (or no such move) gets 400 instead of 403. The release
notes say so.

## Tests a builder should expect to write

- Policy and revision validation: each malformed `requires` above refused with
  400; a valid one stored and round-tripped; the domain check on `if`.
- A requirement met: the move is allowed; unmet: 400
  `workflow-requirement-unmet` with every unmet requirement, in order, with
  name and message.
- An unauthorized writer proposing content that fails a requirement gets the
  403, not the 400.
- An application admin (`["*"]` with `policy`) is bound; a plain-grant writer
  is not; a superuser is not (`__OVERRIDE__` as today).
- A type-bound policy's requirements bind a plain-grant writer.
- Content in no state under a flow: 400 for the assignee who may act from the
  prior state, 403 for a bystander whose `when` fails.
- Several flows: the furthest refusal is reported; two flows' unmet
  requirements are two entries of `unmet`.
- A create in no initial state by an assigner whose `when` branches on
  `transition == "__INITIALIZE__"`: 400, not 403 (the per-candidate rule).
- A type-bound context: its no-state and not-authorized 400s unchanged; its
  requirements and an authorizing flow's both apply; `policy`, `revision`
  and `transition` hidden from a plain-grant writer who may not read the
  policy, the messages still shown.
- An `if` that errors on evaluation is unmet and logged.
- Adoption of a revision that only adds requirements strands nothing.
- Ninja and DRF give the same status and body.

## Left to the builder

- Where in the workflow check step 4 runs, and how the per-flow outcome is
  carried to the refusal (the check already gathers `flows_tried`).
- The log wording, and the exact title text.
- Whether compiled requirements are cached with the compiled policy
  (`CompiledPolicyCache`), which seems natural.
- README sections: the workflow policy format, "Workflow flows shared through
  roles" (the 400/403 rule), and the problem types list.
