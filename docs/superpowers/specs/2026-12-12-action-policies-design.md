# Action policies: stored rules that act on workflow changes, through the outbox (#63) — design

Issue: scrud-django #63 (S3 of epic #64, the checklist app). Depends on #59
(type families: types created at runtime), #61 (`may_act`) and #62 (adopted
revisions). Related: #40 (overlapping states), #70 (one policy for several
types).

## Intent

The checklist app's north-star feature is notification: tell a person when an
instance is assigned to them and is in a state from which they may make a
transition. The app keeps assignees in the instance's content
(`"assignees": {"<state>": "<user IRI>", "*": "<user IRI>"}`), and wants an
email to that state's assignee when an instance enters a state.

scrud-django can't express that for types created at runtime.
`SCRUD_WORKFLOW_ACTIONS` and `SCRUD_OUTBOX["TYPES"]` are settings keyed by
type URI, and `SCRUD_WORKFLOW_ACTIONS` runs in the process on commit, at
most once.

**(owner)** Two things must be kept apart:

- **What scrud-django can express:** a policy, stored as a resource at the
  resource-type layer, that the change signals of a resource cause to be
  evaluated, and whose rules may result in actions such as sending an email.
  scrud knows nothing about assignees or checklists.
- **The checklist app's use of it:** in the app's first design, the assignee
  is a property of the checklist instance, and the app's policy reads it.
  Later, assignees may come from a separate resource aimed at one checklist
  type, or from the context. The policy's shape must not need to change for
  that: only the expression that names recipients reads something else.

## Owner decisions

- **An action policy covers one type, in its context, like `WorkflowPolicy`**
  (`resource_type` and `rbac_context`). It applies to instances of that type
  stored in that context. One policy for several types or a family is not
  part of this (see #70 for the workflow equivalent).
- **An email may reveal the instance's content only to someone who may GET
  it.** The email kind sends only to recipients who may GET the instance;
  others are dropped and logged. Templates then see the content and the
  instance's link.
- **Approach A** (below): a separate action queue in the outbox app.
- **Settings keep working unchanged:** `SCRUD_WORKFLOW_ACTIONS`,
  `SCRUD_OUTBOX["TYPES"]` and `DELIVER`.

Standing owner rules that constrain this design:

- A workflow policy is context-specific access control; types and resources
  never name their workflow (memory `scrud-workflow-policy-is-access-control`).
  An action policy names its type; nothing on the type or instance names the
  action policy.
- Overlapping states are a feature (#40): with regions, "states entered" is
  a set. Nothing here may assume one state per context forever.
- Superusers bypass workflow authorization (#31). That is about writes; it
  does not make a superuser a recipient of anything.
- Resource-API configuration is first class: everything here is done by
  writing resources; code registers kinds.

## Goals

1. An `ActionPolicy` resource for a type in a context makes its rules run
   for writes of that type's instances in that context, with no restart and
   no settings change, for any type, a family's runtime types included.
2. A rule is triggered by a transition name, by entering a named state, or
   by entering any state, as the write's workflow decision reports them under
   the revision that decided the write.
3. A triggered rule is recorded in the write's transaction: a rolled-back
   write records nothing; a committed one is never lost.
4. Recipients are decided when the action is sent, from the instance as it
   is then: a run for a state the instance has since left sends nothing.
5. The email kind sends to each recipient at least once, to a recipient who
   may GET the instance, and with `only_if_may_act`, only to one who may make
   a transition out of the state entered.
6. Everything configured today in settings behaves exactly as before.

## Non-goals

- Policies for several types or a family (#70's question, for actions).
- Revisions and adoption of action policies (§1 says why).
- Own models (`govern`) as a policy's `resource_type`. Their writes send
  `scrud_post_save` too, but GET checks and links differ; a later issue.
- Triggers on deletes, or on writes that enter no state (other than a
  transition trigger such as `__SAME_STATE__`).
- Kinds other than email; digests or batching of several runs into one
  email; per-user notification preferences.
- Exactly-once email. SMTP can't take part in the database's transaction, so
  the best possible is at least once with duplicates narrowed to one crash
  window (§4).

## Anti-goals (failure even if it works)

- An email that shows a recipient content they can't GET.
- A rolled-back write that sends anything, or a committed one whose action is
  silently lost.
- A change to what existing `OutboxEvent` consumers (`DELIVER`) receive, or
  to how `SCRUD_WORKFLOW_ACTIONS` runs.
- Anything on a type or instance that names its action policy.
- An action policy that can send email to an arbitrary address, or set the
  sender address.

## Constraints

- Works on SQLite, PostgreSQL, MySQL and MariaDB, as the outbox does.
- The write path stays cheap: no `may_act`, no CEL over recipients, no SMTP
  in the write's transaction.
- DRF parity: the `ActionPolicy` type is served by ninja and DRF alike.
- One recording receiver, connected once (`dispatch_uid`), as the outbox's.

## Approaches considered

- **A. A separate action queue in the outbox app (chosen by the owner).** A
  receiver matches rules in the write's transaction and writes one row per
  triggered rule to a new table; the sender processes each row in its own
  transaction, with a per-recipient delivery record. Costs a new table and
  model. Keeps each email failure on its own row and leaves `OutboxEvent`
  consumers unchanged.
- **B. Reuse `OutboxEvent`.** Record an event for every write of a type with
  an action policy and evaluate rules before calling `DELIVER`. One table,
  but `DELIVER` receives events it never asked for, one failure rolls back a
  batch (resending emails already sent), and rules are matched against the
  policy as it is at send time, not at the write. Not chosen.
- **C. In process on commit, as `SCRUD_WORKFLOW_ACTIONS` does.** At most
  once, with SMTP inside the request. #63 asks for the outbox to avoid
  exactly that. Not chosen.

## Design

### 1. `ActionPolicy`, a built-in resource type

A resource type with its own JSON Schema and JSON-LD context: type IRI
`http://api.openteams.com/json-ld/ActionPolicy`, slug `action-policies`. It
exists only where the `scrud_django.outbox` app is installed, so a policy
can't be stored where nothing would run it **(call)**.

It is **not** one of `registration.py`'s `_BUILT_INS`: that list is fixed,
and a built-in spec may have no hooks, while `ActionPolicy` validates its
writes. It is served the way the UI's types and the families' types are
(`ui_specs()`, `family_type_specs()`): an `outbox_type_specs()` (a
`json_resource_type_spec` whose `TypeOptions.prepare_write` hook does the
validation below) that ninja's `api()` adds when
`apps.is_installed("scrud_django.outbox")`, with an opt-out
`api(..., action_policies=False)` as `families=False` is; DRF registers it
the same way in `drf/urls.py`, with an `ActionPolicyViewSet` whose
`prepare_write` calls the same hook, in a DRF-only module imported lazily
(the outbox app itself still imports nothing from DRF). This changes core
code (`ninja/api.py`, `drf/urls.py`), not only the app. The test settings
install the outbox, so every test API serves `action-policies/`; tests
pinning exact lists of served types change, and say so.

```json
{
  "rbac_context": "acme",
  "resource_type": "https://checklists.example/types/acme/mr-checklist",
  "name": "notify assignees",
  "rules": [
    {
      "on": {"enter": "*"},
      "to": "trigger.state in content.assignees ? content.assignees[trigger.state] : content.assignees['*']",
      "only_if_may_act": true,
      "kind": "email",
      "config": {
        "subject": "{{ resource.title }} is waiting for you",
        "body": "It is now in {{ trigger.state }}: {{ href }}"
      }
    }
  ]
}
```

- `rbac_context`: one context, a string (absent is the default context,
  `""`); a list is refused (400) **(call)**: a policy applies in one place.
- `resource_type`: the type IRI it applies to; must name a registered
  resource type (code-declared or stored), not an own model (non-goal). It
  can't change on PUT (400): runs already recorded name it.
- `name`: optional, a non-empty string, for people.
- `rules`: a non-empty list. Each rule:
  - `on`: exactly one of `{"transition": "<name>"}` (a transition name,
    reserved names `__INITIALIZE__`, `__SAME_STATE__` and `__OVERRIDE__`
    allowed, as `on_transition` allows them), `{"enter": "<state>"}` or
    `{"enter": "*"}` (any state entered).
  - `to`: a CEL expression giving the recipients: a user IRI (string), a
    list of them, or `null` for none. It reads two variables: `content`, the
    instance's content when the run is sent, and `trigger` (§2). Compiled
    when the policy is written, as state conditions are
    (`compile_expression(expr, workflow.CEL_ENVIRONMENT)`, no type checking;
    `InvalidExpression` is a 400). It is evaluated raw, not through
    scoped-rbac's `evaluate` (which answers booleans only): the result's
    `.type()` and `.value()` are read, a list's items unwrapped with their
    own `.value()`, and only a STRING or a LIST of STRINGs counts; NULL, an
    ERROR result (a missing key, `in` on a null) or anything else gives no
    recipients. The example above gives none on a transition trigger
    (`trigger.state` is null there); a policy writes `to` to suit its
    triggers.
  - `only_if_may_act`: optional boolean, default `false` (§4).
  - `kind`: the name of an action kind registered in code (§5); an unknown
    name is a 400.
  - `config`: the kind's configuration, validated by the kind when the policy
    is written (a 400 naming the rule and the kind's reasons).
- State and transition names in `on` are not checked against the type's
  workflow policy: which flow applies is the context's choice and changes by
  adoption. A rule naming a state no policy has never fires.
- **Several action policies per type and context are allowed** **(call)**.
  Actions add up and don't conflict, so the one-per-type rule of workflow
  policies has no reason here.
- **No revisions or adoption** **(call)**. An edit takes effect for writes
  committed after it (runs already recorded keep the rule as recorded, §3).
  Nothing is stranded by an edit, which was #62's reason for revisions.
- **Authorization:** grants on the `ActionPolicy` type in the policy's
  `rbac_context`, as for any resource; no right on the governed type is
  needed. The README treats `http.POST`, `http.PUT` and `http.DELETE` on it
  as administrative: whoever holds them makes the server send email to the
  context's users. A `WorkflowPolicy` over `ActionPolicy` works as for any
  type.

### 2. Triggers: what a write triggers, in which context

A policy's rules are matched against the `scrud_post_save` `decision`'s entry
for the policy's `rbac_context` (`WorkflowDecision.get(context)`). The
decision already names the policy and revision that decided the write
(`ContextDecision.policy`), so rules follow adoption as `on_transition` does:
a revision that renames a transition or state changes which rules fire.

In a context, from its `ContextDecision`:

- **Transition triggers** fire for the transition taken there
  (`entry.transition.transition`), leaving a context included, as
  `on_transition` fires.
- **States entered** in a context: the entry's `proposed_state` when the
  entry has a transition, is not leaving, and either enters the context
  (`entering`: a create or a move in) or has `prior_state != proposed_state`.
  An `__OVERRIDE__` counts when its `proposed_state` is not `None`. An entry
  with an error (an unchecked invalid save) enters nothing. `{"enter": "*"}`
  fires once per state entered; `{"enter": "x"}` when `x` is among them.
  Today that is at most one state per context; with #40's regions it is a
  set, and the rule fires once per state in it (the code must treat it as a
  set now).
- A save sent without a decision, and every delete, trigger nothing.
- **No workflow, no triggers.** A decision has an entry only for a context
  where a workflow policy applies (`concerned_policies` drops the others): a
  context with no stored policy and no settings default, or a revisioned
  policy adopting nothing with no default, has none. An action policy there
  never fires, not even on `__INITIALIZE__` **(call: actions are triggered
  by workflow changes; triggers on plain writes would be a later kind of
  `on`)**. A database check warns of an action policy whose type has no
  workflow policy in effect in its context.
- Checked and unchecked saves (API, `ResourceRegistration`, admin, server
  code) trigger alike, as `on_transition` does.

`trigger` (the CEL variable, and what a kind receives) is
`{"context", "state", "transition", "prior_state", "leaving", "actor"}`:
`state` the state entered (`null` for a transition trigger whose entry
entered none), `transition` the transition taken in that context, `actor`
the IRI of the user who made the write (scoped-rbac's `USER_IRI`, taken in
the write; `null` for none). scrud never drops the actor from the
recipients itself; a policy that shouldn't email someone about their own
write says so in `to` (`... != trigger.actor`, or a list `filter`)
**(call)**.

### 3. Recording: `ActionRun`, in the write's transaction

A receiver of `scrud_post_save`, connected by the outbox app's `ready()`
beside `store_event` (its own `dispatch_uid`), runs inside the write:

1. Return before any query when the sender isn't `Resource` (an own model's
   `ModelWorkflow` sends `scrud_post_save` too) or the save carries no
   decision. Otherwise look up the `ActionPolicy` resources for the type
   whose `rbac_context` is one of the decision's contexts. Without a cache
   that is one query per `Resource` write while the outbox is installed,
   since only the query can tell whether any policy exists; the builder may
   cache, keyed so that a policy write is seen by the next write.
2. For each rule and each trigger it matches (§2), create one `ActionRun` on
   the write's database (`write_alias`), in the open transaction.

`ActionRun` (a model of the outbox app, migration `0003`):

- `type_uri`, `resource_pk` (text), `context`;
- `policy_pk` (text) and `rule` (a JSON snapshot of the rule as it was when
  the write committed: a later edit or delete of the policy doesn't change
  what an already recorded run does);
- `trigger` (JSON, §2), `user_id` (the actor, as `OutboxEvent`'s),
  `api_label` (the decision's audit label, for audit only, as
  `OutboxEvent`'s);
- `status` (`pending`, `sending`, `done`, `skipped`, `failed`),
  `claimed_until` (the lease, §4), `attempts`, `last_error` (text),
  `reason` (why it was skipped), `created_at`, `finished_at`; index on
  `(status, id)`.

`ActionDelivery`: `run` (foreign key), `user_id` (text), `delivered_at`;
unique on `(run, user_id)`.

A write rolled back records no run. Writes in autocommit have the outbox's
known caveat (`outbox-autocommit-saves`), stated the same way.

`SCRUD_OUTBOX["TYPES"]` is not consulted: action runs are recorded for any
type with an action policy, whether or not its writes are recorded as
events.

### 4. Sending: `send_actions`, one run at a time

`scrud_django.outbox.send_actions(batch=100)` processes up to `batch` runs,
oldest first, on `router.db_for_write(ActionRun)`, and returns how many it
finished. `manage.py scrud_outbox_send` checks its configuration first (a
missing or unimportable `DELIVER` while `TYPES` records anything, or with
`--events-only`, is a `CommandError` before anything is sent; a set
`DELIVER` that cannot be imported, too), then sends action runs, then
events (`send_events`, as before #63, whenever `DELIVER` is set, and when
`TYPES` records anything), so a failing event never holds up an email
**(call)**. `--batch` applies to each; `--actions-only` and `--events-only`
run one of them (a project with its own `send_events` worker runs
`--actions-only`). With no `TYPES`, no `DELIVER` and no `--events-only`, it
sends action runs alone.

**Claiming: a lease.** A short transaction claims runs that are `pending`,
or `sending` with an expired `claimed_until` (a crashed sender's), with
`select_for_update` (`skip_locked` where supported, as `send_events`
does), sets them `sending` with `claimed_until = now +
SCRUD_OUTBOX["ACTION_LEASE"]` (default 300 seconds) and `attempts + 1`
(each update asking again that the run may be claimed, so the claim holds
without row locks), and commits. Counting the attempt at its claim keeps a
run whose sender crashes or hangs from being retried forever: an expired
run whose `attempts` already reached `ACTION_MAX_ATTEMPTS` is `failed` at
the claim instead ("its lease expired at the maximum", logged at ERROR),
not worked. A run's lease is renewed when its work starts, so the later
runs of a long batch keep theirs. Each run
is then worked outside that transaction, so each recipient's delivery can
commit on its own; the lease keeps other senders off it meanwhile, and the
unique `ActionDelivery` row keeps a recipient from being sent twice should
a lease expire mid-run (an `IntegrityError` on its insert reads as
"already delivered"). Every update of a run's status checks the lease is
still this sender's. **(call)**

For each claimed run:

1. **Reread** the instance. Gone: `skipped` ("deleted").
2. **Still there?** For a state trigger, the run's context must still be
   among the content's contexts (`rbac_contexts_of`), and the instance still
   in the state entered there, under the policy in effect now (the one
   lookup, `workflow_policies_for`, adopted revision included); otherwise
   `skipped` ("context left", "state left"). Content now ambiguous there
   (`WorkflowAmbiguousStateError`) is in more than one state: it counts if
   the state entered is among them (`matching_states`). No policy in effect
   there now: `skipped` ("no workflow"). A broken policy lookup
   (`ImproperlyConfigured`: two policies, a bad `adopted`) is an attempt
   that failed (step 7). A transition trigger has none of these checks: the
   transition happened.
3. **Recipients:** evaluate `to` over the current content and the run's
   `trigger`. A string or list of strings are user IRIs; anything else, or a
   CEL error, gives none (logged at WARNING, naming the run). Duplicates
   collapse. Each IRI becomes a user through scoped-rbac's `USER_FROM_IRI`
   hook (`scoped_rbac.iris.user_from_iri`); `None`, or a user not
   `is_active`, is dropped (logged).
4. **May they GET it?** As a GET of its detail route answers: the type
   serves GET on its item route (`served_methods`; a type whose `methods`
   leave GET out answers 405), and `readable_content` for the user on the
   instance's content with `requirement_for` its type. No: dropped, logged
   at INFO. What the kind is given as `resource` is what that GET returns:
   the type's `TypeOptions.read_view` for that user (`core.lists.read_view`),
   else the stored content, copied for each recipient.
5. **May they act?** With `only_if_may_act`, `may_act_on(user, instance,
   grants_only=True, like=<the sender's request>)` must have an exit whose
   `from_state` is one of the instance's states in the run's context
   (worked out from that context's policy, as in step 2: the state entered,
   for a state trigger) answered yes or depends, as my-work counts it.
   `Moves` merges exits across contexts and a `Move` names no context, so a
   state name that two contexts' policies share can't be told apart; that
   is accepted and documented **(calls: `grants_only` as my-work, so a
   superuser is notified exactly when my-work lists the item for them;
   filtering by `from_state` rather than adding a context to `Move`)**.
6. **Deliver:** for each remaining recipient, in its own transaction:
   insert `ActionDelivery(run, user_id)` (an `IntegrityError`: already
   delivered, skip), call the kind, commit. A kind that raises rolls back
   that recipient's row only.
7. All recipients delivered or dropped: `done`. A kind that raised, or a
   failed lookup: the run goes back to `pending` with `last_error` (its
   claim counted the attempt); once `attempts` reaches
   `SCRUD_OUTBOX["ACTION_MAX_ATTEMPTS"]` (default 5) it becomes `failed`
   **(call)**, logged at ERROR. A failing run never holds up the others.

Recipients are decided again on every attempt, from the instance as it is
then.

**Delivery is at least once per recipient.** A crash after the kind sent and
before its delivery row commits sends to that recipient again; nothing else
does.

**One API version decides the link and the GET.** The run's `api_label` is
an audit label (an `audit_as` label may be no version at all), and the
version a write came through says nothing of what a recipient may read.
The sender instead serves one version, `SCRUD_OUTBOX["API_VERSION"]`, as
the UI binds to `SCRUD_UI["API_VERSION"]`: unset, the unversioned API. Both
the GET check (step 4, `requirement_for`, which reads that version's type
hooks) and the link are taken under it (`serving_as`, after
`core.types.ensure_hooks_loaded()`), so a recipient is told of a link they
may GET, by the rules of the API that link is on **(call)**. A label naming
no version routed in the process is an Error check, and makes every run
fail rather than fall back to another API. `href` is `None` when the type
has no detail route in that API (checked before reversing, so no ERROR is
logged per run).

**The sender's request.** Hooks and checks need one (`USER_FROM_IRI`,
`USER_IRI`, `may_act`'s `like`, links). The sender builds one from
`SCRUD_OUTBOX["BASE_URL"]` (e.g. `"http://localhost:8000"`): its scheme and
host, resolved as `_asking_request` resolves `like`'s, without consulting
`ALLOWED_HOSTS` (the host is the server's own setting, not a client's).
Without `BASE_URL`, `href` is `None` and the request has no host: a hook
that needs one fails, and the run records that as its error; a Warning
check reports action policies stored without `BASE_URL`. The sender runs
`acting_as` the run's actor, so a save a kind makes reports that user.

### 5. Action kinds, registered in code

`SCRUD_OUTBOX["ACTION_KINDS"]`: a mapping of kind name to the dotted path of
a kind; the default is `{"email": "scrud_django.outbox.kinds.EmailKind"}`,
and a setting replaces it (a project may drop or add kinds). A kind is an
object with:

- `validate(config) -> list[str]`: the reasons `config` is invalid (empty
  when valid); called when a policy is written.
- `deliver(action)`: send to one recipient. `action` carries `recipient`
  (the user), `recipient_iri`, `resource` (the content as the recipient
  GETs it: the type's `read_view` for them, else the current content),
  `href`, `type_uri`, `resource_pk`, `trigger` (with `actor`), `config`,
  `run` (the `ActionRun`); `resource` and `trigger` are the recipient's own
  copies.

A kind name a policy uses but the setting no longer has: the run fails with
that reason; `manage.py check` warns where stored policies name an unknown
kind.

**The email kind.** `config`:

- `subject`, `body` (required strings): Django templates, compiled at
  validation (a syntax error is a reason, and so is `{% debug %}`,
  `{% include %}` or `{% extends %}` anywhere in one), rendered with an
  engine that has no loaders (`{% include %}` and `{% extends %}` can't
  reach files) and plain data only: `resource` (the content as the
  recipient GETs it), `href`, `trigger`,
  `type_uri`, `recipient` (`{"iri", "name"}`, the name from
  `get_full_name()` or the username). Autoescaping off (plain text), the
  subject on one line.
- No recipient addresses and no sender in `config` (anti-goal): the address
  is the user's `email` (empty: dropped, logged); the sender is
  `DEFAULT_FROM_EMAIL`. Sent with `django.core.mail.send_mail`, so
  `EMAIL_BACKEND` decides (the console backend locally).

### 6. Settings and checks

`SCRUD_OUTBOX` gains `BASE_URL`, `API_VERSION`, `ACTION_KINDS`,
`ACTION_MAX_ATTEMPTS` and `ACTION_LEASE`. New checks (ids assigned by the
builder in the next free numbers): a malformed `ACTION_KINDS`,
`ACTION_MAX_ATTEMPTS` or `ACTION_LEASE`, or an `API_VERSION` naming no
version routed (Errors); and, as database checks (`--database`): a stored
policy naming a kind the setting lacks, or a `resource_type` no longer
registered, or a type with no workflow policy in effect in the policy's
context (§2), or action policies stored and no `BASE_URL` (Warnings).

`W010` stays a settings-only check, as today (it runs before the tables may
exist, and its test runs without a database). Its message changes to say
that no write *events* are recorded, and that action policies run
regardless **(call)**.

### 7. The checklist app's policy (illustration, not scrud code)

The app writes one `ActionPolicy` per published checklist type, in the
organization's context, when it publishes, as it writes the type's workflow
policy: the example in §1. Assignment by a separate resource or by context,
later, changes only its `to` expression (and may need CEL functions to read
other resources: not part of this).

### 8. Migration and compatibility

Additive: a new built-in type, two new tables, settings keys with defaults.
`SCRUD_WORKFLOW_ACTIONS`, `OutboxEvent`, `TYPES` and `DELIVER` are unchanged,
and so are their tests. Projects without `scrud_django.outbox` see nothing
new.

### 9. Documentation

README: a new "Action policies" section after "The transactional outbox"
(the resource, triggers, recording, sending, at-least-once, the GET rule,
kinds and the email kind, settings, checks), the administrative-grants
warning, and a pointer from "Workflow actions" for types created at runtime.
Release notes under Unreleased. `docs/follow-ups.md` for the open items in
Risks.

## Testing expectations

- Triggers: create (initial state entered), transition, `__SAME_STATE__`
  (transition trigger fires; `enter` doesn't), leaving a context, move in,
  override, unchecked invalid save, delete, a save without a decision; a
  resource in two contexts with a policy in one; a renamed transition after
  adoption of a new revision.
- Recording: rolled-back write records nothing; a policy edited after the
  write doesn't change the recorded rule; several policies for one type.
- Sending: state left, deleted instance, recipient without GET, without an
  exit (`only_if_may_act`), inactive user, unknown IRI, no email address,
  CEL error in `to`, list and single recipients; a kind that raises on the
  second recipient leaves the first delivered and is retried without
  resending to it; attempts reaching the maximum; two senders don't take the
  same run, and an expired lease is reclaimed without resending to a
  recipient already delivered (PostgreSQL, MySQL, MariaDB); a failing event
  doesn't hold up action runs; the instance moved out of the run's context;
  `to` returning a list, a null, an error, a non-string; `trigger.actor`
  used to leave the writer out.
- The GET check and the link under `SCRUD_OUTBOX["API_VERSION"]`, a type's
  object hooks of that version deciding the GET.
- Validation: each 400 of §1 and the email kind's template errors; DRF and
  ninja answer alike.
- Links in the version that carried the write; none without `BASE_URL`.
- Existing outbox and workflow-action tests pass unchanged.

## Risks

- **Send-time decisions differ from write-time facts.** A state entered and
  left between sends notifies no one (intended); a reassignment between the
  write and the send emails the new assignee (intended).
- **Duplicates** in the crash window of §4.
- **Several runs per write for one user** (two states entered under #40, or
  two policies) send several emails. No digest in this issue.
- **Cost per write:** one policy query per `Resource` write while the
  outbox is installed, unless cached; the sender's `may_act` and GET checks
  per recipient run outside the write.
- **An action policy in a context without a workflow** silently does
  nothing; the database check is the only signal.
- **A `to` expression reading content the policy writer can't read**: the
  writer of an action policy needs no GET on the type; the email goes only
  to recipients who may GET it, so it reveals nothing to anyone else.

## Left to the builder

- Module layout inside `scrud_django.outbox`, the JSON Schema of
  `ActionPolicy`, and the shape of `outbox_type_specs()` and its DRF
  viewset.
- How the sender's request is built (a subclass like moves'
  `_AskingRequest`, or a shared helper).
- Caching of the policy lookup per write.
- Log messages and logger names (`scrud_django.workflow_actions` for
  failures, as today).
- Check ids.
- Whether `send_actions` and `send_events` share a claiming helper.

## Calls to check

Marked **(call)** above:

- `ActionPolicy` exists only with the outbox app, served like the UI's
  types (with an `api()` opt-out), not as a fixed built-in.
- One `rbac_context` per policy; several policies per type and context; no
  revisions.
- No workflow in a context, no triggers there.
- `trigger.actor` exposed; scrud never drops the actor itself.
- `scrud_outbox_send` sends action runs before events, with
  `--actions-only` / `--events-only`; runs without `DELIVER` when `TYPES`
  is unset.
- Runs claimed by a lease (`ACTION_LEASE`, default 300 s);
  `ACTION_MAX_ATTEMPTS` default 5.
- One API version (`SCRUD_OUTBOX["API_VERSION"]`) decides both the GET
  check and the link, not the version that carried the write.
- `only_if_may_act` asks grants only, as my-work, and filters exits by
  `from_state`.
- `W010` stays settings-only, reworded.
